# -*- coding: utf-8 -*-
"""BM-19 网页指令执行（方案 13.6、15.2 节；契约 §4、§11，决定 D10、D11、D12、D18、D19；事实表 D 第 5 节）。

指令线程每隔 COMMAND_POLL_S 秒看一次 control/commands/，按文件名顺序逐条执行，
把结果写到 control/acks/{操作号}.json，再把指令文件归档到 control/commands/done/。

- 这里没有任何新的交易判断。平仓 = 原有的 order_executor.close_long / close_short，
  成功后调用原有的状态清理 engine._reset_position_state()；这些对象都由
  dispatcher.build_symbol_objects 按原入口的顺序建好，全程拿着 dispatcher.symbol_lock(币)。
- 平仓不看开仓闸、不问开仓许可、不看限频状态；指令线程的客户端每次都用 non_blocking=True
  设置上下文，权重预算只记数、不等待（D18）。
- 只有部分平仓有一小段原代码没有的状态处理（D11，见 _patch_remaining），真实交易前要报告负责人。
- 用于判断的交易所读取一律直接调 client.fetch_positions，读不到就按「不知道」处理、什么都不动；
  不用 position_manager.get_current_position（它读失败时返回 None，分不清「读不到」和「没有持仓」）。
- 锁的顺序（契约 §13）：engine_lock → symbol_lock(币) → 演练账簿锁 → 账本锁。
  switch_model 只拿 engine_lock（拿不到就留到下一次轮询）；其余指令只拿各币的锁。
- poll_once / run_forever 绝不抛异常。导入时不写文件、不起线程、不发网络请求，也不导入 bit.config
  （调度器模块和功能开关模块都在用到时才导入）。

第二阶段（约定 §3 E2-8）：
- 新指令 clear_open_hold（暂停表人工解除，只有项目总开发师经内核写接口 / 命令行发出）：不取交易所客户端、
  不拿该币的锁（暂停表自己有锁），两种模式都接受；调度器没有外包层时答 refused / open_hold_unsupported。
  应急通道对它答 refused / rescue_close_only（通道的 _validate）。
- 市场信息锁（E1-12 第 3 条）：凡在 _execute 里取交易所客户端的指令（close_one、partial_close、close_all、
  reset_symbol、dry_inject_position）整个执行过程都持 pool.markets_lock，在取各币的锁之前取；switch_model、
  clear_open_hold 不取。锁的顺序：engine_lock → markets_lock → symbol_lock(币) → 演练账簿锁 → 账本锁。

第二阶段（约定 §3 E3-1）记账：指令平仓记的逐笔同样带上账本持仓行的开仓字段、记账时的估算原值和成本口径
（演练 dry_estimate、真实 estimate；exit_cycle_id 为空）；部分平仓后的持仓行原样带上开仓字段与交易所值，
只把 exchange_qty、qty_consistent 置空（等下一轮轮前重新核对）。应急通道复用这两段，行为相同。
"""
import importlib
import json
import logging
import math
import os
import threading
import time
from datetime import datetime
from decimal import Decimal

from bit.multi.control_reader import to_ccxt_symbol, to_list_symbol
from bit.multi.engine_ledger import POSITION_ENTRY_KEYS, POSITION_EXCHANGE_KEYS, trade_fields_from_position

_log = logging.getLogger('bit.multi.commands')

_SIDES = ('long', 'short')
_KINDS = ('close_one', 'partial_close', 'close_all', 'switch_model', 'reset_symbol', 'dry_inject_position',
          'clear_open_hold')
_SYMBOL_KINDS = ('close_one', 'partial_close', 'reset_symbol', 'dry_inject_position', 'clear_open_hold')
_MODELS = ('m1', 'm2')                              # 只支持模型 1 和模型 2 互相切换
_FINAL_STATUSES = ('ok', 'failed', 'partial', 'expired', 'refused')
_POLL_FALLBACK_S = 2                                # 等于 bit_multi_config.COMMAND_POLL_S；读不到配置时用
_WAIT_STEP_S = 0.25


def _real_now_ms():
    return int(time.time() * 1000)


def _num(value):
    """有限的数值 → float；其他 → None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _positive(value):
    number = _num(value)
    return number if number is not None and number > 0 else None


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _minus(a, b) -> float:
    """a - b，按十进制算（0.3 - 0.1 得 0.2，不是 0.19999999999999998；后者会被交易所的数量精度截成 0.1）。"""
    return float(Decimal(str(a)) - Decimal(str(b)))


def _sym(symbol):
    """统一成策略写法 'XXX/USDT'（去掉 ':USDT'）。"""
    return str(symbol).split(':', 1)[0]


def _to_ms(value):
    """开仓时间 → 毫秒。数字按 unix 秒（已经是毫秒的原样）；字符串按本地时间的 ISO 写法。与调度器的换算相同。"""
    try:
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            number = float(value)
            if not math.isfinite(number) or number <= 0:
                return None
            return int(number if number > 1e11 else number * 1000)
        if isinstance(value, str) and value.strip():
            return int(datetime.fromisoformat(value.strip()).timestamp() * 1000)
    except Exception:
        pass
    return None


def _dispatcher_module():
    """调度器模块（held_symbols、engine_model 等模块级函数）。用到时才导入：它会导入 bit.config。"""
    return importlib.import_module('bit.multi.dispatcher')


def _stopped(flag) -> bool:
    """停止标志：threading.Event（或任何带 is_set() 的对象）、无参函数、或列表 / 字典 / 集合（里面有真值即停止）。"""
    try:
        if hasattr(flag, 'is_set'):
            return bool(flag.is_set())
        if callable(flag):
            return bool(flag())
        if isinstance(flag, dict):
            return any(flag.values())
        if isinstance(flag, (list, tuple, set)):
            return any(flag)
    except Exception:
        _log.exception('指令：读取停止标志出错')
    return False


def _entry(list_symbol, side, result, reason=None, order_id=None, remaining=None) -> dict:
    """回执里 per_position 的一项（契约 §4）。"""
    return {'symbol': list_symbol, 'side': side if side in _SIDES else None, 'result': result,
            'order_id': None if order_id is None else str(order_id), 'reason': reason,
            'remaining_amount': _num(remaining)}


def _view(pos, info) -> 'dict | None':
    """平仓前的持仓概况（账本要用；状态清理之后就读不到了）。pos = 持仓记录，info = 有持仓的止损记录。"""
    rec = pos if isinstance(pos, dict) and pos.get('side') in _SIDES else {}
    tr = info if isinstance(info, dict) and info.get('has_position') else {}
    side = rec.get('side') or str(tr.get('side') or '').lower()
    if side not in _SIDES:
        return None
    amount, entry_price = _num(rec.get('amount')), _num(rec.get('entry_price'))
    stop_id, cycles = tr.get('binance_stop_order_id'), tr.get('kline_cycle_count')
    return {
        'side': side,
        'amount': amount if amount is not None else _num(tr.get('position_amount')),
        'entry_price': entry_price if entry_price is not None else _num(tr.get('entry_price')),
        'entry_ms': _to_ms(rec.get('entry_time')) or _to_ms(tr.get('entry_time')) or _to_ms(rec.get('timestamp')),
        'claimed': rec.get('source') == 'CLAIMED',
        'stop_price': _num(tr.get('current_stop_loss')),
        'stop_order_id': None if stop_id is None else str(stop_id),
        'kline_cycle_count': cycles if _is_int(cycles) else None,
    }


class CommandRunner:
    """指令执行器。全进程一个实例；一条指令执行完才看下一条。"""

    def __init__(self, mode, dispatcher, pool, ledger, control_reader, now_ms=None):
        if mode not in ('dry', 'live'):
            raise ValueError("mode 只能是 'dry' 或 'live'")
        self.mode = mode
        self.dispatcher = dispatcher
        self.pool = pool
        self.ledger = ledger
        self.control_reader = control_reader
        self._now_ms = now_ms or _real_now_ms
        self._poll_lock = threading.Lock()          # 同一时刻只有一个线程在处理指令；它在所有其他锁之外
        self._unwritten = {}                        # {操作号: 回执}：已执行完、但回执文件没写成的，下次轮询补写
        self._switch_deferred = False               # 本次轮询里已有 switch_model 被推迟：后面的也推迟，保持先后顺序

    # ------------------------------------------------------------------ 小工具

    def _now(self):
        try:
            return int(self._now_ms())
        except Exception:
            return _real_now_ms()

    def _safe(self, what, fn, *args, default=None):
        """调用一个不该影响指令结果的函数；出错只记日志。"""
        try:
            return fn(*args)
        except Exception:
            _log.exception('指令：%s出错', what)
            return default

    def _model(self):
        """引擎当前的模型 'm1' | 'm2' | 'm3'；读不到返回 None。"""
        try:
            return _dispatcher_module().engine_model()
        except Exception:
            _log.exception('指令：读取当前模型出错')
            return None

    def _ack(self, command, status, reason=None, per_position=None, warnings=None, detail=None) -> dict:
        """回执（契约 §4）。'_detail' 只写进账本的指令记录，写回执文件之前会取走。"""
        kind = command.get('kind')
        ack = {'op_id': str(command.get('op_id') or ''), 'kind': kind if isinstance(kind, str) else None,
               'status': status, 'reason': reason, 'per_position': list(per_position or []),
               'warnings': [str(w) for w in (warnings or [])], 'finished_ms': self._now(), 'mode': self.mode}
        if detail:
            ack['_detail'] = detail
        return ack

    # ------------------------------------------------------------------ 轮询

    def poll_once(self) -> int:
        """按文件名顺序处理待执行的指令。返回本次处理完的条数（回执已写、文件已归档；推迟的不算）。绝不抛异常。"""
        finished = 0
        try:
            with self._poll_lock:
                self._switch_deferred = False
                for path, command in self.control_reader.list_commands():
                    try:
                        if not isinstance(command, dict):
                            command = {'_malformed': True, 'op_id': ''}
                        if self._handle(path, command):
                            finished += 1
                    except Exception:
                        _log.exception('指令：处理指令文件出错: %s', os.path.basename(str(path)))
        except Exception:
            _log.exception('指令：轮询出错')
        return finished

    def run_forever(self, stop_flag) -> None:
        """指令线程的主循环：每隔 COMMAND_POLL_S 秒轮询一次，直到停止标志被置位。绝不抛异常。

        stop_flag：threading.Event（推荐），或无参函数（返回真值即停止）。
        """
        poll_s = _POLL_FALLBACK_S
        try:
            from bit.config import bit_multi_config as multi_cfg
            poll_s = max(0.05, float(multi_cfg.COMMAND_POLL_S))
        except Exception:
            _log.exception('指令：读取轮询间隔出错，使用 %s 秒', _POLL_FALLBACK_S)
        try:
            # 本线程固定使用的客户端：权重预算只记不等
            self.pool.client_for_thread().set_context(None, None, None, non_blocking=True)
        except Exception:
            _log.warning('指令：线程启动时还拿不到交易所客户端，执行指令时再取')
        while not _stopped(stop_flag):
            self.poll_once()
            try:
                if hasattr(stop_flag, 'wait') and hasattr(stop_flag, 'is_set'):
                    stop_flag.wait(poll_s)
                else:
                    deadline = time.monotonic() + poll_s
                    while not _stopped(stop_flag) and time.monotonic() < deadline:
                        time.sleep(min(_WAIT_STEP_S, poll_s))
            except Exception:
                _log.exception('指令：等待下一次轮询出错')
                time.sleep(_WAIT_STEP_S)

    # ------------------------------------------------------------------ 一个指令文件

    def _handle(self, path, command) -> bool:
        """处理一个指令文件。返回 True = 这个文件处理完了；False = 留在原地，下次轮询再看。"""
        op_id = str(command.get('op_id') or '')
        pending = self._unwritten.get(op_id)
        if pending is not None:                         # 已执行完，回执上次没写成：只补写回执，绝不重新执行
            return self._deliver(path, pending, log=False)
        status = self.ledger.command_status(op_id)
        if self._ack_exists(op_id):
            # 回执已经在了：这条指令处理过，只归档。绝不覆盖已有的回执
            if status == 'received':
                self._safe('补记指令完成', self._adopt_ack, op_id, command.get('kind'))
            self._archive(path)
            return True
        if status == 'received':                        # 上次执行到一半进程中断：结果不明，绝不重新执行
            return self._deliver(path, self._ack(command, 'failed', 'interrupted_outcome_unknown'))
        if status is not None:                          # 同一个操作号只执行一次
            self._archive(path)
            return True
        if command.get('_malformed'):
            return self._deliver(path, self._ack(command, 'failed', 'malformed'))
        expires = command.get('expires_ms')
        if not _is_int(expires):
            return self._deliver(path, self._ack(command, 'failed', 'malformed', warnings=['bad_field: expires_ms']))
        if self._now() > expires:
            return self._deliver(path, self._ack(command, 'expired', 'expired'))
        problem = self._validate(command)
        if problem is not None:
            status, reason, note = problem
            return self._deliver(path, self._ack(command, status, reason, warnings=[note] if note else None))
        return self._run(path, command)

    def _validate(self, command) -> 'tuple | None':
        """字段检查（契约 §4）。合格返回 None；否则 (状态, 原因, 说明)。"""
        kind = command.get('kind')
        if kind not in _KINDS:
            return 'failed', 'malformed', 'bad_field: kind'
        if kind == 'dry_inject_position' and self.mode != 'dry':
            return 'refused', 'dry_only', None          # D12：真实模式不接受
        if kind in _SYMBOL_KINDS and to_ccxt_symbol(command.get('symbol')) is None:
            return 'failed', 'malformed', 'bad_field: symbol'
        side = command.get('side')
        if kind in ('close_one', 'partial_close', 'reset_symbol') and side is not None and side not in _SIDES:
            return 'failed', 'malformed', 'bad_field: side'
        if kind == 'partial_close':
            fraction = _num(command.get('fraction'))
            if fraction is None or not 0 < fraction < 1:
                return 'failed', 'malformed', 'bad_field: fraction'
        if kind == 'switch_model':
            model = command.get('model')
            if not isinstance(model, str):
                return 'failed', 'malformed', 'bad_field: model'
            if model not in _MODELS:
                return 'refused', 'model_not_supported', 'model: %s' % model[:20]
        if kind == 'dry_inject_position':
            if side not in _SIDES:
                return 'failed', 'malformed', 'bad_field: side'
            if _positive(command.get('amount')) is None:
                return 'failed', 'malformed', 'bad_field: amount'
            if command.get('entry_price') is not None and _positive(command.get('entry_price')) is None:
                return 'failed', 'malformed', 'bad_field: entry_price'
        return None

    def _run(self, path, command) -> bool:
        """没见过的合格指令：记「已收到」→ 执行 → 回执 → 记「已完成」→ 归档。"""
        op_id, kind = command['op_id'], command['kind']
        engine_lock = None
        if kind == 'switch_model':
            if self._switch_deferred:
                return False
            engine_lock = self.dispatcher.engine_lock
            if not engine_lock.acquire(blocking=False):
                self._switch_deferred = True            # 有一轮在跑：文件留着，下次轮询再试；后面的指令照常处理（D18）
                return False
        try:
            self.ledger.log_command(op_id, kind)        # 已收到（要在拿到 engine_lock 之后记，否则会被当成中断）
            _log.info('指令开始执行: %s %s', kind, op_id)
            try:
                ack = self._execute(command)
            except Exception as exc:
                _log.exception('指令执行出错: %s %s', kind, op_id)
                ack = self._ack(command, 'failed', 'internal_error',
                                warnings=['outcome_unknown: %s' % type(exc).__name__])
        finally:
            if engine_lock is not None:
                engine_lock.release()
        _log.info('指令执行结束: %s %s -> %s %s', kind, op_id, ack['status'], ack['reason'] or '')
        return self._deliver(path, ack)

    # ------------------------------------------------------------------ 回执、账本、归档

    def _ack_path(self, op_id):
        return os.path.join(self.control_reader.paths['acks'], op_id + '.json')

    def _ack_exists(self, op_id) -> bool:
        try:
            if not op_id or os.path.basename(op_id) != op_id or op_id in ('.', '..'):
                return False
            return os.path.isfile(self._ack_path(op_id))
        except Exception:
            return False

    def _adopt_ack(self, op_id, kind) -> None:
        """回执写了、账本还停在「已收到」（两步之间进程中断）：按回执里的状态把账本补上。"""
        with open(self._ack_path(op_id), 'r', encoding='utf-8') as f:
            ack = json.load(f)
        status = ack.get('status') if isinstance(ack, dict) else None
        if status in _FINAL_STATUSES:
            self.ledger.log_command(op_id, kind if isinstance(kind, str) else None, status=status,
                                    detail='ack_found_log_incomplete', finished=True)

    def _write_ack(self, op_id, ack) -> str:
        """'ok' | 'invalid'（操作号不能当文件名，永远写不了）| 'error'（写失败，之后再试）。"""
        try:
            self.control_reader.write_ack(op_id, ack)
            return 'ok'
        except ValueError:
            _log.error('指令：操作号不能用作回执文件名，回执没有写')
            return 'invalid'
        except Exception as exc:
            _log.error('指令：写回执失败（下次轮询再试）: %s', type(exc).__name__)
            return 'error'

    def _archive(self, path) -> None:
        try:
            self.control_reader.archive_command(path)
        except Exception as exc:
            _log.error('指令：归档指令文件失败: %s: %s', os.path.basename(str(path)), type(exc).__name__)

    def _deliver(self, path, ack, log=True) -> bool:
        """写回执 → 账本记完成 → 归档。回执写不出去时文件留在原地，下次轮询补写（不重新执行）。"""
        op_id = ack['op_id']
        extra = ack.pop('_detail', None)
        wrote = self._write_ack(op_id, ack)
        if log and op_id:
            detail = {'reason': ack['reason'], 'per_position': ack['per_position'], 'warnings': ack['warnings']}
            if isinstance(extra, dict):
                detail.update(extra)
            try:
                text = json.dumps(detail, ensure_ascii=False, default=str)
            except Exception:
                text = None
            self.ledger.log_command(op_id, ack['kind'], status=ack['status'], detail=text, finished=True)
        if wrote == 'error':
            self._unwritten[op_id] = ack
            return False
        self._unwritten.pop(op_id, None)
        self._archive(path)
        return True

    # ------------------------------------------------------------------ 执行

    def _execute(self, command) -> dict:
        kind = command['kind']
        if kind == 'switch_model':
            return self._switch_model(command)
        if kind == 'clear_open_hold':
            return self._clear_open_hold(command)          # E2-8：不取交易所客户端
        # E1-12 第 3 条 / E2-8：用交易所客户端的指令整个执行过程都持市场信息锁（刷新只在「换数据」那一段持锁）
        markets_lock = getattr(self.pool, 'markets_lock', None)
        if markets_lock is not None:
            markets_lock.acquire()
        try:
            try:
                client = self.pool.client_for_thread()
            except Exception as exc:
                _log.error('指令：拿不到交易所客户端: %s', type(exc).__name__)
                return self._ack(command, 'failed', 'no_exchange_client')
            try:
                if kind == 'close_all':
                    return self._close_all(command, client)
                symbol = to_ccxt_symbol(command['symbol'])
                if kind == 'dry_inject_position':
                    return self._dry_inject(command, client, symbol)
                if kind == 'reset_symbol':
                    return self._reset_symbol(command, client, symbol)
                fraction = _num(command.get('fraction')) if kind == 'partial_close' else None
                warnings = []
                with self.dispatcher.symbol_lock(symbol):       # 这个币正在本轮里处理的话，等它做完
                    entry = self._close_locked(client, symbol, command.get('side'), 'web_command', fraction,
                                               warnings)
                done = entry['result'] in ('closed', 'partially_closed') or (
                    entry['result'] == 'already_flat' and fraction is None)
                return self._ack(command, 'ok' if done else 'failed', None if done else entry['reason'],
                                 [entry], warnings)
            finally:
                self._clear_context(client)
        finally:
            if markets_lock is not None:
                markets_lock.release()

    # ------------------------------------------------------------------ clear_open_hold（E2-8）

    def _clear_open_hold(self, command) -> dict:
        """暂停表人工解除：整个币解除。不拿该币的锁（暂停表自己有锁，拿币锁会让排在后面的平仓指令跟着等这一轮）。"""
        guard = getattr(self.dispatcher, 'guard', None)
        if guard is None:
            return self._ack(command, 'refused', 'open_hold_unsupported')
        symbol = to_ccxt_symbol(command['symbol'])
        removed = guard.holds.clear(symbol, by='command:%s' % command.get('op_id'), operator=command.get('operator'))
        if not removed:
            return self._ack(command, 'refused', 'no_open_hold')
        reasons = ','.join(str(item.get('reason')) for item in removed.get('items') or [])
        return self._ack(command, 'ok', None, [_entry(to_list_symbol(symbol), None, 'cleared', reasons)],
                         detail={'cleared': removed})

    def _clear_context(self, client) -> None:
        try:
            client.pop_order_event_ids()
            client.set_context(None, None, None, non_blocking=True)
        except Exception:
            _log.exception('指令：清理客户端上下文出错')

    # ------------------------------------------------------------------ 交易所读取（用于判断的，读不到就抛异常）

    @staticmethod
    def _exchange_sides(client, symbol) -> dict:
        """交易所（演练：演练账簿）上这个币各方向的持仓数量 {'long' / 'short': 数量}，只含数量不为零的。"""
        sides = {}
        for pos in client.fetch_positions([symbol]) or []:
            if _sym(pos.get('symbol') or symbol) != symbol:
                continue
            contracts = abs(float(pos.get('contracts') or 0))
            if contracts == 0:
                continue
            side = str(pos.get('side') or '').lower()
            sides[side] = sides.get(side, 0.0) + contracts
        return sides

    def _amount_after(self, client, symbol, side):
        """下单之后再读一次这一侧的数量；读不到返回 None。"""
        try:
            return self._exchange_sides(client, symbol).get(side, 0.0)
        except Exception as exc:
            _log.warning('指令：下单后读取持仓失败 %s: %s', symbol, type(exc).__name__)
            return None

    @staticmethod
    def _account_rows(client) -> list:
        """账户里数量不为零的 U 本位（USDT）合约持仓：[(币, 方向, 数量)]。"""
        rows = []
        for pos in client.fetch_positions() or []:
            raw = str(pos.get('symbol') or '')
            if not raw.endswith(':USDT') or '/USDT' not in raw:
                continue
            contracts = abs(float(pos.get('contracts') or 0))
            if contracts == 0:
                continue
            rows.append((_sym(raw), str(pos.get('side') or '').lower(), contracts))
        return rows

    # ------------------------------------------------------------------ 状态文件和账本

    def _still_held(self, symbol) -> bool:
        """清理之后本地是否还留着这个币的持仓状态（持仓记录有效，或任一周期的止损记录 has_position 为真）。"""
        try:
            dmod = _dispatcher_module()
            data_root, program = self.dispatcher.data_root, self.dispatcher.program
            if dmod.read_position_record(data_root, program, symbol) is not None:
                return True
            for path in dmod.trailing_record_paths(data_root, symbol):
                status, data = dmod.read_json_tolerant(path)
                if status == 'ok' and data.get('has_position'):
                    return True
        except Exception:
            _log.exception('指令：检查本地状态出错 %s', symbol)
        return False

    def _cleanup(self, eng, tsm, symbol, warnings) -> bool:
        """原有的状态清理：删持仓记录、撤交易所止损单、清空止损记录、删 DMR 前值（短周期程序）。

        撤单失败不算平仓失败：没撤掉的止损单号写进回执的提示里。返回 True = 本地已没有这个币的持仓状态。
        """
        label = to_list_symbol(symbol)
        try:
            eng._reset_position_state()
        except Exception as exc:
            _log.exception('指令：状态清理出错 %s', symbol)
            warnings.append('%s: state_cleanup_error %s' % (label, type(exc).__name__))
        try:
            pending = list((tsm.position_data or {}).get('pending_cancel_order_ids') or []) if tsm else []
        except Exception:
            pending = []
        if pending:
            warnings.append('%s: stop_cancel_pending %s' % (label, ','.join(str(i) for i in pending)))
        if self._still_held(symbol):
            warnings.append('%s: local_state_still_present' % label)
            return False
        return True

    def _ledger_row(self, symbol, side) -> 'dict | None':
        for row in self.ledger.list_positions(self.dispatcher.program):
            if row.get('symbol') == symbol and row.get('side') == side:
                return row
        return None

    def _add_trade(self, symbol, view, previous, reason, order, amount=None) -> None:
        """记一笔交易。盈亏按开仓参考价和平仓均价估算；真实模式之后由成交回补改成实际值。"""
        if view is None:
            return
        order = order if isinstance(order, dict) else {}
        previous = previous or {}
        exit_price = _num(order.get('average'))
        if exit_price is None:
            exit_price = _num(order.get('price'))
        if exit_price is None and reason == 'external':
            exit_price = view['stop_price']             # 在外部被平掉的：和调度器一样用止损价估算
        if amount is None:
            amount = _positive(order.get('filled')) or view['amount']
        entry_price = view['entry_price']
        gross = None
        if exit_price is not None and entry_price is not None and amount is not None:
            gross = (exit_price - entry_price) * amount * (1.0 if view['side'] == 'long' else -1.0)
        exit_ms = _num(order.get('lastTradeTimestamp')) or _num(order.get('timestamp')) or self._now()
        order_id = order.get('id')
        trade = {
            'symbol': symbol, 'side': view['side'], 'program': self.dispatcher.program, 'model': self._model(),
            'origin': previous.get('origin') or ('claimed' if view['claimed'] else 'strategy'),
            'amount': amount, 'entry_price': entry_price,
            'entry_ms': view['entry_ms'] if view['entry_ms'] is not None else previous.get('entry_ms'),
            'exit_price': exit_price, 'exit_ms': int(exit_ms), 'exit_reason': reason,
            'exit_order_id': None if order_id is None else str(order_id),
            'gross_pnl': gross, 'fee': None, 'net_pnl': gross, 'pnl_is_estimate': 1, 'mode': self.mode}
        # 第二阶段 E3-1：开仓字段（取账本持仓行）、记账时的估算原值、成本口径；指令平仓没有轮次（exit_cycle_id 为空）
        trade.update(trade_fields_from_position(previous))
        trade.update({'est_exit_price': exit_price, 'est_gross_pnl': gross,
                      'cost_note': 'dry_estimate' if self.mode == 'dry' else 'estimate'})
        self.ledger.add_trade(trade)

    def _record_closed(self, symbol, view, previous, reason, order) -> None:
        """整仓没有了：记一笔交易，删掉账本里的持仓行。"""
        self._add_trade(symbol, view, previous, reason, order)
        if view is not None:
            self.ledger.delete_position(symbol, view['side'], self.dispatcher.program)

    def _upsert_remaining(self, symbol, view, previous, timeframes, remaining, eng, tsm) -> None:
        """部分平仓后更新账本里的持仓行（整行覆盖，所以每个字段都给全）。"""
        previous = previous or {}
        info = tsm.get_position_info() if tsm else None
        after = _view(eng.get_strategy_position(), info) or view
        row = {
            'symbol': symbol, 'side': view['side'], 'program': self.dispatcher.program, 'amount': remaining,
            'entry_price': after['entry_price'],
            'entry_ms': after['entry_ms'] if after['entry_ms'] is not None else previous.get('entry_ms'),
            'origin': 'claimed' if after['claimed'] else (previous.get('origin') or 'strategy'),
            'timeframe_short': timeframes[0], 'timeframe_long': timeframes[1],
            'stop_price': after['stop_price'], 'stop_order_id': after['stop_order_id'],
            'kline_cycle_count': after['kline_cycle_count'], 'mark_price': previous.get('mark_price'),
            'unrealized_pnl': None,                     # 数量变了，旧的浮动盈亏不再适用；下一轮由调度器更新
            'in_list': previous.get('in_list'), 'updated_ms': self._now()}
        # 第二阶段 E3-1：开仓字段与交易所值原样带上；数量变了，交易所数量和数量核对结果置空，等下一轮轮前重新核对
        for key in POSITION_ENTRY_KEYS + POSITION_EXCHANGE_KEYS:
            row[key] = previous.get(key)
        row['exchange_qty'] = None
        row['qty_consistent'] = None
        self.ledger.upsert_position(row)

    # ------------------------------------------------------------------ close_one / partial_close（一个币）

    def _close_locked(self, client, symbol, want_side, reason, fraction, warnings) -> dict:
        """事实表 D 5.1（fraction 为 None：整仓）/ 5.3（部分平仓）。调用方已拿着这个币的锁。返回 per_position 的一项。"""
        label = to_list_symbol(symbol)
        client.set_context(symbol, None, reason, non_blocking=True)
        client.pop_order_event_ids()
        try:
            objs = self.dispatcher.build_symbol_objects(symbol, client)
            eng, oe = objs['engine'], objs['oe']
        except Exception as exc:
            _log.exception('指令：建立 %s 的策略对象出错', symbol)
            warnings.append('%s: engine_objects_error %s' % (label, type(exc).__name__))
            return _entry(label, want_side, 'failed', 'engine_objects_unavailable')
        tsm = eng.trailing_stop_manager if (eng.trailing_stop_enabled and eng.trailing_stop_manager) else None
        pos = eng.get_strategy_position()
        if not (isinstance(pos, dict) and pos.get('side') in _SIDES):
            pos = None
        info = tsm.get_position_info() if tsm else None
        trailing_held = bool(isinstance(info, dict) and info.get('has_position'))
        view = _view(pos, info)                         # 清理之前先留一份，账本要用
        if pos:                                         # 一般情况：和信号平仓用同样的参数
            side, amount, guard = pos['side'], pos.get('amount'), pos
        elif trailing_held and fraction is None:        # 只有止损记录：和止损平仓用同样的参数
            side, amount, guard = str(info.get('side') or '').lower(), info.get('position_amount'), info
        else:
            return _entry(label, want_side, 'failed', self._no_position_reason(symbol, trailing_held))
        if side not in _SIDES:
            return _entry(label, want_side, 'failed', 'trailing_record_invalid')
        if want_side is not None and want_side != side:
            return _entry(label, side, 'failed', 'side_mismatch')

        try:
            held = self._exchange_sides(client, symbol).get(side, 0.0)
        except Exception as exc:                        # 读不到 = 不知道：什么都不动
            _log.warning('指令：读取 %s 的交易所持仓失败: %s', symbol, type(exc).__name__)
            return _entry(label, side, 'failed', 'exchange_unreachable')
        previous = self._safe('读取账本持仓行', self._ledger_row, symbol, side)
        if held <= 0:
            if fraction is not None:
                return _entry(label, side, 'already_flat', 'exchange_flat_state_untouched', remaining=0.0)
            # 交易所上已经没有这笔持仓：做和「发现外部平仓」一样的清理
            self._cleanup(eng, tsm, symbol, warnings)
            self._safe('记账', self._record_closed, symbol, view, previous, 'external', None)
            return _entry(label, side, 'already_flat', 'already_flat_local_state_cleaned', remaining=0.0)
        if _positive(amount) is None:
            return _entry(label, side, 'failed', 'recorded_amount_invalid', remaining=held)
        if pos and tsm and not trailing_held:
            warnings.append('%s: trailing_record_empty_stop_order_unknown' % label)

        # 下单：原有的平仓函数。整仓时数量原样用记录里的值
        close_amount = amount if fraction is None else _positive(amount) * fraction
        order, _time_info = (oe.close_long if side == 'long' else oe.close_short)(close_amount, guard)
        order = order if isinstance(order, dict) and order else None
        if self.mode == 'live':                         # 之后由调度器做成交回补，把估算的交易行改成实际值
            self._safe('登记成交回补', lambda: self.dispatcher.note_orders(symbol))
        if fraction is not None:
            return self._after_partial(client, symbol, side, held, amount, close_amount, order, objs, eng, tsm,
                                       view, previous, reason, warnings)
        if not order:
            # 结果不明（例如交易所已受理但响应超时，或止损单抢先成交）：再读一次持仓
            left = self._amount_after(client, symbol, side)
            if left is None or left > 0:
                return _entry(label, side, 'failed', 'close_order_not_submitted', remaining=left)
            self._cleanup(eng, tsm, symbol, warnings)
            self._safe('记账', self._record_closed, symbol, view, previous, reason, None)
            return _entry(label, side, 'closed', 'outcome_confirmed_by_position_read', remaining=0.0)
        self._cleanup(eng, tsm, symbol, warnings)
        self._safe('记账', self._record_closed, symbol, view, previous, reason, order)
        left = self._amount_after(client, symbol, side)
        if left:
            warnings.append('%s: exchange_remainder_untracked %s' % (label, left))
        return _entry(label, side, 'closed', None, order_id=order.get('id'), remaining=left)

    def _no_position_reason(self, symbol, trailing_held) -> str:
        if trailing_held:
            return 'position_record_missing'            # 部分平仓需要持仓记录
        try:
            dmod = _dispatcher_module()
            status, _data = dmod.read_json_tolerant(
                dmod.position_record_path(self.dispatcher.data_root, self.dispatcher.program, symbol))
            if status == 'unreadable':
                return 'position_record_unreadable'
        except Exception:
            _log.exception('指令：读取持仓记录出错 %s', symbol)
        return 'no_engine_position'

    def _after_partial(self, client, symbol, side, held, amount, close_amount, order, objs, eng, tsm,
                       view, previous, reason, warnings) -> dict:
        label = to_list_symbol(symbol)
        note = None                                     # 回执里这一项的 reason
        if not order:                                   # 没有成交回报（结果不明）：再读一次持仓
            left = self._amount_after(client, symbol, side)
            if left is None or held - left <= 1e-12:    # 读不到，或持仓没有变少：状态不动
                if left is not None and abs(left - held) > 1e-12:
                    warnings.append('%s: exchange_amount_changed_outcome_unknown %s -> %s' % (label, held, left))
                return _entry(label, side, 'failed', 'close_order_not_submitted', remaining=left)
            # §17 C3：持仓确实变少了，差额按已成交处理（否则记录里的数量比交易所多，之后的平仓都会被拒绝）
            order, note = {}, 'outcome_confirmed_by_position_read'
            filled = _minus(held, left)
            warnings.append('%s: outcome_confirmed_by_position_read %s -> %s' % (label, held, left))
        else:
            left = None
            filled = _positive(order.get('filled'))
            if filled is None:
                try:
                    filled = float(client.amount_to_precision(symbol, close_amount))    # 下单时 ccxt 也是这样截断的
                except Exception:
                    filled = close_amount
                    warnings.append('%s: filled_amount_unknown' % label)
        remaining = _minus(_positive(amount), filled)   # §17 C2：按十进制相减
        if left is not None and left <= 0:              # C3：再读时交易所上已经没有这笔持仓了
            remaining = 0.0
        self._safe('记账', self._add_trade, symbol, view, previous, reason, order, filled)
        if remaining <= 0:                              # 截断后整仓都平掉了：按整仓平仓收尾
            warnings.append('%s: partial_close_filled_whole_position' % label)
            self._cleanup(eng, tsm, symbol, warnings)
            self._safe('记账', self.ledger.delete_position, symbol, side, self.dispatcher.program)
            left = self._amount_after(client, symbol, side)
            if left:
                warnings.append('%s: exchange_remainder_untracked %s' % (label, left))
            return _entry(label, side, 'closed', note, order_id=order.get('id'), remaining=left)
        try:
            self._patch_remaining(eng, tsm, symbol, side, remaining, warnings)
        except Exception as exc:
            _log.exception('指令：部分平仓后更新状态出错 %s', symbol)
            warnings.append('%s: state_update_error %s' % (label, type(exc).__name__))
        self._safe('记账', self._upsert_remaining, symbol, view, previous, objs['timeframes'], remaining, eng, tsm)
        left = self._amount_after(client, symbol, side)
        return _entry(label, side, 'partially_closed', note, order_id=order.get('id'),
                      remaining=left if left is not None else remaining)

    def _patch_remaining(self, eng, tsm, symbol, side, remaining, warnings) -> None:
        """D11：部分平仓后的最小状态更新（事实表 D 5.3 的顺序）。原代码没有这段状态处理，真实交易前要报告负责人。

        只改两个数量字段，其余字段原样保留；止损单用原有的「撤旧挂新」换成剩余数量。
        """
        label = to_list_symbol(symbol)
        eng.strategy_position['amount'] = remaining
        eng._save_strategy_position()                   # 原有的写入函数；写失败时它只记日志，所以下面读回来核对
        dmod = _dispatcher_module()
        saved = dmod.read_position_record(self.dispatcher.data_root, self.dispatcher.program, symbol)
        if not saved or _num(saved.get('amount')) != remaining:
            warnings.append('%s: position_record_not_updated' % label)
        if not (tsm and tsm.position_data.get('has_position')):
            return
        tsm.position_data['position_amount'] = remaining
        tsm._save_position_data()
        stop_id = tsm.position_data.get('binance_stop_order_id')
        stop_price = tsm.position_data.get('current_stop_loss')
        if stop_id and stop_price is not None:
            new_id = tsm._update_binance_stop_order(side, stop_price, remaining)
            if not new_id:
                # 两种可能分不清：旧单没撤掉（仍按原数量挂着），或旧单撤了而新单没挂上（没有止损单）
                _log.error('指令：部分平仓后止损单没有换成剩余数量 %s（旧单号 %s）', symbol, stop_id)
                warnings.append('%s: stop_order_not_replaced old_id=%s (old order may still be live with the old '
                                'quantity, or no stop order exists)' % (label, stop_id))

    # ------------------------------------------------------------------ close_all

    def _close_all(self, command, client) -> dict:
        """事实表 D 5.2：逐个平掉本程序有持仓的币；账户里有、引擎没有记录的仓位不动，只列出来（D19）。"""
        entries, warnings, seen = [], [], set()
        scan_failed = False
        for _pass in (0, 1):                            # 第二遍：第一遍扫描时已获批、还在路上的开仓，记录是之后才落盘的
            try:
                dmod = _dispatcher_module()
                held = set(dmod.held_symbols(self.dispatcher.data_root, self.dispatcher.program))
            except Exception as exc:
                _log.exception('指令：扫描持仓出错')
                warnings.append('held_scan_error %s' % type(exc).__name__)
                scan_failed = True
                break
            for symbol in sorted(held - seen):
                seen.add(symbol)
                try:
                    with self.dispatcher.symbol_lock(symbol):
                        entry = self._close_locked(client, symbol, None, 'close_all', None, warnings)
                except Exception as exc:                # 一个币出错不影响其余的
                    _log.exception('指令：全平时处理 %s 出错', symbol)
                    warnings.append('%s: outcome_unknown %s' % (to_list_symbol(symbol), type(exc).__name__))
                    entry = _entry(to_list_symbol(symbol), None, 'failed', 'internal_error')
                if entry['reason'] == 'no_engine_position':
                    entry['result'] = 'skipped'         # 扫描之后这笔持仓已经没有了（例如本轮刚平掉）
                entries.append(entry)
        handled = {(e['symbol'], e['side']) for e in entries if e['result'] != 'skipped'}
        try:
            client.set_context(None, None, 'close_all', non_blocking=True)
            for symbol, side, contracts in self._account_rows(client):
                if (to_list_symbol(symbol), side) not in handled:
                    entries.append(_entry(to_list_symbol(symbol), side, 'skipped', 'no_engine_record',
                                          remaining=contracts))
        except Exception as exc:
            _log.warning('指令：全平后读取账户持仓失败: %s', type(exc).__name__)
            warnings.append('account_positions_unreadable')
        failed = sum(1 for e in entries if e['result'] == 'failed')
        closed = sum(1 for e in entries if e['result'] in ('closed', 'already_flat'))
        if not failed and not scan_failed:
            status, reason = 'ok', None
        else:
            status = 'partial' if closed else 'failed'
            if failed:
                reason = 'some_positions_not_closed' if closed else 'no_position_closed'
            else:
                reason = 'held_scan_error'
        return self._ack(command, status, reason, entries, warnings)

    # ------------------------------------------------------------------ reset_symbol（D10）

    def _reset_symbol(self, command, client, symbol) -> dict:
        """交易所（演练：演练账簿）上这个币还有持仓就拒绝；读不到也拒绝；否则做原有的状态清理。"""
        label = to_list_symbol(symbol)
        warnings = []
        with self.dispatcher.symbol_lock(symbol):
            client.set_context(symbol, None, 'web_command', non_blocking=True)
            client.pop_order_event_ids()
            try:
                open_sides = self._exchange_sides(client, symbol)
            except Exception as exc:
                _log.warning('指令：读取 %s 的交易所持仓失败: %s', symbol, type(exc).__name__)
                return self._ack(command, 'refused', 'exchange_unreachable')
            if open_sides:
                entries = [_entry(label, side, 'skipped', 'position_open', remaining=open_sides[side])
                           for side in sorted(open_sides)]
                return self._ack(command, 'refused', 'position_open', entries)
            try:
                objs = self.dispatcher.build_symbol_objects(symbol, client)
                eng = objs['engine']
            except Exception as exc:
                _log.exception('指令：建立 %s 的策略对象出错', symbol)
                return self._ack(command, 'failed', 'engine_objects_unavailable',
                                 warnings=['%s: engine_objects_error %s' % (label, type(exc).__name__)])
            tsm = eng.trailing_stop_manager if (eng.trailing_stop_enabled and eng.trailing_stop_manager) else None
            pos = eng.get_strategy_position()
            info = tsm.get_position_info() if tsm else None
            view = _view(pos, info)
            # 清理是不可恢复的：先把三个状态文件的内容留在指令记录里
            snapshot = {'position': pos, 'trailing': info, 'dmr': self._safe('读取 DMR 前值', self._dmr_state, eng)}
            cleaned = self._cleanup(eng, tsm, symbol, warnings)
            if view is not None:                        # 本地有记录、交易所没有持仓：这笔是在外部被平掉的
                previous = self._safe('读取账本持仓行', self._ledger_row, symbol, view['side'])
                self._safe('记账', self._add_trade, symbol, view, previous, 'external', None)
            for side in _SIDES:
                self.ledger.delete_position(symbol, side, self.dispatcher.program)
        entries = []
        if view is not None:
            entries.append(_entry(label, view['side'], 'already_flat' if cleaned else 'failed',
                                  'local_state_reset' if cleaned else 'local_state_still_present', remaining=0.0))
        if not cleaned:
            return self._ack(command, 'failed', 'local_state_still_present', entries, warnings,
                             detail={'snapshot': snapshot})
        return self._ack(command, 'ok', None, entries, warnings, detail={'snapshot': snapshot})

    @staticmethod
    def _dmr_state(eng):
        """DMR 前值文件的内容（只有短周期程序有）；没有返回 None。"""
        path = getattr(eng, 'dmr_state_file', None)
        if not path or not os.path.exists(path):
            return None
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)

    # ------------------------------------------------------------------ switch_model

    def _switch_model(self, command) -> dict:
        """只有 m1 ↔ m2。调用方已经拿着 engine_lock：功能开关只在持有它时改动（契约 §13）。

        演练模式只改内存（persist=False），绝不写 model_state.json。
        """
        from bit.config import feature_switches as fs
        model = command['model']
        target = fs.RunningModel.ORIGINAL if model == 'm1' else fs.RunningModel.NEW
        status, reason, warnings = 'ok', None, []
        try:
            fs.load_model_preset(target, persist=(self.mode == 'live'))
        except RuntimeError as exc:                     # 状态文件没写成；内存里已经切换了
            _log.error('指令：模型状态文件保存失败: %s', type(exc).__name__)
            status, reason = 'failed', 'model_state_not_saved'
        except ValueError:
            status, reason = 'failed', 'model_not_supported'
        actual = self._model()                          # 以内存里实际的模型为准
        if actual is not None:
            self.ledger.set_state('model', actual)
        if status == 'ok' and actual != model:
            status, reason = 'failed', 'model_not_applied'
        if status != 'ok':
            warnings.append('engine_model_now: %s' % actual)
        if getattr(fs, 'SAFE_FALLBACK_ACTIVE', False):
            warnings.append('safe_fallback_active')
        return self._ack(command, status, reason, None, warnings, detail={'model': actual})

    # ------------------------------------------------------------------ dry_inject_position（D12，演练专用）

    def _dry_inject(self, command, client, symbol) -> dict:
        """往演练账簿里放一笔「外部」持仓（真实模式在字段检查时就已拒绝）。"""
        book = getattr(self.pool, 'dry_book', None)
        if book is None:
            return self._ack(command, 'failed', 'no_dry_book')
        if not self.pool.has_market(symbol):
            return self._ack(command, 'failed', 'no_market')
        entry_price = command.get('entry_price')
        with self.dispatcher.symbol_lock(symbol):
            client.set_context(symbol, None, 'web_command', non_blocking=True)
            try:
                book.inject_position(symbol, command['side'], _positive(command['amount']),
                                     None if entry_price is None else _positive(entry_price))
            except Exception as exc:
                _log.warning('指令：演练注入持仓失败 %s: %s', symbol, type(exc).__name__)
                return self._ack(command, 'failed', 'inject_failed',
                                 warnings=['%s: %s' % (type(exc).__name__, str(exc)[:200])])
        return self._ack(command, 'ok')
