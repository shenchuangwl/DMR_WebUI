# -*- coding: utf-8 -*-
"""第二阶段 E2 层的引擎测试：外包层与轮前核对（约定 §4.2 S2-T-20..43，含主控裁定 R-2 的 S2-T-43a/b/c 与
R-10 移交给 E2 的三条）。整份替换 E1 的占位文件。

只经 tests/offline/run_multi.py --only test_s2_guard 运行（隔离树 isolated_p2：引擎副本、禁网、生产路径禁读）。
真实模式的对象只用假交易所（sim_multi.MultiSim 的子类，真实 ccxt 之上只换传输层）和假密钥；main() 只以演练
--run-once 调用（S2-T-41）。

两种夹具：
  UnitRig   真实账本、真实池（真实模式、假交易所）、真实开仓许可与控制文件读取器、HoldStore、OpenGuard；注入时钟；
            直接调用 guard.wrap / reconcile / begin_cycle，状态文件由测试按需写（修改时刻按注入时钟设）。
  GEngine   test_p2_bridge_commands.Engine 的引擎对象（按 bit_multi_main._run 的顺序建），另按 E2-11 装上外包层；
            用原策略经原入口跑真实的轮次（演练或真实模式 + 假交易所），墙上时间。
两种夹具的请求权重预算都只记不睡（WeightBudget 的等待不在本文件的测试范围内，写法同 test_p2_live_paths）。

各类（按类名顺序运行；类内各用例按名字顺序，是同一场景的步骤）：
  S2G20HoldStore        S2-T-20 暂停表增删改、重建、坏 JSON、同原因合并、启动时重写；m1 重建后的第一次核对
  S2G21ExchangeRule     S2-T-21 第 ⑤ 项各规则；R-10 ①（记为 S2-T-14 后一半）numpy.float64 数量 / 价格
  S2G22Untracked        S2-T-22 第 ② 项
  S2G23Hold             S2-T-23 第 ① 项
  S2G24KlineStale       S2-T-24 第 ③ 项端到端：K 线滞后的币反手只平不开，别的币照常开仓
  S2G25Expected         S2-T-25 第 ④ 项
  S2G26GuardError       S2-T-26 检查抛异常 → guard_error
  S2G27SameAsGate       S2-T-27 端到端两趟：开仓闸运行中被 exchange_rule 拒 / 开仓闸关着被 gate_closed 拒，订单与状态逐项相同
  S2G28StopMissing      S2-T-28 止损缺失、对应关系自证（含 v1.2 D-S-1）；R-10 ③ 数字 algoId
  S2G29Foreign          S2-T-29 外来单、待撤旧止损、引擎在途单（含 D-S-1/D-S-3/D-S-14）；R-10 ③ 数字 algoId
  S2G30Quantity         S2-T-30 数量核对、自动解除、步长变化
  S2G31RequestOrder     S2-T-31 真实模式轮前请求顺序、条件单 429、普通挂单单独失败
  S2G32UnknownRelease   S2-T-32 结果不明的开仓：自动解除各分支、重启后继续
  S2G33ForeignRelease   S2-T-33 外来单消失连续 2 轮解除、读取失败的轮不计数
  S2G34Margin           S2-T-34 可用保证金预检（开仓许可第 7 项）
  S2G35AccountConfig    S2-T-35 账户设置读取、account_config、持仓扩展、读失败事件、强平价在止损价之前
  S2G36SelfCheck        S2-T-36 持仓模式每轮复查的放宽只在 per_cycle
  S2G37Markets          S2-T-37 市场信息节流刷新；与指令线程的市场信息锁
  S2G38PerSymbol        S2-T-38 单币种金额；E2-11 cid_prefixes 的钉子断言（原策略真实开仓单的 clientOrderId）
  S2G39ClearHold        S2-T-39 clear_open_hold
  S2G40OpenFailed       S2-T-40 交易所（演练账簿）拒单在 symbol_cycle 里可见
  S2G41MainAssembly     S2-T-41 main(--run-once --mode dry) 的装配
  S2G42Compat           S2-T-42 Dispatcher(guard=None) 与改动前一致
  S2G43Precheck         S2-T-43 原许可预检；_cycle_ready（D-S-9）；S2-T-43a/b/c（R-2 竞态补丁）
修复第 1 轮（审查 E2-C-1、E2-C-2、E2-S-1、E2-S-2）补的用例名带 fix1_：S2G20 test_05/06、S2G28 test_08、
S2G29 test_09/10、S2G35 test_05。
修复第 2 轮（主控裁定 §10 R-17 ②③：审查 E2-S-3、E2-S-4）补的用例名带 fix2_：S2G29 test_11..14、S2G43 test_05；
S2G43 test_03 的说明按 R-17 ③ 改写（单元层那一步保留：直接调用 begin_cycle 仍会抛异常，包 _safe 的是调度器）。
修复第 3 轮（主控裁定 §10 R-19 ①：复核 E2-R2-1）补的用例名带 fix3_：S2G29 test_15/16；S2G29 test_12 第 3 轮的前置
改为「仍损坏，且快照前 0.5 秒刚被改写过」（断言不动，理由见该用例说明）。
"""
import contextlib
import json
import os
import sqlite3
import threading
import time
import unittest
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest import mock

import p1_harness as H

H.assert_sandbox()

import test_p2_bridge_commands as B  # noqa: E402  只用夹具：它的 TestCase 不会从这里加载

import sim_multi  # noqa: E402
import numpy as np  # noqa: E402
from bit import bit_multi_main as M  # noqa: E402
from bit.config import bit_long_term_config as long_cfg  # noqa: E402
from bit.config import bit_multi_config as multi_cfg  # noqa: E402
from bit.config import bit_short_term_config as short_cfg  # noqa: E402
from bit.multi import dispatcher as D  # noqa: E402
from bit.multi.commands import CommandRunner  # noqa: E402
from bit.multi.control_reader import ControlReader, atomic_write_json  # noqa: E402
from bit.multi.engine_ledger import EngineLedger  # noqa: E402
from bit.multi.exchange_pool import ExchangePool, WeightBudget  # noqa: E402
from bit.multi.open_arbiter import OpenArbiter  # noqa: E402
from bit.multi.open_guard import HoldStore, OpenGuard  # noqa: E402

TREE = B.TREE
EV = os.path.join(H.E, 'p2_tvb', 'test_s2_guard')
B.EV = EV                                           # 共用的 Engine 夹具写在本标签的目录下
TF_S, TF_L = B.TF_SHORT, B.TF_LONG
# E2-11 的写法（bit_multi_main._run 里同一句）
CID_PREFIXES = tuple(sorted({short_cfg.STRATEGY_ID_SHORT + '_', long_cfg.STRATEGY_ID_LONG + '_'}))
NO_EXPECT = {'leverage_max': None, 'margin_mode': None, 'multi_assets': None}


# ---------------------------------------------------------------- 小工具
def ro_rows(db_path, sql, args=()):
    uri = 'file:%s?mode=ro' % urllib.parse.quote(db_path)
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def write_evidence(name, obj):
    B.write_json(os.path.join(EV, name), obj)


def data_root(mode):
    return multi_cfg.DRY_DATA_ROOT if mode == 'dry' else None


def clean_state(mode, tag):
    """把上一个用例留下的状态目录挪走（留作证据，不删）。"""
    path = D.state_dir(data_root(mode))
    if not H.inside_sandbox(path):
        raise AssertionError('state dir outside the evidence root: %s' % path)
    B.move_aside(path, os.path.join(EV, 'state_moved', tag))


def stamp(path, ms):
    os.utime(path, (ms / 1000.0, ms / 1000.0))


def quiet_budget():
    """真实大小的权重预算，等待只记不睡。"""
    return WeightBudget(multi_cfg.WEIGHT_BUDGET_PER_MIN, sleep=B.SleepRecorder())


class Clock:
    """注入时钟（毫秒），从墙上时间开始；调用一次返回当前值，测试自己拨。"""

    def __init__(self, start=None):
        self.ms = int(start if start is not None else B.now_ms())

    def __call__(self):
        return self.ms

    def advance(self, ms):
        self.ms += int(ms)


class StepClock:
    """每次调用前进 1 毫秒的注入时钟（S2-T-41：构造账本时的写入早于 write_pointer）。"""

    def __init__(self, start=None):
        self.ms = int(start if start is not None else B.now_ms())
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            self.ms += 1
            return self.ms


class Counted:
    """原许可的桩外壳：记调用次数，原样转给原许可。"""

    def __init__(self, fn):
        self.fn, self.calls = fn, 0

    def __call__(self, *args):
        self.calls += 1
        return self.fn(*args)


def exchange_info_row(base, status='TRADING'):
    """/fapi/v1/exchangeInfo 的一行（写法同 test_p2_permit_cycle.exchange_info_row）。"""
    return {
        'symbol': base + 'USDT', 'pair': base + 'USDT', 'contractType': 'PERPETUAL', 'deliveryDate': 4133404800000,
        'onboardDate': 1600000000000, 'status': status, 'baseAsset': base, 'quoteAsset': 'USDT',
        'marginAsset': 'USDT', 'pricePrecision': 3, 'quantityPrecision': 3, 'baseAssetPrecision': 8,
        'quotePrecision': 8, 'underlyingType': 'COIN', 'underlyingSubType': [],
        'filters': [{'filterType': 'PRICE_FILTER', 'tickSize': '0.001', 'minPrice': '0.001', 'maxPrice': '1000000'},
                    {'filterType': 'LOT_SIZE', 'stepSize': '0.001', 'minQty': '0.001', 'maxQty': '1000000'},
                    {'filterType': 'MARKET_LOT_SIZE', 'stepSize': '0.001', 'minQty': '0.001', 'maxQty': '1000000'},
                    {'filterType': 'MIN_NOTIONAL', 'notional': '5'}],
        'orderTypes': ['LIMIT', 'MARKET', 'STOP', 'STOP_MARKET', 'TAKE_PROFIT', 'TAKE_PROFIT_MARKET'],
        'timeInForce': ['GTC', 'IOC', 'FOK', 'GTX']}


class GSim(sim_multi.MultiSim):
    """MultiSim + ① 按币自定义市场（精度、最小数量、最小名义、MARKET_LOT_SIZE 限额与步长）；② V2 positionRisk 像真实
    Binance 一样每个合约每个方向一行（含零仓）；③ 持仓模式开关 dual；④ exchangeInfo（市场信息刷新）；
    ⑤ numeric_algo=True 时 openAlgoOrders 回数字 algoId（真实 Binance 的样子，R-10 ③）。"""

    def __init__(self, bases, specs=None, numeric_algo=False, **kwargs):
        self.specs = dict(specs or {})
        self.numeric_algo = numeric_algo
        self.dual = True
        super().__init__(bases, **kwargs)

    def markets(self):
        out = []
        for base in self.bases:
            m = sim_multi.market(base, active=base not in self.inactive)
            spec = self.specs.get(base) or {}
            if 'step' in spec:
                m['precision']['amount'] = spec['step']
            if 'amount_min' in spec:
                m['limits']['amount']['min'] = spec['amount_min']
            if 'cost_min' in spec:
                m['limits']['cost']['min'] = spec['cost_min']
            if 'market_min' in spec or 'market_max' in spec:
                m['limits']['market'] = {'min': spec.get('market_min'), 'max': spec.get('market_max')}
            if 'market_step' in spec:
                m['info']['filters'].append({'filterType': 'MARKET_LOT_SIZE', 'stepSize': spec['market_step'],
                                             'minQty': '0.001', 'maxQty': '1000000'})
            out.append(m)
        return out

    def _algo_row(self, aid, entry):
        row = sim_multi.MultiSim._algo_row(aid, entry)
        if self.numeric_algo:
            row['algoId'] = int(aid)
        return row

    def _get(self, client, path, q, sym, now_ms, url, headers, body):
        if path.endswith('/positionSide/dual'):
            return {'dualSidePosition': self.dual}
        if path.endswith('/exchangeInfo'):
            rows = [exchange_info_row(b) for b in self.bases] if path.endswith('/fapi/v1/exchangeInfo') else []
            return {'timezone': 'UTC', 'serverTime': now_ms, 'rateLimits': [], 'exchangeFilters': [], 'symbols': rows}
        if path.endswith('/fapi/v2/positionRisk'):
            rows = super()._get(client, path, q, sym, now_ms, url, headers, body)
            have = {(r['symbol'], r['positionSide']) for r in rows}
            for base in self.bases:
                market_id = base + 'USDT'
                for ps in ('LONG', 'SHORT'):
                    if (market_id, ps) not in have and (not sym or sym == market_id):
                        rows.append({'symbol': market_id, 'positionSide': ps, 'positionAmt': '0', 'entryPrice': '0',
                                     'markPrice': repr(self.last_price(market_id)), 'unRealizedProfit': '0',
                                     'liquidationPrice': '0', 'notional': '0', 'marginAsset': 'USDT',
                                     'leverage': str(self.leverage.get(market_id, '20')),
                                     'marginType': str(self.margin_type.get(market_id, 'cross')),
                                     'isolatedMargin': '0', 'updateTime': now_ms})
            return rows
        return super()._get(client, path, q, sym, now_ms, url, headers, body)


def algo_entry(market_id, side='SELL', position_side='LONG', trigger='95', qty='0.5', status='NEW'):
    return {'status': status, 'symbol': market_id, 'side': side, 'positionSide': position_side,
            'triggerPrice': trigger, 'quantity': qty, 'type': 'STOP_MARKET', 'clientAlgoId': None, 'createTime': 1}


def normal_order(order_id, market_id, order_type='LIMIT', client_id=None, side='BUY', position_side='LONG'):
    return {'orderId': order_id, 'symbol': market_id, 'status': 'NEW', 'type': order_type, 'side': side,
            'positionSide': position_side, 'clientOrderId': client_id or ('manual-%d' % order_id), 'origQty': '1',
            'price': '50', 'stopPrice': '0', 'reduceOnly': False, 'closePosition': False}


def position_rows(positions):
    """[(base, side, contracts[, mark[, liq]])] → 调度器 _account_rows 的行。"""
    rows = []
    for item in positions:
        base, side, contracts = item[0], item[1], float(item[2])
        mark = float(item[3]) if len(item) > 3 else 100.0
        liq = item[4] if len(item) > 4 else None
        rows.append({'symbol': base + '/USDT', 'side': side, 'contracts': contracts, 'mark_price': mark,
                     'notional': contracts * mark, 'unrealized_pnl': 0.0, 'liquidation_price': liq,
                     'initial_margin': None})
    return rows


def untracked_rows(untracked):
    return [{'symbol': base + '/USDT', 'side': side, 'contracts': float(c), 'notional': float(c) * 100.0}
            for base, side, c in untracked]


class UnitRig:
    """真实账本、真实池（真实模式、假交易所、假密钥）、真实开仓许可、HoldStore、OpenGuard；注入时钟。
    mode 是账本 / 开仓许可 / 外包层的模式（池一律真实模式：dry 的外包层用例由测试直接给挂单清单）。"""

    def __init__(self, name, bases, *, mode='live', sim=None, listed=None, fields=None, held=()):
        self.name, self.mode, self.bases = name, mode, tuple(bases)
        self.dir = os.path.join(EV, 'unit', name)
        os.makedirs(self.dir, exist_ok=True)
        self.clock = Clock()
        self.sim = sim or GSim(self.bases)
        self.db = os.path.join(self.dir, 'engine_%s.sqlite' % uuid.uuid4().hex[:8])
        self.ledger = EngineLedger(self.db, mode, self.clock)
        self.pool = ExchangePool('live', 3, self.ledger, lambda: 0.0, self.clock, self.sim.client_factory)
        self.pool.budget = quiet_budget()                 # 建客户端之前换上（同 B.Engine）
        self.pool.start()
        self.client = self.pool.client_for_thread()
        self.bridge = os.path.join(self.dir, 'bridge')
        self.fields = {'live_confirm': True, 'kernel_boot_id': 'kernel-s2g-%d' % os.getpid()} if mode == 'live' else {}
        self.fields.update(fields or {})
        self.listed = tuple(self.bases if listed is None else listed)
        self.list_fields = {}
        self.gate, self.version = 'stopped', 1
        self.write_control()
        self.reader = ControlReader(self.bridge, self.clock)
        self.held = set(held)
        self.arbiter = OpenArbiter(mode, self.reader, self.pool.rate, self.ledger, lambda: set(self.held), self.clock)
        self.arbiter.note_settings(self.reader.read_settings())         # D15：读到「已停止」解锁
        self.gate, self.version = 'running', self.version + 1
        self.write_control()
        self.cycle_id = 0
        self.new_guard()

    def new_guard(self, holds=None, arbiter='same'):
        self.holds = holds or HoldStore(self.ledger, self.clock)
        self.guard = OpenGuard(self.mode, 'short', self.pool, self.ledger, self.holds, self.clock,
                               arbiter=self.arbiter if arbiter == 'same' else arbiter, cid_prefixes=CID_PREFIXES)
        return self.guard

    def write_control(self, settings_ms=None):
        now = self.clock()
        B.write_json(os.path.join(self.bridge, 'control', 'settings.json'),
                     B.settings_doc(self.gate, self.version, written_ms=now if settings_ms is None else settings_ms,
                                    **self.fields))
        B.write_json(os.path.join(self.bridge, 'control', 'watchlist.json'),
                     B.watchlist_doc(self.listed, now - 3600_000, written_ms=now, **self.list_fields))

    def open_cycle(self, model='m1', untracked=(), config=None, available=None, leverage_of=None, selfcheck_ok=True,
                   guard=True, write=True):
        self.cycle_id += 1
        if write:
            self.write_control()
        settings = self.reader.read_settings()
        if guard:
            self.guard.begin_cycle(SimpleNamespace(cycle_id=self.cycle_id, model=model),
                                   {'untracked': untracked_rows(untracked)}, {'config': config}, settings)
        self.arbiter.begin_cycle(self.cycle_id, 'short', model, selfcheck_ok, '' if selfcheck_ok else 'hedge_mode',
                                 {'ok': True, 'equity': 1000.0, 'gross_notional': 0.0, 'available': available,
                                  'leverage_of': dict(leverage_of or {})},
                                 [b + '/USDT' for b in self.listed], settings)
        return settings

    def ask(self, base, info=None, notional=10.0, side='long', guard=True):
        symbol = base + '/USDT'
        counted = Counted(self.arbiter.permit_for(symbol))
        permit = self.guard.wrap(counted, symbol, self.client) if guard else counted
        return permit(symbol, side, notional, info), counted.calls

    def reconcile(self, positions=(), untracked=(), listed=None, model='m1', orders='read', config='read', guard=None,
                  read_ms=None, expected=None):
        guard = guard or self.guard
        self.cycle_id += 1
        ctx = SimpleNamespace(cycle_id=self.cycle_id, model=model,
                              listed={b + '/USDT' for b in (self.listed if listed is None else listed)},
                              qty_check={}, account_ext={}, symbol_config={}, expected=dict(expected or NO_EXPECT))
        if orders == 'read':
            orders = guard.read_exchange_orders(self.client)
        account = {'positions': position_rows(positions), 'orders': orders,
                   'positions_read_ms': self.clock() if read_ms is None else read_ms,
                   'config': guard.read_account_config(self.client) if config == 'read' else config}
        guard.reconcile(ctx, account, {'untracked': untracked_rows(untracked), 'anomalies': []}, self.client)
        return ctx, account

    # ---- 账本读取 ----
    def mark(self):
        return ro_rows(self.db, 'SELECT COALESCE(MAX(id), 0) AS n FROM gate_event')[0]['n']

    def events(self, mark=0, reason=None):
        rows = ro_rows(self.db, 'SELECT id, reason, symbol, detail, cycle_id FROM gate_event WHERE id > ? ORDER BY id',
                       (mark,))
        return [r for r in rows if reason is None or r['reason'] == reason]

    def state(self, key):
        found = ro_rows(self.db, 'SELECT value FROM engine_state WHERE key = ?', (key,))
        return found[0]['value'] if found else None

    def state_json(self, key):
        value = self.state(key)
        return None if value is None else json.loads(value)

    def denials(self):
        return int(self.state('denials_today') or 0)

    def close(self):
        self.ledger.close()

    # ---- 状态文件（按注入时钟设修改时刻）----
    def trailing(self, base, side, stop_id, stop_price=95.0, has_position=True, pending=(), tf=TF_S, age_ms=60_000):
        path = D.trailing_record_path(data_root(self.mode), base + '/USDT', tf)
        B.write_json(path, {'has_position': has_position, 'side': side, 'binance_stop_order_id': stop_id,
                            'current_stop_loss': stop_price, 'pending_cancel_order_ids': list(pending),
                            'position_amount': 0.5, 'entry_price': 100.0, 'kline_cycle_count': 1})
        stamp(path, self.clock() - age_ms)
        return path

    def record(self, base, side, amount, age_ms=60_000):
        path = D.position_record_path(data_root(self.mode), 'short', base + '/USDT')
        B.write_json(path, {'side': side, 'amount': amount, 'entry_price': 100.0, 'entry_time': '2026-12-13T00:00:00',
                            'timeframe_short': TF_S, 'timeframe_long': TF_L})
        stamp(path, self.clock() - age_ms)
        return path


def ltc_info(numpy_values=False):
    price, qty = 66.45, 10.0 / 66.45
    if numpy_values:
        return {'program': 'short_term', 'signal': 'LONG', 'price': np.float64(price), 'quantity': np.float64(qty)}
    return {'program': 'short_term', 'signal': 'LONG', 'price': price, 'quantity': qty}


EXCHANGE_SPECS = {
    'LTC': {'step': 0.001, 'cost_min': 20},                          # 最小名义 20：截断后 0.15 × 66.45 = 9.9675
    'UNI': {'step': 1, 'amount_min': 1, 'cost_min': 5},              # 截断后 1 × 5.123 = 5.123，仍满足
    'PZ': {'step': 1},                                               # 数量 0.5 截断成 0：precision_zero
    'MQ': {'step': 0.1, 'amount_min': 1},                            # 截断后 0.5 < 1：min_qty
    'MM': {'step': 0.1, 'amount_min': 0.1, 'market_min': 2, 'market_max': 100},     # market_min_qty
    'MX': {'step': 0.1, 'amount_min': 0.1, 'market_min': 0.1, 'market_max': 5},     # market_max_qty
    'MS': {'step': 0.1, 'amount_min': 0.1, 'market_step': '0.5'},                   # market_step
}


class GEngine(B.Engine):
    """test_p2_bridge_commands.Engine 的引擎对象，另按 E2-11 装上外包层（use_guard=False 时与 B.Engine 相同）。"""

    def __init__(self, *args, use_guard=True, **kwargs):
        kwargs.setdefault('budget', quiet_budget())
        super().__init__(*args, **kwargs)
        self.use_guard = use_guard
        self.guard = self.holds = None

    def start(self):
        super().start()
        if not self.use_guard:
            return self
        self.dispatcher.shutdown()                  # B.Engine 建的那一个（还没跑过任何一轮）换成装了外包层的
        self.holds = HoldStore(self.ledger, None)
        self.guard = OpenGuard(self.mode, 'short', self.pool, self.ledger, self.holds, None, arbiter=self.arbiter,
                               cid_prefixes=CID_PREFIXES)
        self.pool.hooks.hold_sink = self.guard.hold_from_pool
        self.pool.hooks.margin_listener = self.arbiter.note_insufficient_funds
        self.dispatcher = D.Dispatcher('short', self.mode, self.pool, self.ledger, self.arbiter, self.reader,
                                       self.daily_reset, self.selfcheck, now_ms=None, workers=self.workers,
                                       guard=self.guard)
        self.stack.callback(self.dispatcher.shutdown)
        self.runner = CommandRunner(self.mode, self.dispatcher, self.pool, self.ledger, self.reader, None)
        return self

    def gate_events(self, cycle_id):
        return self.rows('SELECT reason, symbol, detail FROM gate_event WHERE cycle_id = ? ORDER BY id', (cycle_id,))

    def orders_of(self, cycle_id, base=None):
        rows = self.rows('SELECT * FROM order_event WHERE cycle_id = ? ORDER BY id', (cycle_id,))
        return [r for r in rows if base is None or r['symbol'] == base + '/USDT']


def prepare_short(eng, base, last=100.0):
    """先让这个币开一笔空仓的准备：短周期 DMR 在零上、长周期趋势向下（写法同 test_p2_permit_cycle PCA 的 CCC）。"""
    eng.sim.set_path(base + 'USDT', TF_S, 'up')
    eng.sim.set_path(base + 'USDT', TF_L, 'down')
    eng.sim.set_price(base + 'USDT', last)


def cross_down_to(eng, base, last):
    eng.sim.set_path(base + 'USDT', TF_S, B.cross_to(last, 'down'))
    eng.sim.set_price(base + 'USDT', last)


def reverse_up_to(eng, base, last):
    """持空仓时长周期趋势转上、短周期 DMR 上穿零轴：原策略先平空、再问开多的许可（反手）。"""
    eng.sim.set_path(base + 'USDT', TF_L, 'up')
    eng.sim.set_path(base + 'USDT', TF_S, B.cross_to(last, 'up'))
    eng.sim.set_price(base + 'USDT', last)


# ====================================================================================================== S2-T-20
class S2G20HoldStore(unittest.TestCase):
    maxDiff = None

    def test_01_add_merge_update_clear_and_rebuild(self):
        clock = Clock()
        db = os.path.join(EV, 'unit', 't20_basic.sqlite')
        os.makedirs(os.path.dirname(db), exist_ok=True)
        ledger = EngineLedger(db, 'live', clock)
        try:
            holds = HoldStore(ledger, clock)
            self.assertFalse(holds.rebuilt)
            self.assertEqual(json.loads(ledger.get_state('open_holds')), {})       # 启动时写一次（空表）
            self.assertTrue(holds.put('HA/USDT:USDT', 'qty_mismatch', 'side=long engine=1', cid=None))
            clock.advance(1000)
            self.assertTrue(holds.put('HA/USDT', 'foreign_order', 'kind=normal id=1', ref_ids=['1']))
            clock.advance(1000)
            self.assertFalse(holds.put('HA/USDT', 'foreign_order', 'kind=normal id=2', ref_ids=['2', '1']))   # 同原因合并
            got = holds.get('HA/USDT:USDT')                                       # 两种写法都认
            self.assertEqual(got, holds.get('HA/USDT'))
            self.assertEqual([i['reason'] for i in got['items']], ['qty_mismatch', 'foreign_order'])
            self.assertEqual(got['items'][1]['ref_ids'], ['1', '2'])
            self.assertEqual(got['since_ms'], got['items'][0]['since_ms'])
            holds.update_item('HA/USDT', 'foreign_order', clean_cycles=1, checks=3, detail='ignored')
            self.assertFalse(holds.put('HA/USDT', 'foreign_order', 'again', ref_ids=['3']))   # clean_cycles 归 0
            item = holds.get('HA/USDT')['items'][1]
            self.assertEqual((item['clean_cycles'], item['checks'], item['detail'], item['ref_ids']),
                             (0, 3, 'kind=normal id=1', ['1', '2', '3']))
            stored = json.loads(ledger.get_state('open_holds'))
            self.assertEqual(sorted(stored), ['HA/USDT'])
            self.assertEqual(sorted(stored['HA/USDT']['items'][0]), ['checks', 'cid', 'clean_cycles', 'detail', 'filled',
                                                                     'reason', 'ref_ids', 'sent_ms', 'since_ms'])
            # 重建（引擎重启）后仍在，并且启动时重写一次（更新时间晚于这次启动）
            clock.advance(5000)
            restarted = HoldStore(ledger, clock)
            self.assertFalse(restarted.rebuilt)
            self.assertEqual(restarted.all(), holds.all())
            updated = ro_rows(db, "SELECT updated_ms FROM engine_state WHERE key = 'open_holds'")[0]['updated_ms']
            self.assertEqual(updated, clock())
            # 逐项解除、整币解除各写事件
            removed = restarted.clear_item('HA/USDT', 'qty_mismatch', 'auto:qty_consistent', after_cycles=2)
            self.assertEqual(removed['reason'], 'qty_mismatch')
            self.assertIsNone(restarted.clear_item('HA/USDT', 'qty_mismatch', 'auto:qty_consistent'))
            whole = restarted.clear('HA/USDT', 'command:op-1', operator='lead')
            self.assertEqual([i['reason'] for i in whole['items']], ['foreign_order'])
            self.assertIsNone(restarted.clear('HA/USDT', 'command:op-2'))
            self.assertEqual(restarted.all(), {})
            self.assertEqual(json.loads(ledger.get_state('open_holds')), {})
            events = ro_rows(db, "SELECT reason, symbol, detail, cycle_id FROM gate_event ORDER BY id")
            self.assertEqual(events, [
                {'reason': 'open_hold_cleared', 'symbol': 'HA/USDT', 'cycle_id': None,
                 'detail': 'reason=qty_mismatch by=auto:qty_consistent after_cycles=2 operator=-'},
                {'reason': 'open_hold_cleared', 'symbol': 'HA/USDT', 'cycle_id': None,
                 'detail': 'reason=foreign_order by=command:op-1 after_cycles=0 operator=lead'}])
        finally:
            ledger.close()

    def test_02_bad_json_gives_an_empty_table_and_one_event(self):
        clock = Clock()
        db = os.path.join(EV, 'unit', 't20_bad.sqlite')
        ledger = EngineLedger(db, 'live', clock)
        try:
            for raw in ('{not json', '[1, 2]'):
                ledger.set_state('open_holds', raw)
                mark = ro_rows(db, 'SELECT COALESCE(MAX(id), 0) AS n FROM gate_event')[0]['n']
                holds = HoldStore(ledger, clock)
                self.assertTrue(holds.rebuilt)
                self.assertEqual(holds.all(), {})
                self.assertEqual(json.loads(ledger.get_state('open_holds')), {})
                self.assertEqual(ro_rows(db, 'SELECT reason, symbol, detail FROM gate_event WHERE id > ?', (mark,)),
                                 [{'reason': 'open_holds_unreadable', 'symbol': None, 'detail': 'raw_len=%d' % len(raw)}])
        finally:
            ledger.close()

    def test_03_m1_first_reconcile_after_rebuild_re_holds_and_re_writes_once(self):
        """v1.1 m1：坏 JSON 重建后第一次 reconcile，仍在交易所上的外来普通挂单、仍不一致的数量重新进表并重新写事件；
        第二轮不再重复写。"""
        clean_state('live', 't20_m1')
        rig = UnitRig('t20_m1', ('HA', 'HB'))
        try:
            rig.sim.open_orders = [normal_order(9001, 'HAUSDT')]
            rig.record('HB', 'long', 49.0)
            positions = [('HB', 'long', 50.0)]
            mark = rig.mark()
            rig.reconcile(positions=positions)
            self.assertEqual(sorted((e['reason'], e['symbol']) for e in rig.events(mark)),
                             [('foreign_order', 'HA/USDT'), ('qty_mismatch', 'HB/USDT')])
            self.assertEqual(sorted(rig.holds.all()), ['HA/USDT', 'HB/USDT'])
            # 账本里的暂停表坏了：按空表重建，第一次核对把上一轮的外来单清单、数量不一致的集合当作空
            rig.ledger.set_state('open_holds', '{"HA/USDT": ')
            mark = rig.mark()
            guard = rig.new_guard()
            self.assertTrue(rig.holds.rebuilt)
            rig.reconcile(positions=positions, guard=guard)
            self.assertEqual(sorted((e['reason'], e['symbol'] or '') for e in rig.events(mark)),
                             [('foreign_order', 'HA/USDT'), ('open_holds_unreadable', ''), ('qty_mismatch', 'HB/USDT')])
            self.assertFalse(rig.holds.rebuilt)
            self.assertEqual({s: [i['reason'] for i in e['items']] for s, e in rig.holds.all().items()},
                             {'HA/USDT': ['foreign_order'], 'HB/USDT': ['qty_mismatch']})
            self.assertEqual(rig.holds.get('HA/USDT')['items'][0]['ref_ids'], ['9001'])
            mark = rig.mark()
            rig.reconcile(positions=positions, guard=guard)
            self.assertEqual(rig.events(mark), [])                      # 第二轮不再重复写
        finally:
            rig.close()

    def test_04_pool_hold_sink_is_live_only(self):
        rig = UnitRig('t20_sink_dry', ('HA',), mode='dry')
        try:
            rig.guard.hold_from_pool('HA/USDT', 'open_outcome_unknown', 'cid=x', 'x', rig.clock(), filled=False)
            self.assertEqual(rig.holds.all(), {})                      # §0.3 补决定 2：演练不进暂停表
        finally:
            rig.close()
        rig = UnitRig('t20_sink_live', ('HA',))
        try:
            rig.guard.hold_from_pool('HA/USDT', 'open_outcome_unknown', 'cid=x verify=not_found', 'x', 123, filled=False)
            item = rig.holds.get('HA/USDT')['items'][0]
            self.assertEqual((item['reason'], item['cid'], item['sent_ms'], item['ref_ids'], item['filled']),
                             ('open_outcome_unknown', 'x', 123, ['x'], False))
        finally:
            rig.close()

    def test_05_fix1_e2s1_read_error_is_not_mistaken_for_a_missing_key(self):
        """修复第 1 轮 E2-S-1：账本替身让 get_state('open_holds') 记一次账本错误并返回 None（EngineLedger._run 吞掉
        异常时就是这样）。重试一次：第二次读成功 → 照常恢复、不写事件；两次都出错（或 get_state 抛异常）→ 按「解析
        不了」处理：rebuilt 为真、写 open_holds_unreadable raw_len=-1、按空表开始并照约定 persist 一次。"""
        clock = Clock()
        db = os.path.join(EV, 'unit', 't20_read_error.sqlite')
        os.makedirs(os.path.dirname(db), exist_ok=True)
        ledger = EngineLedger(db, 'live', clock)
        real_get = ledger.get_state
        calls = []

        def failing(fail_times, raise_instead=False):
            def get_state(key, default=None):
                if key == 'open_holds':
                    calls.append(key)
                    if len(calls) <= fail_times:
                        if raise_instead:
                            raise sqlite3.OperationalError('disk I/O error')
                        ledger._note_error('get_state', sqlite3.OperationalError('disk I/O error'))
                        return default
                return real_get(key, default)
            return get_state

        def new_events(mark):
            return ro_rows(db, 'SELECT reason, symbol, detail FROM gate_event WHERE id > ? ORDER BY id', (mark,))

        def last_id():
            return ro_rows(db, 'SELECT COALESCE(MAX(id), 0) AS n FROM gate_event')[0]['n']

        try:
            seed = HoldStore(ledger, clock)
            seed.put('HA/USDT', 'open_outcome_unknown', 'cid=c1', cid='c1', sent_ms=clock(), ref_ids=['c1'])
            table = seed.all()
            # 第一次出错、第二次读成功：照常恢复
            mark, before = last_id(), ledger.errors
            with mock.patch.object(ledger, 'get_state', side_effect=failing(1)):
                holds = HoldStore(ledger, clock)
            self.assertEqual((len(calls), ledger.errors - before), (2, 1))
            self.assertFalse(holds.rebuilt)
            self.assertEqual(holds.all(), table)
            self.assertEqual(new_events(mark), [])
            # 两次都出错（记错误、返回 None）：不当作「键不存在」
            for raise_instead in (False, True):
                calls.clear()
                seed = HoldStore(ledger, clock)
                seed.put('HA/USDT', 'open_outcome_unknown', 'cid=c1', cid='c1', sent_ms=clock(), ref_ids=['c1'])
                mark = last_id()
                with mock.patch.object(ledger, 'get_state', side_effect=failing(2, raise_instead)):
                    holds = HoldStore(ledger, clock)
                self.assertEqual(len(calls), 2)                                      # 重试了一次
                self.assertTrue(holds.rebuilt)
                self.assertEqual(holds.all(), {})
                self.assertEqual(json.loads(real_get('open_holds')), {})              # 照约定 persist 一次
                self.assertEqual(new_events(mark),
                                 [{'reason': 'open_holds_unreadable', 'symbol': None, 'detail': 'raw_len=-1'}])
            # 键确实不存在（读取没出错）：照旧按空表开始、不写事件
            fresh_db = os.path.join(EV, 'unit', 't20_read_error_fresh.sqlite')
            fresh = EngineLedger(fresh_db, 'live', clock)
            try:
                holds = HoldStore(fresh, clock)
                self.assertFalse(holds.rebuilt)
                self.assertEqual(ro_rows(fresh_db, 'SELECT reason FROM gate_event'), [])
            finally:
                fresh.close()
        finally:
            ledger.close()

    def test_06_fix1_e2s2a_rebuild_first_round_normal_read_fails_then_re_holds(self):
        """修复第 1 轮 E2-S-2 A（v1.1 m1）：暂停表重建后的第一轮普通挂单回 503 —— 外来普通挂单按 D-S-14 原样沿用、
        不写事件、不进表，「把上一轮当作空」留给普通挂单的下一次成功读取（holds.rebuilt 仍为真）；第二轮读成功 →
        重新写 foreign_order 并进表、rebuilt 置回假；第三轮不重复。数量不一致照旧只在第一轮重报。"""
        clean_state('live', 't20_m1_fail')
        rig = UnitRig('t20_m1_fail', ('HA', 'HB'))
        try:
            rig.sim.open_orders = [normal_order(9001, 'HAUSDT')]
            rig.record('HB', 'long', 49.0)
            positions = [('HB', 'long', 50.0)]
            rig.reconcile(positions=positions)
            self.assertEqual(sorted(rig.holds.all()), ['HA/USDT', 'HB/USDT'])
            rig.ledger.set_state('open_holds', '{"HA/USDT": ')
            guard = rig.new_guard()
            self.assertTrue(rig.holds.rebuilt)
            rig.clock.advance(60_000)
            rig.sim.inject_http('/fapi/v1/openOrders', status=503, times=1)
            mark = rig.mark()
            rig.reconcile(positions=positions, guard=guard)
            self.assertEqual([(e['reason'], e['symbol']) for e in rig.events(mark)], [('qty_mismatch', 'HB/USDT')])
            self.assertTrue(rig.holds.rebuilt)                                   # 普通挂单这一种还没用掉
            self.assertEqual(sorted(rig.holds.all()), ['HB/USDT'])
            doc = rig.state_json('exchange_orders')
            self.assertEqual((doc['read_ok'], [(i['kind'], i['id']) for i in doc['foreign']]),
                             (False, [('normal', '9001')]))
            rig.clock.advance(60_000)
            mark = rig.mark()
            rig.reconcile(positions=positions, guard=guard)
            self.assertEqual([(e['reason'], e['symbol']) for e in rig.events(mark)], [('foreign_order', 'HA/USDT')])
            self.assertFalse(rig.holds.rebuilt)
            self.assertEqual({s: [i['reason'] for i in e['items']] for s, e in rig.holds.all().items()},
                             {'HA/USDT': ['foreign_order'], 'HB/USDT': ['qty_mismatch']})
            self.assertEqual(rig.holds.get('HA/USDT')['items'][0]['ref_ids'], ['9001'])
            rig.clock.advance(60_000)
            mark = rig.mark()
            rig.reconcile(positions=positions, guard=guard)
            self.assertEqual(rig.events(mark), [])
        finally:
            rig.close()


# ====================================================================================================== S2-T-21
class S2G21ExchangeRule(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        bases = ('LTC', 'UNI', 'PZ', 'MQ', 'MM', 'MX', 'MS')
        cls.rig = UnitRig('t21', bases, sim=GSim(bases, specs=EXCHANGE_SPECS), listed=bases + ('NM',))

    @classmethod
    def tearDownClass(cls):
        cls.rig.close()

    def approved(self):
        return self.rig.arbiter.status()['approved_notional']

    def assert_rule(self, base, info, rule, detail_bits=()):
        rig = self.rig
        mark, denials, approved = rig.mark(), rig.denials(), self.approved()
        result, calls = rig.ask(base, info)
        self.assertEqual(result, (False, 'exchange_rule'))
        self.assertEqual(calls, 0, '原许可不该被调用')
        events = rig.events(mark)
        self.assertEqual([(e['reason'], e['symbol'], e['cycle_id']) for e in events],
                         [('exchange_rule', base + '/USDT', rig.cycle_id)])
        self.assertTrue(events[0]['detail'].startswith('rule=%s ' % rule), events[0]['detail'])
        for bit in detail_bits:
            self.assertIn(bit, events[0]['detail'])
        self.assertEqual(rig.denials(), denials + 1)
        self.assertEqual(self.approved(), approved)
        return events[0]['detail']

    def test_01_ltc_min_notional_is_denied_uni_passes_and_the_permit_is_asked(self):
        rig = self.rig
        rig.open_cycle()
        detail = self.assert_rule('LTC', ltc_info(), 'min_notional',
                                  ('need=20 ', 'got=9.9675 ', 'price=66.45 ', 'qty_trunc=0.15 ', 'notional=10'))
        self.assertEqual(detail, 'rule=min_notional need=20 got=9.9675 price=66.45 qty_req=0.1504890895 '
                                 'qty_trunc=0.15 notional=10')
        mark = rig.mark()
        result, calls = rig.ask('UNI', {'price': 5.123, 'quantity': 10.0 / 5.123})
        self.assertEqual((result, calls), ((True, ''), 1))
        self.assertEqual(rig.events(mark), [])
        self.assertEqual(self.approved(), 10.0)

    def test_02_s2t14_second_half_numpy_float64_quantity_and_price(self):
        """R-10 ①（报告里记为 S2-T-14 后一半）：原策略的数量可能是 numpy.float64；外包层规则检查照常判。"""
        rig = self.rig
        rig.open_cycle()
        self.assert_rule('LTC', ltc_info(numpy_values=True), 'min_notional', ('got=9.9675 ', 'qty_trunc=0.15 '))
        mark = rig.mark()
        result, calls = rig.ask('UNI', {'price': np.float64(5.123), 'quantity': np.float64(10.0) / np.float64(5.123)})
        self.assertEqual((result, calls), ((True, ''), 1))           # 放行，并调到原许可
        self.assertEqual(rig.events(mark), [])

    def test_03_info_without_price_is_not_judged(self):
        rig = self.rig
        rig.open_cycle()
        for info in ({'quantity': 0.15}, {'price': 66.45}, None, {'price': 0, 'quantity': 1}, 'not-a-dict'):
            mark = rig.mark()
            result, calls = rig.ask('LTC', info)
            self.assertEqual((result, calls), ((True, ''), 1), info)
            self.assertEqual(rig.events(mark), [])

    def test_04_each_rule_once(self):
        rig = self.rig
        rig.open_cycle()
        self.assert_rule('PZ', {'price': 30.0, 'quantity': 0.5}, 'precision_zero', ('need=1 ', 'got=0.5 '))
        self.assert_rule('MQ', {'price': 30.0, 'quantity': 0.5}, 'min_qty', ('need=1 ', 'got=0.5 '))
        self.assert_rule('MM', {'price': 10.0, 'quantity': 1.5}, 'market_min_qty', ('need=2 ', 'got=1.5 '))
        self.assert_rule('MX', {'price': 1.0, 'quantity': 10.0}, 'market_max_qty', ('need=5 ', 'got=10 '))
        self.assert_rule('MS', {'price': 10.0, 'quantity': 1.3}, 'market_step', ('need=0.5 ', 'got=1.3 '))
        self.assert_rule('NM', {'price': 10.0, 'quantity': 1.0}, 'no_market', ('need=- got=- ',))
        self.assertEqual(self.approved(), 0.0)


# ====================================================================================================== S2-T-22
class S2G22Untracked(unittest.TestCase):
    def test_01_model1_untracked_same_and_opposite_side_denied_model2_not_then_released(self):
        rig = UnitRig('t22', ('UA', 'UB'))
        try:
            for side in ('short', 'long'):
                rig.open_cycle(model='m1', untracked=[('UA', side, 3.0)])
                mark = rig.mark()
                result, calls = rig.ask('UA', {'price': 100.0, 'quantity': 0.1})
                self.assertEqual((result, calls), ((False, 'untracked_position'), 0), side)
                expected = 'sides=long:%s,short:%s model=m1' % (('3', '0') if side == 'long' else ('0', '3'))
                self.assertEqual([(e['reason'], e['symbol'], e['detail']) for e in rig.events(mark)],
                                 [('untracked_position', 'UA/USDT', expected)])
                self.assertEqual(rig.ask('UB', {'price': 100.0, 'quantity': 0.1})[0], (True, ''))  # 别的币不受影响
            rig.open_cycle(model='m2', untracked=[('UA', 'short', 3.0)])
            self.assertEqual(rig.ask('UA', {'price': 100.0, 'quantity': 0.1}), ((True, ''), 1))   # 模型二不拒
            rig.open_cycle(model='m1', untracked=())                                            # 仓没了：下一轮放行
            self.assertEqual(rig.ask('UA', {'price': 100.0, 'quantity': 0.1}), ((True, ''), 1))
        finally:
            rig.close()


# ====================================================================================================== S2-T-23
class S2G23Hold(unittest.TestCase):
    def test_01_symbol_in_the_hold_table_is_denied_open_hold(self):
        rig = UnitRig('t23', ('HA', 'HB'))
        try:
            rig.holds.put('HA/USDT', 'open_outcome_unknown', 'cid=c1', cid='c1', sent_ms=1, ref_ids=['c1'])
            rig.holds.put('HA/USDT', 'qty_mismatch', 'side=long')
            since = rig.holds.get('HA/USDT')['since_ms']
            rig.open_cycle()
            mark = rig.mark()
            self.assertEqual(rig.ask('HA', {'price': 100.0, 'quantity': 0.1}), ((False, 'open_hold'), 0))
            stamp_text = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(since / 1000.0))
            self.assertEqual([(e['reason'], e['symbol'], e['detail']) for e in rig.events(mark)],
                             [('open_hold', 'HA/USDT',
                               'hold_reasons=open_outcome_unknown,qty_mismatch since=%s cid=c1' % stamp_text)])
            self.assertEqual(rig.ask('HB', {'price': 100.0, 'quantity': 0.1}), ((True, ''), 1))
        finally:
            rig.close()


# ====================================================================================================== S2-T-24
class S2G24KlineStale(unittest.TestCase):
    """端到端（演练，原策略经原入口）：K 线滞后 1.5 个周期的币反手时平仓照常下单、开仓被 data_stale 拒；
    别的币（滞后为 0）照常开仓。滞后用 MultiSim.kline_lag_ms 造（v1.2 D-I-5）。"""
    maxDiff = None

    def test_01_stale_symbol_reverse_closes_only_others_open(self):
        eng = GEngine('s2t24', ('KA', 'KB'))
        eng.start()
        try:
            prepare_short(eng, 'KA')
            eng.sim.set_path('KBUSDT', TF_S, 'down')
            eng.sim.set_path('KBUSDT', TF_L, 'up')
            seeded = eng.cycle('stopped')
            self.assertEqual((seeded['errors'], seeded['opens']), (0, 0), seeded)
            cross_down_to(eng, 'KA', 100.0)
            opened = eng.cycle('running')
            self.assertEqual(opened['opens'], 1, opened)
            self.assertEqual(eng.record('KA')['side'], 'short')
            # KA 的 K 线滞后 1.5 个短周期（长周期 2h 不受影响）；KB 照常
            reverse_up_to(eng, 'KA', 100.0)
            eng.sim.kline_lag_ms['KAUSDT'] = int(1.5 * 30 * 60000)
            eng.cross_up('KB')
            summary = eng.cycle('running')
            rows = eng.symbol_rows(summary['cycle_id'])
            ka, kb = rows['KA/USDT'], rows['KB/USDT']
            self.assertEqual((ka['signal'], ka['action'], ka['permit'], ka['permit_reason']),
                             ('LONG', 'reverse', 'denied', 'data_stale'))
            self.assertEqual((kb['action'], kb['permit']), ('open', 'granted'))
            self.assertEqual([(o['category'], o['side'], o['position_side'], o['reason'], o['result'])
                              for o in eng.orders_of(summary['cycle_id'], 'KA')],
                             [('close', 'buy', 'SHORT', 'reverse', 'dry')])                 # 平仓照常下单
            self.assertIsNone(eng.record('KA'))                                              # 没有反向开仓
            stale = [e for e in eng.gate_events(summary['cycle_id']) if e['reason'] == 'data_stale']
            self.assertEqual(len(stale), 1, eng.gate_events(summary['cycle_id']))
            self.assertEqual(stale[0]['symbol'], 'KA/USDT')
            # 滞后按合约代码作用在这个币的所有周期上：短周期 30m 一定过期；长周期 2h 视墙上时间在 2h K 线里的位置也可能
            # 过期（明细写按周期名排序的第一个过期周期）。明细里的滞后分钟数必须大于该周期的分钟数
            detail = stale[0]['detail']
            timeframe = detail.split()[0].split('=', 1)[1]
            limit = {'30m': 30, '2h': 120}.get(timeframe)
            self.assertIsNotNone(limit, detail)
            self.assertTrue(detail.endswith(' limit_min=%d' % limit), detail)
            self.assertGreater(float(detail.split('lag_min=', 1)[1].split()[0]), limit, detail)
            self.assertEqual(eng.record('KB')['side'], 'long')
            self.assertEqual(eng.sim.writes, [])
            self.assertEqual(eng.pool.kline_state('KA/USDT'), {})                            # 一轮结束清掉登记
        finally:
            eng.close()


# ====================================================================================================== S2-T-25
class S2G25Expected(unittest.TestCase):
    maxDiff = None

    def config(self, status='ok', leverage=20, margin='cross', multi=False):
        return {'status': status, 'checked_ms': 1, 'multi_assets': multi if status == 'ok' else None,
                'all': {'EA/USDT': {'leverage': leverage, 'margin_mode': margin}} if status == 'ok' else {},
                'positions': {}, 'error': None if status == 'ok' else 'ExchangeNotAvailable'}

    def run_case(self, rig, fields, config):
        rig.fields.update(fields)
        rig.version += 1
        rig.open_cycle(config=config)
        mark = rig.mark()
        result, calls = rig.ask('EA', {'price': 100.0, 'quantity': 0.1})
        return result, calls, rig.events(mark)

    def test_01_live_expected_values(self):
        rig = UnitRig('t25_live', ('EA',))
        try:
            none = {'expected_leverage_max': None, 'expected_margin_mode': None, 'expected_multi_assets': None}
            result, calls, events = self.run_case(rig, none, self.config(status='read_failed'))
            self.assertEqual((result, calls, events), ((True, ''), 1, []))          # 期望值全空：不拦（读失败也不拦）
            result, calls, events = self.run_case(rig, dict(none, expected_leverage_max=10), self.config(leverage=20))
            self.assertEqual((result, calls), ((False, 'leverage_mismatch'), 0))
            self.assertEqual(events[0]['detail'], 'leverage=20 max=10 margin_mode=cross expect_margin=- multi_assets=false '
                                                  'expect_multi=- status=ok')
            result, calls, events = self.run_case(rig, dict(none, expected_leverage_max=20), self.config(leverage=20))
            self.assertEqual((result, calls), ((True, ''), 1))                     # 等于上限不拦
            result, calls, events = self.run_case(rig, dict(none, expected_leverage_max=10),
                                                  self.config(status='read_failed'))
            self.assertEqual((result, calls), ((False, 'leverage_mismatch'), 0))
            self.assertTrue(events[0]['detail'].endswith('status=read_failed'), events[0]['detail'])
            result, calls, events = self.run_case(rig, dict(none, expected_margin_mode='cross'),
                                                  self.config(margin='isolated'))
            self.assertEqual((result, calls), ((False, 'leverage_mismatch'), 0))
            self.assertIn('margin_mode=isolated expect_margin=cross', events[0]['detail'])
            result, calls, events = self.run_case(rig, dict(none, expected_multi_assets=False), self.config(multi=True))
            self.assertEqual((result, calls), ((False, 'leverage_mismatch'), 0))
            self.assertIn('multi_assets=true expect_multi=false', events[0]['detail'])
            result, calls, events = self.run_case(rig, dict(none, expected_margin_mode='cross'), None)  # 读不到
            self.assertEqual((result, calls), ((False, 'leverage_mismatch'), 0))
            self.assertTrue(events[0]['detail'].endswith('status=read_failed'))
        finally:
            rig.close()

    def test_02_dry_never_blocks(self):
        rig = UnitRig('t25_dry', ('EA',), mode='dry')
        try:
            rig.fields.update(expected_leverage_max=1, expected_margin_mode='isolated', expected_multi_assets=True)
            rig.version += 1
            rig.open_cycle(config={'status': 'dry_not_checked', 'checked_ms': 1, 'multi_assets': None, 'all': {},
                                   'positions': {}})
            self.assertEqual(rig.ask('EA', {'price': 100.0, 'quantity': 0.1}), ((True, ''), 1))
        finally:
            rig.close()


# ====================================================================================================== S2-T-26
class S2G26GuardError(unittest.TestCase):
    def test_01_a_check_that_raises_denies_with_guard_error(self):
        rig = UnitRig('t26', ('GA',))
        try:
            rig.open_cycle()
            mark, denials = rig.mark(), rig.denials()
            with mock.patch.object(rig.pool, 'kline_state', side_effect=RuntimeError('boom ?signature=abcdef0123')):
                result, calls = rig.ask('GA', {'price': 100.0, 'quantity': 0.1})
            self.assertEqual((result, calls), ((False, 'guard_error'), 0))
            self.assertEqual([(e['reason'], e['symbol'], e['detail']) for e in rig.events(mark)],
                             [('guard_error', 'GA/USDT', 'RuntimeError: boom ?signature=***')])
            self.assertEqual(rig.denials(), denials + 1)
            with mock.patch.object(rig.holds, 'get', side_effect=OSError('disk')):
                self.assertEqual(rig.ask('GA', {'price': 100.0, 'quantity': 0.1}), ((False, 'guard_error'), 0))
            self.assertEqual(rig.ask('GA', {'price': 100.0, 'quantity': 0.1}), ((True, ''), 1))
        finally:
            rig.close()


# ====================================================================================================== S2-T-27
class S2G27SameAsGate(unittest.TestCase):
    """端到端两趟（演练）：(a) 开仓闸运行中、反手时这个币不满足交易所规则 → 外包层拒 exchange_rule，原策略发 open_denied，
    反手只平不开；(b) 同一场景但开仓闸关着 → 记 gate_closed（与现在完全相同，没有 exchange_rule）。两趟的订单、状态文件
    逐项相同，事件只差原因码。XR：数量步长 1、最小名义 9；开空时价格 5（2 张 = 10），反手时 5.1（1 张 = 5.1 < 9）。"""
    maxDiff = None

    def run_once(self, label, gate_at_reverse):
        specs = {'XR': {'step': 1, 'amount_min': 1, 'cost_min': 9}}
        eng = GEngine('s2t27_%s' % label, ('XR',), sim=GSim(('XR',), specs=specs))
        eng.start()
        try:
            prepare_short(eng, 'XR', 5.0)
            seeded = eng.cycle('stopped')
            self.assertEqual(seeded['errors'], 0, seeded)
            cross_down_to(eng, 'XR', 5.0)
            opened = eng.cycle('running')
            self.assertEqual(opened['opens'], 1, (label, opened, eng.gate_events(opened['cycle_id'])))
            self.assertEqual(eng.record('XR')['side'], 'short')
            reverse_up_to(eng, 'XR', 5.1)
            summary = eng.cycle(gate_at_reverse)
            row = eng.symbol_rows(summary['cycle_id'])['XR/USDT']
            orders = [(o['category'], o['side'], o['position_side'], o['reason'], o['result'], o['req_amount'], o['error'])
                      for o in eng.orders_of(summary['cycle_id'])]
            trailing = eng.trailing('XR') or {}
            return {'row': {k: row[k] for k in ('signal', 'action', 'permit', 'permit_reason', 'error')},
                    'orders': orders, 'record': eng.record('XR'),
                    'trailing': {k: trailing.get(k) for k in ('has_position', 'side', 'binance_stop_order_id')},
                    'book': {'%s|%s' % k: v for k, v in eng.book().items()}, 'held': sorted(eng.held()),
                    'events': [(e['reason'], e['symbol'], e['detail']) for e in eng.gate_events(summary['cycle_id'])],
                    'writes': list(eng.sim.writes)}
        finally:
            eng.close()

    def test_01_gate_running_exchange_rule_vs_gate_closed(self):
        a = self.run_once('a', 'running')
        b = self.run_once('b', 'stopped')
        write_evidence('s2t27_runs.json', {'a': a, 'b': b})
        self.assertEqual(a['row'], {'signal': 'LONG', 'action': 'reverse', 'permit': 'denied',
                                    'permit_reason': 'exchange_rule', 'error': None})
        self.assertEqual(b['row'], dict(a['row'], permit_reason='gate_closed'))
        self.assertEqual(a['orders'], [('close', 'buy', 'SHORT', 'reverse', 'dry', 2.0, None)])
        for key in ('orders', 'record', 'trailing', 'book', 'held', 'writes'):
            self.assertEqual(a[key], b[key], key)
        self.assertIsNone(a['record'])
        self.assertEqual(a['writes'], [])
        self.assertEqual([e[:2] for e in a['events']], [('exchange_rule', 'XR/USDT')])
        self.assertEqual(a['events'][0][2], 'rule=min_notional need=9 got=5.1 price=5.1 qty_req=1.960784314 qty_trunc=1 '
                                            'notional=10')
        self.assertEqual(b['events'], [('gate_closed', 'XR/USDT', 'gate=stopped')])


# ====================================================================================================== S2-T-28
class S2G28StopMissing(unittest.TestCase):
    maxDiff = None
    since = None

    @classmethod
    def setUpClass(cls):
        clean_state('live', 't28')
        cls.rig = UnitRig('t28', ('SA', 'SB', 'SC'))

    @classmethod
    def tearDownClass(cls):
        cls.rig.close()

    def test_01_missing_before_verification_is_a_warning_with_one_suspect_and_no_hold(self):
        rig = self.rig
        rig.trailing('SA', 'long', '4000000001', stop_price=95.0)
        mark = rig.mark()
        rig.reconcile(positions=[('SA', 'long', 0.5)])
        self.assertEqual([(e['reason'], e['symbol'], e['detail']) for e in rig.events(mark)], [
            ('stop_missing', 'SA/USDT', 'side=long stop_id=4000000001 stop_price=95 exch_contracts=0.5 mapping=unverified'),
            ('algo_id_mapping_suspect', None, 'missing=1 algo_count=0 sample=SA/USDT:long:4000000001')])
        items = rig.state_json('stop_missing')
        self.assertEqual(len(items), 1)
        item = items[0]
        type(self).since = item['since_ms']
        self.assertEqual({k: item[k] for k in ('symbol', 'side', 'stop_order_id', 'stop_price', 'exchange_contracts',
                                               'mapping')},
                         {'symbol': 'SA/USDT', 'side': 'long', 'stop_order_id': '4000000001', 'stop_price': 95.0,
                          'exchange_contracts': 0.5, 'mapping': 'unverified'})
        self.assertEqual(rig.holds.all(), {})
        self.assertIsNone(rig.state('algo_id_verified'))

    def test_02_next_round_does_not_repeat(self):
        rig = self.rig
        rig.clock.advance(60_000)
        mark = rig.mark()
        rig.reconcile(positions=[('SA', 'long', 0.5)])
        self.assertEqual(rig.events(mark), [])
        self.assertEqual(rig.state_json('stop_missing')[0]['since_ms'], self.since)

    def test_03_verification_rewrites_the_old_missing_without_the_suffix(self):
        rig = self.rig
        rig.clock.advance(60_000)
        rig.sim.algo['4000000002'] = algo_entry('SBUSDT')
        rig.trailing('SB', 'long', '4000000002')
        rig.trailing('SA', 'long', '4000000001', stop_price=95.0)
        mark = rig.mark()
        rig.reconcile(positions=[('SA', 'long', 0.5), ('SB', 'long', 0.5)])
        verified = rig.state_json('algo_id_verified')
        self.assertEqual((verified['symbol'], verified['id'], verified['ms']), ('SB/USDT', '4000000002', rig.clock()))
        self.assertEqual([(e['reason'], e['symbol'], e['detail']) for e in rig.events(mark)], [
            ('stop_missing', 'SA/USDT', 'side=long stop_id=4000000001 stop_price=95 exch_contracts=0.5')])
        item = rig.state_json('stop_missing')[0]
        self.assertEqual((item['mapping'], item['since_ms']), ('verified', self.since))     # since_ms 不变
        rig.clock.advance(60_000)
        mark = rig.mark()
        rig.reconcile(positions=[('SA', 'long', 0.5), ('SB', 'long', 0.5)])
        self.assertEqual(rig.events(mark), [])                                               # 再下一轮不重复

    def test_04_stop_triggered_position_gone_is_not_missing_and_the_race_window_is_skipped(self):
        rig = self.rig
        rig.clock.advance(60_000)
        mark = rig.mark()
        rig.reconcile(positions=[('SB', 'long', 0.5)])                                       # SA 的仓没了
        self.assertEqual((rig.state_json('stop_missing'), rig.events(mark)), ([], []))
        path = rig.trailing('SA', 'long', '4000000001', age_ms=500)                          # 读之前 0.5 秒刚改过
        rig.reconcile(positions=[('SA', 'long', 0.5), ('SB', 'long', 0.5)])
        self.assertEqual((rig.state_json('stop_missing'), rig.events(mark)), ([], []))
        stamp(path, rig.clock() - 60_000)

    def test_05_a_rebuilt_guard_is_still_verified(self):
        rig = self.rig
        guard = rig.new_guard()
        rig.clock.advance(60_000)
        mark = rig.mark()
        rig.reconcile(positions=[('SA', 'long', 0.5), ('SB', 'long', 0.5)], guard=guard)
        self.assertEqual([(e['reason'], e['detail']) for e in rig.events(mark)],
                         [('stop_missing', 'side=long stop_id=4000000001 stop_price=95 exch_contracts=0.5')])
        self.assertEqual(rig.state_json('stop_missing')[0]['mapping'], 'verified')

    def test_06_started_verified_but_the_previous_list_was_unverified_rewrites_once(self):
        rig = self.rig
        previous = rig.state_json('stop_missing')
        rig.ledger.set_state('stop_missing', [dict(previous[0], mapping='unverified')])
        guard = rig.new_guard()
        rig.clock.advance(60_000)
        mark = rig.mark()
        rig.reconcile(positions=[('SA', 'long', 0.5), ('SB', 'long', 0.5)], guard=guard)
        self.assertEqual([(e['reason'], e['detail']) for e in rig.events(mark)],
                         [('stop_missing', 'side=long stop_id=4000000001 stop_price=95 exch_contracts=0.5')])
        self.assertEqual(rig.state_json('stop_missing')[0]['since_ms'], previous[0]['since_ms'])
        mark = rig.mark()
        rig.reconcile(positions=[('SA', 'long', 0.5), ('SB', 'long', 0.5)], guard=guard)
        self.assertEqual(rig.events(mark), [])
        self.assertEqual(rig.holds.all(), {})                                                # 止损缺失从不进暂停表

    def test_07_r10_numeric_algo_id_still_matches_the_engine_stop_id(self):
        """R-10 ③：openAlgoOrders 回数字 algoId（真实 Binance 的样子），仍对上引擎记录的止损单号。"""
        clean_state('live', 't28_numeric')
        rig = UnitRig('t28_numeric', ('SN',), sim=GSim(('SN',), numeric_algo=True))
        try:
            rig.sim.algo['4000000077'] = algo_entry('SNUSDT')
            raw = rig.client.read_open_algo_orders()
            self.assertEqual([type(r['algoId']) for r in raw], [int])
            rig.trailing('SN', 'long', '4000000077')
            mark = rig.mark()
            rig.reconcile(positions=[('SN', 'long', 0.5)])
            self.assertEqual(rig.events(mark), [])
            self.assertEqual(rig.state_json('stop_missing'), [])
            self.assertEqual(rig.state_json('algo_id_verified')['id'], '4000000077')
            self.assertEqual(rig.state_json('exchange_orders')['foreign'], [])
        finally:
            rig.close()

    def test_08_fix1_e2s1_verified_read_error_is_re_read_and_never_rewritten(self):
        """修复第 1 轮 E2-S-1：构造时 algo_id_verified 读取出错（账本记错误、返回 None）不当作「未核实」定死：
        (a) 下一轮轮前核对再读，读到就按已核实处理，键不改写；(b) 再读也出错、本轮自证成功时，写之前先确认账本里没有
        这个键——已有就不改写；(c) 键确实没有、确认时读取出错 → 这一轮不写，下一轮确认后再写（ms 是自证那一轮的时刻）。"""
        clean_state('live', 't28_read_error')
        rig = UnitRig('t28_read_error', ('SV',))
        plan = {'fail': 0}

        def failing(ledger):
            real_get = ledger.get_state

            def get_state(key, default=None):
                if key == 'algo_id_verified' and plan['fail'] > 0:
                    plan['fail'] -= 1
                    ledger._note_error('get_state', sqlite3.OperationalError('disk I/O error'))
                    return default
                return real_get(key, default)
            return get_state

        try:
            original = {'ms': 1, 'symbol': 'SX/USDT', 'id': '1'}
            rig.ledger.set_state('algo_id_verified', original)
            rig.sim.algo['4000000088'] = algo_entry('SVUSDT')
            rig.trailing('SV', 'long', '4000000088')
            positions = [('SV', 'long', 0.5)]
            with mock.patch.object(rig.ledger, 'get_state', side_effect=failing(rig.ledger)):
                for fails, label in ((2, 'a'), (4, 'b')):
                    plan['fail'] = fails
                    guard = rig.new_guard()
                    rig.clock.advance(60_000)
                    rig.reconcile(positions=positions, guard=guard)
                    self.assertEqual(plan['fail'], 0, label)
                    self.assertEqual(rig.state_json('exchange_orders')['mapping'], 'verified', label)
                    self.assertEqual(rig.state_json('algo_id_verified'), original, label)     # 写一次，之后不改
        finally:
            rig.close()
        clean_state('live', 't28_read_error_c')
        rig = UnitRig('t28_read_error_c', ('SV',))
        try:
            rig.sim.algo['4000000088'] = algo_entry('SVUSDT')
            rig.trailing('SV', 'long', '4000000088')
            positions = [('SV', 'long', 0.5)]
            with mock.patch.object(rig.ledger, 'get_state', side_effect=failing(rig.ledger)):
                guard = rig.new_guard()
                plan['fail'] = 2
                rig.clock.advance(60_000)
                seen_ms = rig.clock()
                rig.reconcile(positions=positions, guard=guard)
                self.assertEqual(plan['fail'], 0)
                self.assertIsNone(rig.state('algo_id_verified'))                         # 确认不了：这一轮不写
                self.assertEqual(rig.state_json('exchange_orders')['mapping'], 'verified')   # 本进程已按已核实处理
                rig.clock.advance(60_000)
                rig.reconcile(positions=positions, guard=guard)
                self.assertEqual(rig.state_json('algo_id_verified'), {'ms': seen_ms, 'symbol': 'SV/USDT',
                                                                      'id': '4000000088'})
        finally:
            rig.close()


# ====================================================================================================== S2-T-29
class S2G29Foreign(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        clean_state('live', 't29')
        cls.rig = UnitRig('t29', ('FA', 'FB', 'FC', 'FD', 'FE'))
        rig = cls.rig
        rig.trailing('FA', 'long', '4100000001')                                   # 引擎当前的止损单（核实前不在交易所）
        rig.trailing('FB', 'long', None, has_position=False, pending=['4100000002'])     # 待撤的旧止损单
        rig.trailing('FC', 'long', '4100000003', pending=['4100000003'])           # 同一个单号既是当前的又在待撤里
        rig.sim.algo['4100000002'] = algo_entry('FBUSDT', trigger='90')
        rig.sim.algo['4100000009'] = algo_entry('FDUSDT', side='BUY', position_side='SHORT', trigger='120', qty='2')
        rig.sim.open_orders = [
            normal_order(8001, 'FEUSDT'),
            normal_order(8002, 'FAUSDT', 'MARKET', CID_PREFIXES[0] + 'buy_LONG_1700000000000'),     # 引擎在途单
            normal_order(8003, 'FAUSDT', 'LIMIT', CID_PREFIXES[0] + 'buy_LONG_1700000000001')]      # 同前缀的限价单
        cls.positions = [('FD', 'short', 2.0, 110.0)]

    @classmethod
    def tearDownClass(cls):
        cls.rig.close()

    def kinds(self):
        doc = self.rig.state_json('exchange_orders')
        return doc, sorted((i['kind'], i['symbol'], i['id']) for i in doc['foreign'])

    def test_01_unverified_round(self):
        rig = self.rig
        mark = rig.mark()
        rig.reconcile(positions=self.positions)
        events = [(e['reason'], e['symbol'], e['detail']) for e in rig.events(mark)]
        self.assertEqual(events, [
            ('foreign_order', 'FD/USDT', 'kind=algo id=4100000009 client_id=- side=BUY position_side=SHORT '
                                         'type=STOP_MARKET reduce_only=false close_position=false qty=2 trigger=120 '
                                         'notional_est=220 mapping=unverified'),
            ('foreign_order', 'FE/USDT', 'kind=normal id=8001 client_id=manual-8001 side=BUY position_side=LONG '
                                         'type=LIMIT reduce_only=false close_position=false qty=1 trigger=- '
                                         'notional_est=-'),
            ('foreign_order', 'FA/USDT', 'kind=normal id=8003 client_id=%sbuy_LONG_1700000000001 side=BUY '
                                         'position_side=LONG type=LIMIT reduce_only=false close_position=false qty=1 '
                                         'trigger=- notional_est=-' % CID_PREFIXES[0]),
            ('stale_stop_pending', 'FB/USDT', 'side=long id=4100000002 trigger=90')])
        doc, kinds = self.kinds()
        self.assertEqual(kinds, [('algo', 'FD/USDT', '4100000009'), ('normal', 'FA/USDT', '8003'),
                                 ('normal', 'FE/USDT', '8001')])
        self.assertEqual((doc['mapping'], doc['read_ok'], doc['algo_count'], doc['open_count']), ('unverified', True, 2, 3))
        self.assertEqual([(i['symbol'], i['id'], i['client_id']) for i in doc['inflight']],
                         [('FA/USDT', '8002', CID_PREFIXES[0] + 'buy_LONG_1700000000000')])
        self.assertEqual([(i['symbol'], i['side'], i['id']) for i in doc['stale_stops']], [('FB/USDT', 'long', '4100000002')])
        # 真实模式：普通挂单进暂停表；条件单在对应关系核实之前不进
        self.assertEqual({s: e['items'][0]['ref_ids'] for s, e in rig.holds.all().items()},
                         {'FA/USDT': ['8003'], 'FE/USDT': ['8001']})

    def test_02_next_round_repeats_nothing(self):
        rig = self.rig
        rig.clock.advance(60_000)
        mark = rig.mark()
        rig.reconcile(positions=self.positions)
        self.assertEqual(rig.events(mark), [])

    def test_03_verification_round_rewrites_the_old_foreign_algo_and_holds_it(self):
        rig = self.rig
        rig.clock.advance(60_000)
        rig.sim.algo['4100000003'] = algo_entry('FCUSDT')                           # 引擎的另一张止损单出现：完成核实
        mark = rig.mark()
        rig.reconcile(positions=self.positions)
        self.assertEqual(rig.state_json('algo_id_verified')['id'], '4100000003')
        events = [(e['reason'], e['symbol'], e['detail']) for e in rig.events(mark)]
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0][:2], ('foreign_order', 'FD/USDT'))
        self.assertTrue(events[0][2].startswith('kind=algo id=4100000009 '))
        self.assertNotIn('mapping=unverified', events[0][2])
        self.assertEqual(rig.holds.get('FD/USDT')['items'][0]['ref_ids'], ['4100000009'])
        doc, kinds = self.kinds()
        self.assertEqual(doc['mapping'], 'verified')
        self.assertNotIn('4100000003', [k[2] for k in kinds])                       # 当前的止损单（也在待撤里）不算外来
        self.assertEqual([i['id'] for i in doc['stale_stops']], ['4100000002'])     # 不进 stale_stops
        mark = rig.mark()
        rig.reconcile(positions=self.positions)
        self.assertEqual(rig.events(mark), [])

    def test_04_only_the_algo_read_fails_carry_over_without_events_or_reset(self):
        """v1.2 D-S-14：只有条件单读失败的一轮，上一轮的外来条件单与 stale_stops 照旧留着；下一轮读成功时不重复写事件，
        暂停表项的 clean_cycles 不归 0（失败的那一轮不计数，也不 put）。"""
        rig = self.rig
        rig.clock.advance(60_000)
        rig.sim.algo['4100000009']['status'] = 'CANCELED'                           # FD 的外来条件单没了
        rig.reconcile(positions=self.positions)
        self.assertEqual(rig.holds.get('FD/USDT')['items'][0]['clean_cycles'], 1)
        rig.sim.algo['4100000010'] = algo_entry('FEUSDT', trigger='70')             # 新的外来条件单（读失败那一轮看不到）
        rig.clock.advance(60_000)
        rig.sim.inject_http('/fapi/v1/openAlgoOrders', status=503, times=1)
        mark = rig.mark()
        rig.reconcile(positions=self.positions)
        doc, kinds = self.kinds()
        self.assertEqual(rig.events(mark), [])
        self.assertEqual((doc['read_ok'], doc['algo_count']), (False, None))
        self.assertEqual([i['id'] for i in doc['stale_stops']], ['4100000002'])     # 沿用上一轮
        self.assertEqual(kinds, [('normal', 'FA/USDT', '8003'), ('normal', 'FE/USDT', '8001')])
        self.assertEqual(rig.holds.get('FD/USDT')['items'][0]['clean_cycles'], 1)   # 不变
        rig.clock.advance(60_000)
        mark = rig.mark()
        rig.reconcile(positions=self.positions)
        events = rig.events(mark)
        self.assertEqual([(e['reason'], e['symbol']) for e in events],
                         [('foreign_order', 'FE/USDT'), ('open_hold_cleared', 'FD/USDT')])
        self.assertIsNone(rig.holds.get('FD/USDT'))
        self.assertEqual(events[1]['detail'], 'reason=foreign_order by=auto:orders_gone after_cycles=2 operator=-')

    def test_05_started_verified_with_an_unverified_previous_list(self):
        clean_state('live', 't29_restart')
        rig = UnitRig('t29_restart', ('FD',))
        try:
            rig.sim.algo['4100000009'] = algo_entry('FDUSDT', side='BUY', position_side='SHORT')
            rig.ledger.set_state('algo_id_verified', {'ms': 1, 'symbol': 'FX/USDT', 'id': '1'})
            rig.ledger.set_state('exchange_orders', {
                'checked_ms': 1, 'ok_ms': 1, 'read_ok': True, 'algo_count': 1, 'open_count': 0, 'mapping': 'unverified',
                'foreign': [{'symbol': 'FD/USDT', 'kind': 'algo', 'id': '4100000009', 'since_ms': 5}],
                'inflight': [], 'stale_stops': []})
            guard = rig.new_guard()
            mark = rig.mark()
            rig.reconcile(guard=guard)
            events = rig.events(mark)
            self.assertEqual([(e['reason'], e['symbol']) for e in events], [('foreign_order', 'FD/USDT')])
            self.assertNotIn('mapping=unverified', events[0]['detail'])
            self.assertEqual(sorted(rig.holds.all()), ['FD/USDT'])
            self.assertEqual(rig.state_json('exchange_orders')['foreign'][0]['since_ms'], 5)    # since_ms 沿用
        finally:
            rig.close()

    def test_06_dry_records_events_but_never_holds(self):
        clean_state('dry', 't29_dry')
        rig = UnitRig('t29_dry', ('FD', 'FE'), mode='dry')
        try:
            orders = {'algo': [sim_multi.MultiSim._algo_row('4100000009', algo_entry('FDUSDT'))],
                      'normal': [normal_order(8001, 'FEUSDT')], 'read_ms': rig.clock(), 'errors': []}
            mark = rig.mark()
            rig.reconcile(orders=orders, config=None)
            self.assertEqual(sorted((e['reason'], e['symbol']) for e in rig.events(mark)),
                             [('foreign_order', 'FD/USDT'), ('foreign_order', 'FE/USDT')])
            self.assertEqual(rig.holds.all(), {})
        finally:
            rig.close()

    def test_07_r10_numeric_algo_ids_live_stop_is_not_foreign(self):
        """R-10 ③：数字 algoId 的引擎止损单仍对上引擎记录的单号，不当外来单。"""
        clean_state('live', 't29_numeric')
        rig = UnitRig('t29_numeric', ('FA', 'FD'), sim=GSim(('FA', 'FD'), numeric_algo=True))
        try:
            rig.trailing('FA', 'long', '4100000001')
            rig.sim.algo['4100000001'] = algo_entry('FAUSDT')
            rig.sim.algo['4100000009'] = algo_entry('FDUSDT')
            mark = rig.mark()
            rig.reconcile(positions=[('FA', 'long', 0.5)])
            self.assertEqual([(i['kind'], i['id']) for i in rig.state_json('exchange_orders')['foreign']],
                             [('algo', '4100000009')])
            self.assertEqual([(e['reason'], e['symbol']) for e in rig.events(mark)], [('foreign_order', 'FD/USDT')])
            self.assertEqual(rig.state_json('stop_missing'), [])
        finally:
            rig.close()

    def test_08_cid_prefixes_are_built_from_the_strategy_ids(self):
        self.assertEqual(CID_PREFIXES, ('DMR12_SHORT_', 'DMR6_LONG_'))
        self.assertIn(short_cfg.STRATEGY_ID_SHORT + '_', CID_PREFIXES)

    def test_09_fix1_e2c2_started_verified_unverified_previous_first_algo_read_fails(self):
        """修复第 1 轮 E2-C-2 / E2-S-2 B（v1.2 D-S-1）：启动时已核实、上一份 exchange_orders 是未核实时算的；第 1 轮
        openAlgoOrders 回 503 —— 外来条件单原样沿用、不写事件、不进表（文档的 mapping 照 §2.2 写本轮的 verified）；
        第 2 轮读成功 → 重写一条不带 mapping=unverified 的 foreign_order 并进暂停表；第 3 轮不重复。"""
        clean_state('live', 't29_restart_fail')
        rig = UnitRig('t29_restart_fail', ('FD',))
        try:
            rig.sim.algo['4100000009'] = algo_entry('FDUSDT', side='BUY', position_side='SHORT')
            rig.ledger.set_state('algo_id_verified', {'ms': 1, 'symbol': 'FX/USDT', 'id': '1'})
            rig.ledger.set_state('exchange_orders', {
                'checked_ms': 1, 'ok_ms': 1, 'read_ok': True, 'algo_count': 1, 'open_count': 0, 'mapping': 'unverified',
                'foreign': [{'symbol': 'FD/USDT', 'kind': 'algo', 'id': '4100000009', 'since_ms': 5}],
                'inflight': [], 'stale_stops': []})
            guard = rig.new_guard()
            rig.sim.inject_http('/fapi/v1/openAlgoOrders', status=503, times=1)
            mark = rig.mark()
            rig.reconcile(guard=guard)
            self.assertEqual(rig.events(mark), [])
            doc = rig.state_json('exchange_orders')
            self.assertEqual((doc['read_ok'], doc['mapping']), (False, 'verified'))
            self.assertEqual([(i['kind'], i['id'], i['since_ms']) for i in doc['foreign']], [('algo', '4100000009', 5)])
            self.assertEqual(rig.holds.all(), {})
            rig.clock.advance(60_000)
            mark = rig.mark()
            rig.reconcile(guard=guard)
            events = rig.events(mark)
            self.assertEqual([(e['reason'], e['symbol']) for e in events], [('foreign_order', 'FD/USDT')])
            self.assertTrue(events[0]['detail'].startswith('kind=algo id=4100000009 '))
            self.assertNotIn('mapping=unverified', events[0]['detail'])
            self.assertEqual(rig.holds.get('FD/USDT')['items'][0]['ref_ids'], ['4100000009'])
            self.assertEqual(rig.state_json('exchange_orders')['foreign'][0]['since_ms'], 5)    # since_ms 沿用
            rig.clock.advance(60_000)
            mark = rig.mark()
            rig.reconcile(guard=guard)
            self.assertEqual(rig.events(mark), [])
        finally:
            rig.close()

    def test_10_fix1_e2s2b_in_process_step4_error_then_algo_read_fails(self):
        """修复第 1 轮 E2-S-2 B 的进程内情形：核实那一轮第 4 步出错（被兜住），下一轮条件单读失败（沿用上一轮），
        再下一轮读成功 → 核实前就挂着的外来条件单仍按已核实规则重写一条不带后缀的事件并进表。"""
        clean_state('live', 't29_step4_error')
        rig = UnitRig('t29_step4_error', ('FA', 'FD'))
        try:
            rig.trailing('FA', 'long', '4100000001')                     # 引擎的止损单（交易所没有这笔仓：不算缺失）
            rig.sim.algo['4100000009'] = algo_entry('FDUSDT', side='BUY', position_side='SHORT')
            mark = rig.mark()
            rig.reconcile()                                               # 第 1 轮：未核实，外来条件单只记事件
            self.assertEqual([(e['reason'], e['symbol']) for e in rig.events(mark)], [('foreign_order', 'FD/USDT')])
            self.assertIn('mapping=unverified', rig.events(mark)[0]['detail'])
            rig.sim.algo['4100000001'] = algo_entry('FAUSDT')             # 第 2 轮：完成核实，但第 4 步出错
            rig.clock.advance(60_000)
            mark = rig.mark()
            with mock.patch.object(rig.guard, '_foreign_item', side_effect=RuntimeError('boom')):
                rig.reconcile()
            self.assertEqual(rig.state_json('algo_id_verified')['id'], '4100000001')
            self.assertEqual(rig.events(mark), [])
            rig.clock.advance(60_000)                                     # 第 3 轮：条件单读失败，沿用上一轮
            rig.sim.inject_http('/fapi/v1/openAlgoOrders', status=503, times=1)
            mark = rig.mark()
            rig.reconcile()
            self.assertEqual(rig.events(mark), [])
            self.assertEqual(rig.state_json('exchange_orders')['mapping'], 'verified')
            self.assertEqual(rig.holds.all(), {})
            rig.clock.advance(60_000)                                     # 第 4 轮：读成功 → 按已核实规则重报
            mark = rig.mark()
            rig.reconcile()
            events = rig.events(mark)
            self.assertEqual([(e['reason'], e['symbol']) for e in events], [('foreign_order', 'FD/USDT')])
            self.assertNotIn('mapping=unverified', events[0]['detail'])
            self.assertEqual(rig.holds.get('FD/USDT')['items'][0]['ref_ids'], ['4100000009'])
            rig.clock.advance(60_000)
            mark = rig.mark()
            rig.reconcile()
            self.assertEqual(rig.events(mark), [])
        finally:
            rig.close()

    def test_11_fix2_e2s3_record_changed_to_closed_after_the_snapshot_is_not_foreign(self):
        """修复第 2 轮 E2-S-3（主控裁定 §10 R-17 ②）：对应关系已核实；挂单快照里还有 FA 的止损单，快照之后、核对之前
        指令线程把 FA 平掉（止损记录改成平仓后的样子：has_position 假、止损单号为空，修改时刻晚于快照）→ 这张单本轮
        不判外来：不写 foreign_order、不进暂停表、exchange_orders.foreign 为空；下一轮单子已撤，照样什么都不写。"""
        clean_state('live', 't29_race_close')
        rig = UnitRig('t29_race_close', ('FA', 'FB'))
        try:
            rig.trailing('FA', 'long', '4100000001')
            rig.sim.algo['4100000001'] = algo_entry('FAUSDT')
            mark = rig.mark()
            rig.reconcile(positions=[('FA', 'long', 0.5)])                       # 第 1 轮：完成核实，一切正常
            self.assertEqual(rig.state_json('algo_id_verified')['id'], '4100000001')
            self.assertEqual(rig.events(mark), [])
            rig.clock.advance(60_000)
            orders = rig.guard.read_exchange_orders(rig.client)                  # 第 2 轮的挂单快照：止损单还在
            self.assertEqual([str(r['algoId']) for r in orders['algo']], ['4100000001'])
            rig.clock.advance(500)                                               # 快照之后 0.5 秒：指令线程平掉 FA
            rig.sim.algo['4100000001']['status'] = 'CANCELED'
            rig.trailing('FA', 'long', None, has_position=False, age_ms=0)
            mark = rig.mark()
            rig.reconcile(positions=[], orders=orders)
            self.assertEqual(rig.events(mark), [])
            doc = rig.state_json('exchange_orders')
            self.assertEqual((doc['read_ok'], doc['algo_count'], doc['mapping'], doc['foreign'], doc['stale_stops']),
                             (True, 1, 'verified', [], []))
            self.assertEqual(rig.holds.all(), {})
            self.assertEqual(rig.state_json('stop_missing'), [])
            rig.clock.advance(60_000)                                            # 第 3 轮：记录不再变动，单子已撤
            mark = rig.mark()
            rig.reconcile(positions=[])
            self.assertEqual((rig.events(mark), rig.holds.all(), rig.state_json('exchange_orders')['foreign']),
                             ([], {}, []))
        finally:
            rig.close()

    def test_12_fix2_e2s3_corrupt_record_carries_the_reported_item_and_keeps_the_count(self):
        """修复第 2 轮 E2-S-3（§10 R-17 ②）：FA 的止损记录损坏（读不出来）时，FA 自己的止损单 4100000001 不判外来（上一轮
        没有 → 不记）；上一轮已报过、已进暂停表的外来条件单 4100000077 原样沿用（since_ms 不变、不写事件、不 put）；
        第 7 步对 FA 的 foreign_order 项计数不变（4100000077 撤掉了也不加）。记录恢复后照常：不误报，从这一轮开始计数。
        修复第 3 轮（§10 R-19 ①）：连续第 2 轮仍读不出来时不再因此算不可信，所以第 3 轮改为「仍损坏，且快照前 0.5 秒
        刚被改写过」——按修改时刻判的不可信不变（读不出来的记录同样看修改时刻），这一轮的断言一条不动；原来「仍损坏、
        修改时刻在窗口外」的第 3 轮按 R-19 ① 照原规则判，见 test_15。"""
        clean_state('live', 't29_race_corrupt')
        rig = UnitRig('t29_race_corrupt', ('FA',))
        try:
            path = rig.trailing('FA', 'long', '4100000001')
            rig.sim.algo['4100000001'] = algo_entry('FAUSDT')
            rig.sim.algo['4100000077'] = algo_entry('FAUSDT', side='BUY', position_side='SHORT', trigger='120')
            positions = [('FA', 'long', 0.5)]
            mark = rig.mark()
            rig.reconcile(positions=positions)                                   # 第 1 轮：核实；外来条件单报出并进表
            events = rig.events(mark)
            self.assertEqual([(e['reason'], e['symbol']) for e in events], [('foreign_order', 'FA/USDT')])
            self.assertTrue(events[0]['detail'].startswith('kind=algo id=4100000077 '), events)
            self.assertNotIn('mapping=unverified', events[0]['detail'])
            since = rig.state_json('exchange_orders')['foreign'][0]['since_ms']
            self.assertEqual(rig.holds.get('FA/USDT')['items'][0]['ref_ids'], ['4100000077'])
            rig.clock.advance(60_000)                                            # 第 2 轮：记录损坏（修改时刻在窗口之外）
            with open(path, 'w', encoding='utf-8') as f:
                f.write('{"has_position": true, "side": "lo')
            stamp(path, rig.clock() - 60_000)
            mark = rig.mark()
            rig.reconcile(positions=positions)
            self.assertEqual(rig.events(mark), [])
            doc = rig.state_json('exchange_orders')
            self.assertEqual([(i['kind'], i['id'], i['since_ms']) for i in doc['foreign']],
                             [('algo', '4100000077', since)])
            self.assertEqual([(i['reason'], i['ref_ids'], i['clean_cycles']) for i in rig.holds.get('FA/USDT')['items']],
                             [('foreign_order', ['4100000077'], 0)])
            rig.clock.advance(60_000)                                            # 第 3 轮：仍损坏；外来条件单撤了
            rig.sim.algo['4100000077']['status'] = 'CANCELED'
            with open(path, 'w', encoding='utf-8') as f:                         # 修复第 3 轮：快照前 0.5 秒又被改写，
                f.write('{"has_position": true, "side": "lo')                    # 仍读不出来（按修改时刻不可信，R-19 ①
            stamp(path, rig.clock() - 500)                                       # 不变的那一半）
            mark = rig.mark()
            rig.reconcile(positions=positions)
            self.assertEqual(rig.events(mark), [])
            self.assertEqual(rig.state_json('exchange_orders')['foreign'], [])
            self.assertEqual(rig.holds.get('FA/USDT')['items'][0]['clean_cycles'], 0)       # 不可信的币：计数不变
            rig.clock.advance(60_000)                                            # 第 4 轮：记录恢复（修改时刻在窗口之外）
            rig.trailing('FA', 'long', '4100000001')
            mark = rig.mark()
            rig.reconcile(positions=positions)
            self.assertEqual(rig.events(mark), [])
            self.assertEqual(rig.state_json('exchange_orders')['foreign'], [])
            self.assertEqual(rig.holds.get('FA/USDT')['items'][0]['clean_cycles'], 1)
            self.assertEqual(rig.state_json('stop_missing'), [])
        finally:
            rig.close()

    def test_13_fix2_e2s3_real_foreign_algo_is_judged_in_the_next_round(self):
        """修复第 2 轮 E2-S-3（§10 R-17 ②）：真正的外来条件单出现的那一轮，FA 的止损记录刚好在快照前 0.5 秒被改过（移动
        止损，单号不变）→ 本轮不记、不写事件、不进表；下一轮记录不再变动 → 照常判出：写一条（已核实、不带后缀的）
        foreign_order 并进暂停表；再下一轮不重复。"""
        clean_state('live', 't29_race_late')
        rig = UnitRig('t29_race_late', ('FA',))
        try:
            rig.trailing('FA', 'long', '4100000001')
            rig.sim.algo['4100000001'] = algo_entry('FAUSDT')
            positions = [('FA', 'long', 0.5)]
            rig.reconcile(positions=positions)                                   # 第 1 轮：核实
            self.assertEqual(rig.state_json('algo_id_verified')['id'], '4100000001')
            rig.clock.advance(60_000)                                            # 第 2 轮：外来条件单出现，记录刚改过
            rig.sim.algo['4100000088'] = algo_entry('FAUSDT', side='BUY', position_side='SHORT', trigger='130')
            rig.trailing('FA', 'long', '4100000001', stop_price=96.0, age_ms=500)
            mark = rig.mark()
            rig.reconcile(positions=positions)
            self.assertEqual(rig.events(mark), [])
            self.assertEqual(rig.state_json('exchange_orders')['foreign'], [])
            self.assertEqual(rig.holds.all(), {})
            rig.clock.advance(60_000)                                            # 第 3 轮：记录不再变动 → 照常判出
            mark = rig.mark()
            rig.reconcile(positions=positions)
            events = rig.events(mark)
            self.assertEqual([(e['reason'], e['symbol']) for e in events], [('foreign_order', 'FA/USDT')])
            self.assertTrue(events[0]['detail'].startswith('kind=algo id=4100000088 '), events)
            self.assertNotIn('mapping=unverified', events[0]['detail'])
            self.assertEqual([(i['kind'], i['id']) for i in rig.state_json('exchange_orders')['foreign']],
                             [('algo', '4100000088')])
            self.assertEqual(rig.holds.get('FA/USDT')['items'][0]['ref_ids'], ['4100000088'])
            rig.clock.advance(60_000)
            mark = rig.mark()
            rig.reconcile(positions=positions)
            self.assertEqual(rig.events(mark), [])
        finally:
            rig.close()

    def test_14_fix2_e2s3_deferred_in_the_verification_round_is_rewritten_next_round(self):
        """修复第 2 轮 E2-S-3 与 v1.2 D-S-1 叠加：核实那一轮 FD 的止损记录刚改过 → FD 上核实前就挂着的外来条件单本轮原样
        沿用（since_ms 不变、不写事件、不进表）；下一轮记录不再变动 → 仍按「核实后还没报过」处理：重写一条不带
        mapping=unverified 的 foreign_order 并进暂停表；再下一轮不重复。"""
        clean_state('live', 't29_race_verify')
        rig = UnitRig('t29_race_verify', ('FA', 'FD'))
        try:
            rig.trailing('FA', 'long', '4100000001')                     # 引擎的止损单（交易所没有这笔仓：不算缺失）
            rig.trailing('FD', 'short', None, has_position=False)        # FD 以前做过，现在没仓
            rig.sim.algo['4100000009'] = algo_entry('FDUSDT', side='BUY', position_side='SHORT')
            mark = rig.mark()
            rig.reconcile()                                               # 第 1 轮：未核实，外来条件单只记事件
            events = rig.events(mark)
            self.assertEqual([(e['reason'], e['symbol']) for e in events], [('foreign_order', 'FD/USDT')])
            self.assertIn('mapping=unverified', events[0]['detail'])
            since = rig.state_json('exchange_orders')['foreign'][0]['since_ms']
            rig.clock.advance(60_000)                                     # 第 2 轮：完成核实；FD 的记录刚改过
            rig.sim.algo['4100000001'] = algo_entry('FAUSDT')
            rig.trailing('FD', 'short', None, has_position=False, age_ms=0)
            mark = rig.mark()
            rig.reconcile()
            self.assertEqual(rig.state_json('algo_id_verified')['id'], '4100000001')
            self.assertEqual(rig.events(mark), [])
            doc = rig.state_json('exchange_orders')
            self.assertEqual(doc['mapping'], 'verified')
            self.assertEqual([(i['kind'], i['id'], i['since_ms']) for i in doc['foreign']],
                             [('algo', '4100000009', since)])
            self.assertEqual(rig.holds.all(), {})
            rig.clock.advance(60_000)                                     # 第 3 轮：记录不再变动 → 按已核实规则重写
            mark = rig.mark()
            rig.reconcile()
            events = rig.events(mark)
            self.assertEqual([(e['reason'], e['symbol']) for e in events], [('foreign_order', 'FD/USDT')])
            self.assertNotIn('mapping=unverified', events[0]['detail'])
            self.assertEqual(rig.holds.get('FD/USDT')['items'][0]['ref_ids'], ['4100000009'])
            self.assertEqual(rig.state_json('exchange_orders')['foreign'][0]['since_ms'], since)
            rig.clock.advance(60_000)
            mark = rig.mark()
            rig.reconcile()
            self.assertEqual(rig.events(mark), [])
        finally:
            rig.close()

    @staticmethod
    def corrupt(rig, path, age_ms=60_000):
        """把止损记录写成截断的 JSON（读不出来），修改时刻按注入时钟设（缺省在竞态窗口之外）。"""
        with open(path, 'w', encoding='utf-8') as f:
            f.write('{"has_position": true, "side": "lo')
        stamp(path, rig.clock() - age_ms)

    def test_15_fix3_e2r21_corrupt_two_rounds_in_a_row_is_judged_by_the_original_rule(self):
        """修复第 3 轮 E2-R2-1（主控裁定 §10 R-19 ①）：真实模式、对应关系已核实；FA 的止损记录损坏（修改时刻在窗口之外）。
        连续第 1 轮读不出来 → 按 R-17 ② 不可信：FA 自己的止损单 4100000001 不判、不写事件、不进表；
        连续第 2 轮仍读不出来 → 照 E2-4 第 4 步原规则判：4100000001 不在 live_ids 里，判成外来条件单，写一条（已核实、
        不带 mapping=unverified 的）foreign_order 并进暂停表；连续第 3 轮不重复写事件，暂停表项留着（单子还在，计数为 0）。"""
        clean_state('live', 't29_corrupt_twice')
        rig = UnitRig('t29_corrupt_twice', ('FA',))
        try:
            path = rig.trailing('FA', 'long', '4100000001')
            rig.sim.algo['4100000001'] = algo_entry('FAUSDT')
            positions = [('FA', 'long', 0.5)]
            mark = rig.mark()
            rig.reconcile(positions=positions)                                   # 第 1 轮：核实，一切正常
            self.assertEqual(rig.state_json('algo_id_verified')['id'], '4100000001')
            self.assertEqual(rig.events(mark), [])
            rig.clock.advance(60_000)                                            # 第 2 轮：记录损坏（连续第 1 轮）
            self.corrupt(rig, path)
            mark = rig.mark()
            rig.reconcile(positions=positions)
            self.assertEqual(rig.events(mark), [])
            self.assertEqual(rig.state_json('exchange_orders')['foreign'], [])
            self.assertEqual(rig.holds.all(), {})
            rig.clock.advance(60_000)                                            # 第 3 轮：仍损坏（连续第 2 轮，文件没动）
            mark = rig.mark()
            rig.reconcile(positions=positions)
            events = rig.events(mark)
            self.assertEqual([(e['reason'], e['symbol']) for e in events], [('foreign_order', 'FA/USDT')])
            self.assertTrue(events[0]['detail'].startswith('kind=algo id=4100000001 '), events)
            self.assertNotIn('mapping=unverified', events[0]['detail'])
            doc = rig.state_json('exchange_orders')
            self.assertEqual((doc['read_ok'], doc['mapping']), (True, 'verified'))
            self.assertEqual([(i['kind'], i['symbol'], i['id']) for i in doc['foreign']],
                             [('algo', 'FA/USDT', '4100000001')])
            self.assertEqual([(i['reason'], i['ref_ids']) for i in rig.holds.get('FA/USDT')['items']],
                             [('foreign_order', ['4100000001'])])
            self.assertEqual(rig.state_json('stop_missing'), [])                # 读不出来的记录不进止损缺失核对
            rig.clock.advance(60_000)                                            # 第 4 轮：仍损坏（连续第 3 轮）
            mark = rig.mark()
            rig.reconcile(positions=positions)
            self.assertEqual(rig.events(mark), [])
            self.assertEqual([(i['reason'], i['ref_ids'], i['clean_cycles']) for i in rig.holds.get('FA/USDT')['items']],
                             [('foreign_order', ['4100000001'], 0)])
        finally:
            rig.close()

    def test_16_fix3_e2r21_one_corrupt_round_then_recovered_resets_the_count(self):
        """修复第 3 轮 E2-R2-1（§10 R-19 ①）：FA 的止损记录损坏一轮后恢复 → 计数清零、不误报。之后再损坏，又从连续第 1 轮
        算起（不可信、不判）；只有再连续第 2 轮仍读不出来才照原规则判出并进表（真实模式）。"""
        clean_state('live', 't29_corrupt_once')
        rig = UnitRig('t29_corrupt_once', ('FA',))
        try:
            path = rig.trailing('FA', 'long', '4100000001')
            rig.sim.algo['4100000001'] = algo_entry('FAUSDT')
            positions = [('FA', 'long', 0.5)]
            rig.reconcile(positions=positions)                                   # 第 1 轮：核实
            self.assertEqual(rig.state_json('algo_id_verified')['id'], '4100000001')
            quiet = []
            for label, prepare in (('第 2 轮：损坏（连续第 1 轮）', lambda: self.corrupt(rig, path)),
                                   ('第 3 轮：恢复（计数清零）', lambda: rig.trailing('FA', 'long', '4100000001')),
                                   ('第 4 轮：又损坏（重新从连续第 1 轮算）', lambda: self.corrupt(rig, path))):
                rig.clock.advance(60_000)
                prepare()
                mark = rig.mark()
                rig.reconcile(positions=positions)
                quiet.append((label, rig.events(mark), rig.state_json('exchange_orders')['foreign'], rig.holds.all()))
            self.assertEqual(quiet, [(label, [], [], {}) for label, _e, _f, _h in quiet])
            rig.clock.advance(60_000)                                            # 第 5 轮：仍损坏（连续第 2 轮）→ 照原规则判
            mark = rig.mark()
            rig.reconcile(positions=positions)
            events = rig.events(mark)
            self.assertEqual([(e['reason'], e['symbol']) for e in events], [('foreign_order', 'FA/USDT')])
            self.assertTrue(events[0]['detail'].startswith('kind=algo id=4100000001 '), events)
            self.assertNotIn('mapping=unverified', events[0]['detail'])
            self.assertEqual(rig.holds.get('FA/USDT')['items'][0]['ref_ids'], ['4100000001'])
        finally:
            rig.close()


# ====================================================================================================== S2-T-30
class S2G30Quantity(unittest.TestCase):
    maxDiff = None

    def test_01_quantity_check_release_and_step_change(self):
        clean_state('live', 't30')
        rig = UnitRig('t30', ('QA',), sim=GSim(('QA',), specs={'QA': {'step': 1, 'amount_min': 1}}))
        key = ('QA/USDT', 'long')
        try:
            rig.record('QA', 'long', 50.932)
            ctx, _ = rig.reconcile(positions=[('QA', 'long', 50)])
            self.assertIs(ctx.qty_check[key], True)
            mark = rig.mark()
            ctx, _ = rig.reconcile(positions=[('QA', 'long', 49)])
            self.assertIs(ctx.qty_check[key], False)
            self.assertEqual([(e['reason'], e['symbol'], e['detail']) for e in rig.events(mark)],
                             [('qty_mismatch', 'QA/USDT', 'side=long engine=50.932 engine_trunc=50 exchange=49 step=1 '
                                                          'step_prev=1')])
            self.assertEqual([i['reason'] for i in rig.holds.get('QA/USDT')['items']], ['qty_mismatch'])
            mark = rig.mark()
            rig.reconcile(positions=[('QA', 'long', 49)])
            self.assertEqual(rig.events(mark), [])                                  # 只在新出现时写
            rig.reconcile(positions=[('QA', 'long', 50)])
            self.assertEqual(rig.holds.get('QA/USDT')['items'][0]['clean_cycles'], 1)
            mark = rig.mark()
            rig.reconcile(positions=[('QA', 'long', 50)])                           # 连续 2 轮一致：自动解除
            self.assertIsNone(rig.holds.get('QA/USDT'))
            self.assertEqual([(e['reason'], e['detail']) for e in rig.events(mark)],
                             [('open_hold_cleared', 'reason=qty_mismatch by=auto:qty_consistent after_cycles=2 '
                                                    'operator=-')])
            # 刷新后步长 1 → 0.1：按新步长 50.9 ≠ 50，按上一次的步长截断 50 = 50 → 仍判一致、不写事件
            for client in rig.pool._clients:
                client.raw.markets['QA/USDT:USDT']['precision']['amount'] = 0.1
            mark = rig.mark()
            ctx, _ = rig.reconcile(positions=[('QA', 'long', 50)])
            self.assertIs(ctx.qty_check[key], True)
            self.assertEqual(rig.events(mark), [])
            # 不判的情形：交易所这一方向没有仓；读持仓之后记录刚改过
            ctx, _ = rig.reconcile(positions=[])
            self.assertIsNone(ctx.qty_check[key])
            rig.record('QA', 'long', 50.932, age_ms=500)
            ctx, _ = rig.reconcile(positions=[('QA', 'long', 49)])
            self.assertIsNone(ctx.qty_check[key])
        finally:
            rig.close()

    def test_02_dry_records_the_event_but_never_holds(self):
        clean_state('dry', 't30_dry')
        rig = UnitRig('t30_dry', ('QA',), mode='dry')
        try:
            rig.record('QA', 'long', 0.5)
            mark = rig.mark()
            rig.reconcile(positions=[('QA', 'long', 0.4)], orders=None, config=None)
            self.assertEqual([e['reason'] for e in rig.events(mark)], ['qty_mismatch'])
            self.assertEqual(rig.holds.all(), {})
        finally:
            rig.close()


# ====================================================================================================== S2-T-31
class S2G31RequestOrder(unittest.TestCase):
    """真实模式的引擎对象（假交易所、假密钥）跑真实的轮次。"""
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        bases = ('RA', 'RB')
        cls.eng = GEngine('s2t31', bases, mode='live', sim=GSim(bases))
        cls.eng.start()

    @classmethod
    def tearDownClass(cls):
        cls.eng.close()

    def cycle_paths(self, gate='stopped'):
        eng = self.eng
        before = len(eng.sim.requests)
        summary = eng.cycle(gate)
        return summary, [(r['method'], r['path']) for r in eng.sim.requests[before:]]

    def test_01_open_orders_are_read_before_the_positions(self):
        summary, paths = self.cycle_paths()
        self.assertEqual((summary['note'], summary['errors']), (None, 0), summary)
        only = [p for _m, p in paths]
        algo = only.index('/fapi/v1/openAlgoOrders')
        normal = only.index('/fapi/v1/openOrders')
        positions = only.index('/fapi/v3/positionRisk')
        self.assertLess(algo, normal)
        self.assertLess(normal, positions)
        self.assertLess(only.index('/fapi/v1/positionSide/dual'), algo)          # 每轮复查持仓模式（自检）在轮前检查之前
        self.assertIn('/fapi/v2/positionRisk', only[positions:])                  # 账户设置在读余额之后
        self.assertIn('/fapi/v1/multiAssetsMargin', only[positions:])
        self.assertEqual({m for m, _p in paths}, {'GET'})
        self.assertEqual(self.eng.sim.writes, [])
        doc = json.loads(self.eng.state('exchange_orders'))
        self.assertEqual((doc['read_ok'], doc['algo_count'], doc['open_count']), (True, 0, 0))
        self.assertEqual(json.loads(self.eng.state('account_config'))['status'], 'ok')

    def test_02_rate_limited_algo_read_skips_the_normal_read_and_starts_the_cooldown(self):
        eng = self.eng
        eng.sim.inject_http('/fapi/v1/openAlgoOrders', status=429, times=1)
        try:
            summary, paths = self.cycle_paths()
            only = [p for _m, p in paths]
            self.assertIn('/fapi/v1/openAlgoOrders', only)
            self.assertNotIn('/fapi/v1/openOrders', only)
            self.assertTrue(eng.pool.rate.limited(B.now_ms()))
            # D20 现有口径：没有本轮快照时轮前读持仓照常发出（交易所这次没拒），本轮其余各币因限频跳过
            self.assertIn('/fapi/v3/positionRisk', only)
            self.assertEqual(summary['note'], None, summary)
            rows = eng.symbol_rows(summary['cycle_id'])
            self.assertEqual({s: (r['action'], r['error']) for s, r in rows.items()},
                             {'RA/USDT': ('skipped', 'rate_limited'), 'RB/USDT': ('skipped', 'rate_limited')})
            doc = json.loads(eng.state('exchange_orders'))
            self.assertEqual((doc['read_ok'], doc['algo_count'], doc['open_count']), (False, None, None))
            self.assertEqual(json.loads(eng.state('account_config'))['status'], 'read_failed')
        finally:
            eng.pool.rate.until_ms = 0
            eng.sim.clear_faults()

    def test_03_whole_cycle_skipped_when_the_position_read_is_rate_limited_too(self):
        """「整轮跳过」的条件：条件单读取遇到限频之后，紧接着的轮前读持仓也失败（交易所仍在限频），且没有本轮快照
        → account_unreachable（D20 / D6 现有口径）。"""
        eng = self.eng
        eng.sim.inject_http('/fapi/v1/openAlgoOrders', status=429, times=1)
        eng.sim.inject_http('/fapi/v3/positionRisk', status=429, times=None)
        try:
            summary, paths = self.cycle_paths()
        finally:
            eng.pool.rate.until_ms = 0
            eng.sim.clear_faults()
        self.assertEqual((summary['note'], summary['symbols']), ('account_unreachable', 0), summary)
        self.assertNotIn('/fapi/v1/openOrders', [p for _m, p in paths])

    def test_04_normal_read_failing_alone_keeps_the_algo_check(self):
        eng = self.eng
        clean, _paths = self.cycle_paths()                                       # 先跑一轮干净的，读失败计数归 0
        self.assertEqual(clean['note'], None, clean)
        mark = eng.count('gate_event')
        for _ in range(2):
            eng.sim.inject_http('/fapi/v1/openOrders', status=503, times=1)
            try:
                summary, _paths = self.cycle_paths()
            finally:
                eng.sim.clear_faults()
            self.assertEqual(summary['note'], None, summary)
            doc = json.loads(eng.state('exchange_orders'))
            self.assertEqual((doc['read_ok'], doc['algo_count'], doc['open_count']), (False, 0, None))
        events = eng.rows('SELECT reason, detail FROM gate_event ORDER BY id')[mark:]
        self.assertEqual([e for e in events if e['reason'] == 'open_orders_read_failed'],
                         [{'reason': 'open_orders_read_failed', 'detail': 'normal ExchangeNotAvailable'}])
        self.assertEqual(eng.sim.writes, [])


# ====================================================================================================== S2-T-32
class S2G32UnknownRelease(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        clean_state('live', 't32')
        cls.rig = UnitRig('t32', ('UA', 'UB', 'UC', 'UD'))

    @classmethod
    def tearDownClass(cls):
        cls.rig.close()

    def item(self, base):
        entry = self.rig.holds.get(base + '/USDT')
        return entry['items'][0] if entry else None

    def test_01_not_found_is_released_after_60_seconds(self):
        rig = self.rig
        rig.guard.hold_from_pool('UA/USDT', 'open_outcome_unknown', 'cid=c-ua verify=not_found', 'c-ua', rig.clock())
        rig.reconcile()
        self.assertEqual((self.item('UA')['checks'], self.item('UA')['filled']), (1, False))
        rig.clock.advance(30_000)
        rig.reconcile()
        self.assertEqual(self.item('UA')['checks'], 2)
        rig.clock.advance(31_000)
        mark = rig.mark()
        rig.reconcile()
        self.assertIsNone(self.item('UA'))
        self.assertEqual([(e['reason'], e['symbol'], e['detail']) for e in rig.events(mark)],
                         [('open_hold_cleared', 'UA/USDT',
                           'reason=open_outcome_unknown by=auto:not_filled after_cycles=2 operator=-')])

    def test_02_filled_then_two_clean_rounds_survives_a_restart(self):
        rig = self.rig
        rig.sim.orders['UBUSDT'] = [{'orderId': 7101, 'symbol': 'UBUSDT', 'clientOrderId': 'c-ub', 'status': 'FILLED',
                                     'executedQty': '0.1', 'origQty': '0.1', 'type': 'MARKET'}]
        rig.guard.hold_from_pool('UB/USDT', 'open_outcome_unknown', 'cid=c-ub verify=read_failed', 'c-ub', rig.clock())
        rig.reconcile()
        self.assertEqual((self.item('UB')['filled'], self.item('UB')['clean_cycles']), (True, 0))   # 不解除
        rig.reconcile(untracked=[('UB', 'long', 0.1)])
        self.assertEqual(self.item('UB')['clean_cycles'], 0)
        rig.reconcile()
        self.assertEqual(self.item('UB')['clean_cycles'], 1)
        guard = rig.new_guard()                                                      # 重启：暂停表从账本接上
        self.assertEqual((self.item('UB')['filled'], self.item('UB')['clean_cycles']), (True, 1))
        mark = rig.mark()
        rig.reconcile(guard=guard)
        self.assertIsNone(self.item('UB'))
        self.assertEqual([e['detail'] for e in rig.events(mark)],
                         ['reason=open_outcome_unknown by=auto:no_untracked after_cycles=2 operator=-'])

    def test_03_canceled_with_zero_fill_is_released_and_a_failed_query_is_not(self):
        rig = self.rig
        rig.sim.orders['UCUSDT'] = [{'orderId': 7102, 'symbol': 'UCUSDT', 'clientOrderId': 'c-uc', 'status': 'CANCELED',
                                     'executedQty': '0', 'origQty': '0.1', 'type': 'MARKET'}]
        rig.guard.hold_from_pool('UC/USDT', 'open_outcome_unknown', 'cid=c-uc', 'c-uc', rig.clock())
        rig.guard.hold_from_pool('UD/USDT', 'open_outcome_unknown', 'cid=c-ud', 'c-ud', rig.clock() - 120_000)
        rig.sim.inject_http('/fapi/v1/order', status=503, times=None, symbol='UDUSDT')
        try:
            mark = rig.mark()
            rig.reconcile()
        finally:
            rig.sim.clear_faults()
        self.assertIsNone(self.item('UC'))
        self.assertEqual([(e['reason'], e['symbol']) for e in rig.events(mark)], [('open_hold_cleared', 'UC/USDT')])
        self.assertEqual((self.item('UD')['checks'], self.item('UD')['filled']), (1, False))      # 查询出错：不解除
        self.assertEqual(rig.sim.writes, [])


# ====================================================================================================== S2-T-33
class S2G33ForeignRelease(unittest.TestCase):
    def test_01_gone_two_rounds_released_failed_round_not_counted(self):
        clean_state('live', 't33')
        rig = UnitRig('t33', ('GA',))
        try:
            rig.sim.open_orders = [normal_order(8101, 'GAUSDT')]
            rig.reconcile()
            self.assertEqual(rig.holds.get('GA/USDT')['items'][0]['ref_ids'], ['8101'])
            rig.sim.open_orders = []
            rig.reconcile()
            self.assertEqual(rig.holds.get('GA/USDT')['items'][0]['clean_cycles'], 1)
            rig.sim.inject_http('/fapi/v1/openOrders', status=503, times=1)
            mark = rig.mark()
            rig.reconcile()
            self.assertEqual(rig.holds.get('GA/USDT')['items'][0]['clean_cycles'], 1)    # 读取失败的轮不计数
            self.assertEqual(rig.events(mark), [])
            rig.reconcile()
            self.assertIsNone(rig.holds.get('GA/USDT'))
            self.assertEqual([e['detail'] for e in rig.events(mark)],
                             ['reason=foreign_order by=auto:orders_gone after_cycles=2 operator=-'])
        finally:
            rig.close()


# ====================================================================================================== S2-T-34
class S2G34Margin(unittest.TestCase):
    maxDiff = None
    BASES = ('MA', 'MB', 'MC', 'MD', 'ME', 'MF', 'MG')

    def test_01_available_5_leverage_10_notional_10(self):
        rig = UnitRig('t34', self.BASES)
        try:
            leverage = {b + '/USDT': 10 for b in self.BASES[:6]}
            rig.open_cycle(guard=False, available=5.0, leverage_of=leverage)
            results = [rig.ask(b, guard=False)[0] for b in self.BASES[:6]]
            self.assertEqual(results, [(True, '')] * 5 + [(False, 'margin_insufficient')])
            event = [e for e in rig.events() if e['reason'] == 'margin_insufficient'][-1]
            self.assertEqual((event['symbol'], event['detail']),
                             ('MF/USDT', 'need=1 available=5 approved_margin=5 leverage=10'))
            self.assertEqual(rig.ask('MG', guard=False)[0], (True, ''))            # 杠杆读不到：不预检
            # 本轮开始时本程序有持仓的币（反手）：可用余额不够也不预检
            rig.held = {'MA/USDT'}
            rig.open_cycle(guard=False, available=0.5, leverage_of=leverage)
            self.assertEqual(rig.ask('MA', guard=False)[0], (True, ''))
            self.assertEqual(rig.ask('MB', guard=False)[0], (False, 'margin_insufficient'))
            rig.held = set()
            # -2019 之后同轮其余拒、下一轮恢复
            rig.open_cycle(guard=False, available=100.0, leverage_of=leverage)
            rig.arbiter.note_insufficient_funds('MC/USDT:USDT', 'cid-mc')
            self.assertEqual(rig.ask('MD', guard=False)[0], (False, 'margin_insufficient'))
            self.assertEqual(rig.events()[-1]['detail'], 'after_margin_halt cid=cid-mc')
            rig.open_cycle(guard=False, available=100.0, leverage_of=leverage)
            self.assertEqual(rig.ask('MD', guard=False)[0], (True, ''))
            # 两轮之间（没有进行中的轮次）记下的保证金不足不留到下一轮
            rig.arbiter.end_cycle()
            rig.arbiter.note_insufficient_funds('MC/USDT', 'cid-late')
            rig.open_cycle(guard=False, available=100.0, leverage_of=leverage)
            self.assertEqual(rig.ask('ME', guard=False)[0], (True, ''))
        finally:
            rig.close()

    def test_02_dry_is_not_judged(self):
        rig = UnitRig('t34_dry', self.BASES, mode='dry')
        try:
            rig.open_cycle(guard=False, available=0.0, leverage_of={b + '/USDT': 10 for b in self.BASES})
            self.assertEqual([rig.ask(b, guard=False)[0] for b in self.BASES[:3]], [(True, '')] * 3)
        finally:
            rig.close()


# ====================================================================================================== S2-T-35
class S2G35AccountConfig(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        clean_state('live', 't35')
        bases = ('CA', 'CB', 'CC', 'CD', 'CE')
        cls.rig = UnitRig('t35', bases, listed=('CA', 'CB'))
        sim = cls.rig.sim
        sim.set_position('CAUSDT', 'LONG', 0.5, 100.0)
        sim.leverage['CAUSDT'], sim.margin_type['CAUSDT'], sim.liquidation['CAUSDT'] = '7', 'isolated', '80'
        sim.set_position('CCUSDT', 'SHORT', 0.3, 100.0)
        cls.rig.record('CA', 'long', 0.5)

    @classmethod
    def tearDownClass(cls):
        cls.rig.close()

    def test_01_live_account_config_symbols_and_position_extensions(self):
        rig = self.rig
        config = rig.guard.read_account_config(rig.client)
        self.assertEqual((config['status'], config['multi_assets']), ('ok', False))
        self.assertEqual(config['all']['CA/USDT'], {'leverage': 7, 'margin_mode': 'isolated'})
        self.assertEqual(config['all']['CB/USDT'], {'leverage': 20, 'margin_mode': 'cross'})
        self.assertEqual(config['positions'][('CA/USDT', 'long')], {'liquidation_price': 80.0, 'leverage': 7,
                                                                    'margin_mode': 'isolated'})
        self.assertIsNone(config['positions'][('CC/USDT', 'short')]['liquidation_price'])     # 0 当空
        ctx, account = rig.reconcile(positions=[('CA', 'long', 0.5), ('CC', 'short', 0.3)],
                                     untracked=[('CC', 'short', 0.3)], config=config,
                                     expected={'leverage_max': 10, 'margin_mode': None, 'multi_assets': None})
        state = rig.state_json('account_config')
        self.assertEqual((state['status'], state['multi_assets']), ('ok', False))
        self.assertEqual(sorted(state['symbols']), ['CA/USDT', 'CB/USDT', 'CC/USDT'])   # 名单 ∪ 持仓 ∪ 未记录
        self.assertEqual(state['symbols']['CA/USDT'], {'leverage': 7, 'margin_mode': 'isolated'})
        self.assertEqual(state['expected'], {'leverage_max': 10, 'margin_mode': None, 'multi_assets': None})
        self.assertEqual(ctx.symbol_config, config['all'])
        self.assertEqual(ctx.account_ext[('CA/USDT', 'long')],
                         {'exchange_qty': 0.5, 'exchange_seen_ms': rig.clock(), 'leverage': 7, 'margin_mode': 'isolated',
                          'liquidation_price': 80.0})
        ext = {row['symbol']: row for row in account['positions_ext']}
        self.assertEqual(sorted(ext['CA/USDT']), ['contracts', 'initial_margin', 'leverage', 'liquidation_price',
                                                  'margin_mode', 'mark_price', 'notional', 'side', 'symbol',
                                                  'unrealized_pnl'])
        self.assertEqual((ext['CA/USDT']['leverage'], ext['CA/USDT']['margin_mode'], ext['CA/USDT']['liquidation_price']),
                         (7, 'isolated', 80.0))

    def test_02_read_failure_event_only_on_the_first_failing_round(self):
        rig = self.rig
        mark = rig.mark()
        rig.sim.inject_http('/fapi/v1/multiAssetsMargin', status=503, times=None)
        try:
            rig.reconcile()
            rig.reconcile()
        finally:
            rig.sim.clear_faults()
        self.assertEqual(rig.state_json('account_config')['status'], 'read_failed')
        self.assertEqual([(e['reason'], e['detail']) for e in rig.events(mark)],
                         [('account_config_read_failed', 'ExchangeNotAvailable')])
        rig.reconcile()
        self.assertEqual(rig.state_json('account_config')['status'], 'ok')
        rig.sim.inject_http('/fapi/v2/positionRisk', status=503, times=1)
        rig.reconcile()
        self.assertEqual(len(rig.events(mark, 'account_config_read_failed')), 2)

    def test_03_liquidation_before_stop_long_and_short(self):
        rig = self.rig
        rig.sim.liquidation['CAUSDT'] = '90'
        rig.trailing('CA', 'long', None, stop_price=85.0)
        rig.sim.set_position('CEUSDT', 'SHORT', 0.2, 100.0)
        rig.sim.liquidation['CEUSDT'] = '105'
        rig.trailing('CE', 'short', None, stop_price=110.0)
        positions = [('CA', 'long', 0.5), ('CE', 'short', 0.2)]
        mark = rig.mark()
        rig.reconcile(positions=positions)
        self.assertEqual(sorted((e['reason'], e['symbol'], e['detail']) for e in rig.events(mark)),
                         [('liq_before_stop', 'CA/USDT', 'side=long liq=90 stop=85'),
                          ('liq_before_stop', 'CE/USDT', 'side=short liq=105 stop=110')])
        self.assertEqual(rig.state_json('liq_warnings'), ['CA/USDT|long', 'CE/USDT|short'])
        mark = rig.mark()
        rig.reconcile(positions=positions)
        self.assertEqual(rig.events(mark), [])
        rig.sim.liquidation['CAUSDT'] = '80'
        rig.reconcile(positions=positions)
        self.assertEqual(rig.state_json('liq_warnings'), ['CE/USDT|short'])

    def test_04_dry_is_not_checked(self):
        clean_state('dry', 't35_dry')
        rig = UnitRig('t35_dry', ('CA',), mode='dry')
        try:
            config = rig.guard.read_account_config(rig.client)
            self.assertEqual({k: config[k] for k in ('status', 'multi_assets', 'all')},
                             {'status': 'dry_not_checked', 'multi_assets': None, 'all': {}})
            before = len(rig.sim.requests)
            ctx, account = rig.reconcile(positions=[('CA', 'long', 0.5)], orders=None, config=config)
            self.assertEqual(len(rig.sim.requests), before)
            state = rig.state_json('account_config')
            self.assertEqual((state['status'], state['symbols'], state['multi_assets']), ('dry_not_checked', {}, None))
            self.assertEqual(ctx.account_ext[('CA/USDT', 'long')], {'exchange_qty': 0.5, 'exchange_seen_ms': rig.clock()})
            self.assertIsNone(rig.state('liq_warnings'))
        finally:
            rig.close()

    def test_05_fix1_e2c1_parse_error_is_read_failed_with_the_class_name(self):
        """修复第 1 轮 E2-C-1（较小一处）：整理账户设置时出错也由 read_account_config 自己按 read_failed 返回、带异常
        类名（不抛给调度器的 _safe）；account_config_read_failed 的明细是类名，不是 not_read。"""
        rig = self.rig
        rig.reconcile()
        self.assertEqual(rig.state_json('account_config')['status'], 'ok')          # 先回到 ok：下一次失败是新出现
        with mock.patch('bit.multi.open_guard.to_ccxt_symbol', side_effect=KeyError('boom')):
            config = rig.guard.read_account_config(rig.client)
        self.assertEqual((config['status'], config['error'], config['all'], config['positions']),
                         ('read_failed', 'KeyError', {}, {}))
        mark = rig.mark()
        rig.reconcile(config=config)
        self.assertEqual(rig.state_json('account_config')['status'], 'read_failed')
        self.assertEqual([e['detail'] for e in rig.events(mark, 'account_config_read_failed')], ['KeyError'])


# ====================================================================================================== S2-T-36
class S2G36SelfCheck(unittest.TestCase):
    maxDiff = None

    def test_01_per_cycle_leniency_only(self):
        rig = UnitRig('t36', ('SA',))
        try:
            settings, watchlist = rig.reader.read_settings(), rig.reader.read_watchlist()

            def new():
                return M.SelfCheck('live', 'short', rig.pool, rig.ledger, rig.reader, rig.clock)

            def fail_next():
                rig.sim.inject_http('/positionSide/dual', status=503, times=1)

            check = new()
            self.assertEqual(check.refresh(settings, watchlist, per_cycle=True)['hedge_mode'], {'ok': True, 'detail': ''})
            fail_next()
            item = check.refresh(settings, watchlist, per_cycle=True)['hedge_mode']
            self.assertEqual(item, {'ok': True, 'detail': 'last_ok; read_failed: ExchangeNotAvailable'})
            rig.pool.rate.note_limit(rig.clock(), 600)
            try:
                item = check.refresh(settings, watchlist, per_cycle=True)['hedge_mode']
            finally:
                rig.pool.rate.until_ms = 0
            self.assertEqual(item, {'ok': True, 'detail': 'last_ok; read_failed: rate_limited'})
            rig.sim.dual = False                                                  # 真的被改成单向：下一轮就拦
            item = check.refresh(settings, watchlist, per_cycle=True)['hedge_mode']
            self.assertFalse(item['ok'])
            self.assertFalse(check.ok)
            rig.sim.dual = True
            # 从没通过时读失败：不通过
            fresh = new()
            fail_next()
            item = fresh.refresh(settings, watchlist, per_cycle=True)['hedge_mode']
            self.assertEqual((item['ok'], item['detail'][:12]), (False, 'read_failed:'))
            # 真实模式的每次 refresh 都会重读持仓模式（PER_CYCLE_LIVE），上一次通过也照样读
            reread = new()
            self.assertTrue(reread.refresh(settings, watchlist, per_cycle=True)['hedge_mode']['ok'])
            before = rig.sim.count('GET', '/positionSide/dual')
            self.assertTrue(reread.refresh(settings, watchlist)['hedge_mode']['ok'])
            self.assertEqual(rig.sim.count('GET', '/positionSide/dual'), before + 1)
            self.assertEqual(M.SelfCheck.PER_CYCLE_LIVE, ('hedge_mode',))
            # 上一次通过后 run_startup() 读失败：不通过（v1.1 I-M5）
            started = new()
            self.assertTrue(started.refresh(settings, watchlist, per_cycle=True)['hedge_mode']['ok'])
            fail_next()
            item = started.run_startup()['hedge_mode']
            self.assertEqual((item['ok'], item['detail'][:12]), (False, 'read_failed:'))
            # 上一次通过后 poll() 补做（内核换了 kernel_boot_id）时读失败：不通过
            polled = new()
            self.assertTrue(polled.refresh(settings, watchlist, per_cycle=True)['hedge_mode']['ok'])
            rig.fields['kernel_boot_id'] = 'kernel-s2g36-restarted'
            rig.version += 1
            rig.write_control()
            fail_next()
            self.assertTrue(polled.poll(rig.reader.read_settings()))
            item = polled.items['hedge_mode']
            self.assertEqual((item['ok'], item['detail'][:12]), (False, 'read_failed:'))
            self.assertEqual(rig.sim.writes, [])
        finally:
            rig.close()


# ====================================================================================================== S2-T-37
class FakeList:
    def __init__(self, symbols, usable=True):
        self.members = tuple(SimpleNamespace(symbol=s) for s in symbols)
        self._usable = usable

    def usable(self, now):
        return self._usable

    def ordered(self):
        return self.members


class S2G37Markets(unittest.TestCase):
    maxDiff = None

    def test_01_throttled_refresh_rules(self):
        rig = UnitRig('t37', ('MA', 'MB'))
        disp = D.Dispatcher('short', 'live', rig.pool, rig.ledger, None, rig.reader, None, None, now_ms=rig.clock,
                            workers=1)
        try:
            start = rig.clock()

            def reloads():
                return sum(1 for r in rig.sim.requests if r['path'].endswith('/fapi/v1/exchangeInfo'))

            def at(offset_ms, watchlist, rolled=False):
                rig.clock.ms = start + offset_ms
                disp._maybe_refresh_markets(watchlist, rolled)
                return reloads()

            full = FakeList(['MA/USDT', 'MB/USDT'])
            self.assertEqual(at(100_000, full), 0)                                   # 间隔内不刷
            self.assertEqual(at(3_599_999, full), 0)
            self.assertEqual(at(3_600_000, full), 1)                                 # 满 3600 秒
            one = FakeList(['MA/USDT', 'ZZ/USDT'])
            self.assertEqual(at(3_600_000 + 899_999, one), 1)                        # 查不到合约，但距上次尝试不满 900 秒
            self.assertEqual(at(3_600_000 + 900_000, one), 2)                        # 满 900 秒补刷
            self.assertEqual(at(3_600_000 + 1_900_000, one), 2)                      # 集合没变：不再补刷
            two = FakeList(['MA/USDT', 'ZZ/USDT', 'YY/USDT'])
            self.assertEqual(at(3_600_000 + 1_900_000, two), 3)                      # 集合变了：补刷
            ok_ms = disp._markets_ok_ms
            self.assertEqual(ok_ms, start + 3_600_000 + 1_900_000)
            self.assertEqual(at(ok_ms - start + 3_600_000, two), 4)                  # 集合没变，但满 3600 秒照常刷新
            # 换日那一轮（rolled）已刷过：节流刷新什么都不做
            self.assertEqual(at(ok_ms - start + 2 * 3_600_000, full, rolled=True), 4)
            # 连续第 2 次失败写 markets_refresh_failed，之后不重复；成功后归 0
            mark = rig.mark()
            rig.sim.inject_http('/fapi/v1/exchangeInfo', status=500, times=None)
            try:
                at(ok_ms - start + 3 * 3_600_000, full)
                self.assertEqual((disp._markets_fail_streak, rig.events(mark)), (1, []))
                last_ok = disp._markets_ok_ms
                at(ok_ms - start + 3 * 3_600_000 + 1000, full)
                at(ok_ms - start + 3 * 3_600_000 + 2000, full)
            finally:
                rig.sim.clear_faults()
            self.assertEqual(disp._markets_fail_streak, 3)
            self.assertEqual([(e['reason'], e['detail']) for e in rig.events(mark)],
                             [('markets_refresh_failed', 'refresh_failed last_ok_ms=%d' % last_ok)])
            before = reloads()
            at(ok_ms - start + 3 * 3_600_000 + 3000, full)
            self.assertEqual((reloads(), disp._markets_fail_streak), (before + 1, 0))
            # 限频冷却期内：refresh_markets 不发请求、返回 False，计入失败次数；第 2 次的明细是 rate_limited
            mark = rig.mark()
            rig.pool.rate.note_limit(rig.clock(), 3 * 3600)
            try:
                before = reloads()
                at(ok_ms - start + 4 * 3_600_000 + 3000, full)
                at(ok_ms - start + 4 * 3_600_000 + 4000, full)
                self.assertEqual(reloads(), before)
            finally:
                rig.pool.rate.until_ms = 0
            self.assertTrue(rig.events(mark)[0]['detail'].startswith('rate_limited last_ok_ms='), rig.events(mark))
            self.assertEqual(rig.sim.writes, [])
        finally:
            disp.shutdown()
            rig.close()

    def test_02_command_thread_and_the_markets_lock(self):
        """v1.1 m5 / v1.2 D-S-4、D-S-5、D-I-4：取数据不持锁（平仓不等）；换数据持锁（平仓、部分平仓、重置等它换完）；
        clear_open_hold、switch_model 不取这把锁；刷新等不到锁这次不换、fail_streak 加一。"""
        eng = GEngine('s2t37', ('LA', 'LB', 'LC', 'LD'), sim=GSim(('LA', 'LB', 'LC', 'LD')))
        eng.start()
        commands = ThreadPoolExecutor(max_workers=1, thread_name_prefix='bit-multi-commands')
        raw0 = eng.pool._clients[0].raw
        try:
            eng.arm_and_seed()
            eng.cross_up('LA', 'LB', 'LC')
            opened = eng.cycle('running')
            self.assertEqual(opened['opens'], 3, opened)

            def submit(kind, **fields):
                eng.refresh()
                op_id, _path = eng.command(kind, **fields)
                return op_id, commands.submit(eng.runner.poll_once)

            @contextlib.contextmanager
            def slow(name, engine_lock=False):
                """raw0.<name> 先报到再等放行；刷新在另一个线程里跑（engine_lock=True 时像主线程那样持着 engine_lock）。"""
                original = getattr(raw0, name)
                reached, release, box = threading.Event(), threading.Event(), []

                def wrapper(*args, **kwargs):
                    reached.set()
                    release.wait(60)
                    return original(*args, **kwargs)

                def refresh():
                    if engine_lock:
                        with eng.dispatcher.engine_lock:
                            box.append(eng.pool.refresh_markets())
                    else:
                        box.append(eng.pool.refresh_markets())

                setattr(raw0, name, wrapper)
                worker = threading.Thread(target=refresh)
                try:
                    worker.start()
                    self.assertTrue(reached.wait(30), 'refresh did not reach %s' % name)
                    yield release
                finally:
                    release.set()
                    worker.join(60)
                    delattr(raw0, name)
                self.assertEqual(box, [True])

            # 取数据进行中收到 close_one：平仓不等、立刻照常成功
            with slow('fetch_markets'):
                op_id, future = submit('close_one', symbol='LA/USDT', side='long')
                self.assertEqual(future.result(timeout=60), 1)
                self.assertEqual(eng.ack(op_id)['status'], 'ok')
            self.assertIsNone(eng.record('LA'))
            # 换数据进行中：close_one、partial_close、reset_symbol 都等换完后照常执行
            for kind, fields in (('close_one', {'symbol': 'LB/USDT', 'side': 'long'}),
                                 ('partial_close', {'symbol': 'LC/USDT', 'side': 'long', 'fraction': 0.5}),
                                 ('reset_symbol', {'symbol': 'LA/USDT'})):
                with slow('set_markets') as release:
                    op_id, future = submit(kind, **fields)
                    time.sleep(0.5)
                    self.assertFalse(future.done(), '%s did not wait for the markets swap' % kind)
                    release.set()
                    self.assertEqual(future.result(timeout=60), 1)
                ack = eng.ack(op_id)
                self.assertEqual(ack['status'], 'ok', ack)
                self.assertFalse([w for w in ack['warnings'] if 'BadSymbol' in w or 'KeyError' in w], ack)
            self.assertIsNone(eng.record('LB'))
            self.assertAlmostEqual(eng.record('LC')['amount'], 0.05, places=9)
            # clear_open_hold 不取这把锁：换数据进行中照样立刻完成
            eng.holds.put('LD/USDT', 'qty_mismatch', 'side=long')
            with slow('set_markets'):
                op_id, future = submit('clear_open_hold', symbol='LD/USDT')
                self.assertEqual(future.result(timeout=10), 1)
                self.assertEqual(eng.ack(op_id)['status'], 'ok')
            # switch_model 也不取它：仍只试取 engine_lock（刷新时主线程持着它）→ 留到下一次轮询
            with slow('set_markets', engine_lock=True):
                op_id, future = submit('switch_model', model='m2')
                self.assertEqual(future.result(timeout=10), 0)                       # 推迟：文件留着
                self.assertIsNone(eng.ack(op_id))
            self.assertEqual(commands.submit(eng.runner.poll_once).result(timeout=60), 1)
            self.assertEqual(eng.ack(op_id)['status'], 'ok')
            _op, future = submit('switch_model', model='m1')
            self.assertEqual(future.result(timeout=60), 1)
            # 指令线程持着市场信息锁（平仓进行中）时到了刷新时刻：等不到锁这次不换、fail_streak 加一；等得到就换
            held, let_go = threading.Event(), threading.Event()

            def hold_lock(seconds=None):
                with eng.pool.markets_lock:
                    held.set()
                    if seconds is None:
                        let_go.wait(60)
                    else:
                        time.sleep(seconds)

            holder = threading.Thread(target=hold_lock)
            holder.start()
            self.assertTrue(held.wait(10))
            markets_before = raw0.markets
            eng.dispatcher._markets_ok_ms -= 3_600_001
            try:
                with mock.patch.object(multi_cfg, 'MARKETS_LOCK_WAIT_S', 0.2):
                    eng.dispatcher._maybe_refresh_markets(eng.reader.read_watchlist(), False)
            finally:
                let_go.set()
                holder.join(30)
            self.assertEqual(eng.dispatcher._markets_fail_streak, 1)
            self.assertIs(raw0.markets, markets_before)                              # 市场信息没动
            held.clear()
            holder = threading.Thread(target=hold_lock, args=(0.5,))
            holder.start()
            self.assertTrue(held.wait(10))
            with mock.patch.object(multi_cfg, 'MARKETS_LOCK_WAIT_S', 10):
                eng.dispatcher._maybe_refresh_markets(eng.reader.read_watchlist(), False)
            holder.join(30)
            self.assertEqual(eng.dispatcher._markets_fail_streak, 0)
            self.assertIsNot(raw0.markets, markets_before)
            self.assertEqual(eng.sim.writes, [])
            self.assertEqual(eng.sim.unhandled, [])
        finally:
            commands.shutdown(wait=True)
            eng.close()


# ====================================================================================================== S2-T-38
class S2G38PerSymbol(unittest.TestCase):
    maxDiff = None

    def run_engine(self, name, table):
        settings = {} if table is None else {'trade_notional_by_symbol': table}
        eng = GEngine(name, ('NA', 'NB'), settings=settings)
        eng.start()
        try:
            eng.arm_and_seed()
            eng.cross_up('NA', 'NB')
            summary = eng.cycle('running')
            self.assertEqual(summary['opens'], 2, summary)
            opens = {o['symbol']: o for o in eng.orders_of(summary['cycle_id']) if o['category'] == 'open'}
            objects = {}
            for symbol in ('NA/USDT', 'NB/USDT'):
                with eng.dispatcher.symbol_lock(symbol):
                    objects[symbol] = eng.dispatcher.build_symbol_objects(symbol, eng.pool.client_for_thread())
            return {'req': {s: o['req_amount'] for s, o in opens.items()},
                    'cid': {s: o['client_order_id'] for s, o in opens.items()},
                    'book': {'%s|%s' % k: v for k, v in eng.book().items()},
                    'position_size': {s: objs['cfg']['position_size'] for s, objs in objects.items()},
                    'notional_for': {s: eng.dispatcher.notional_for(s) for s in objects}}
        finally:
            eng.close()

    def test_01_per_symbol_amount_and_empty_table(self):
        with_table = self.run_engine('s2t38_table', {'NAUSDT': 20})
        empty = self.run_engine('s2t38_empty', {})
        write_evidence('s2t38_runs.json', {'with_table': with_table, 'empty': empty})
        self.assertEqual(with_table['req'], {'NA/USDT': 0.2, 'NB/USDT': 0.1})          # 20 / 100、10 / 100
        self.assertEqual(with_table['book'], {'NA|long': 0.2, 'NB|long': 0.1})
        self.assertEqual(with_table['position_size'], {'NA/USDT': 20.0, 'NB/USDT': 10})
        self.assertEqual(with_table['notional_for'], {'NA/USDT': 20.0, 'NB/USDT': 10.0})
        self.assertEqual(empty['req'], {'NA/USDT': 0.1, 'NB/USDT': 0.1})                # 表空：与原来逐笔相同
        self.assertEqual(empty['notional_for'], {'NA/USDT': 10.0, 'NB/USDT': 10.0})

    def test_02_nail_cid_prefix_of_the_real_open_order(self):
        """v1.2 D-I-12 钉子断言：E2-11 装配出来的 cid_prefixes 里有一项是原策略本轮开仓单 clientOrderId 的前缀。"""
        runs = H.read_json(os.path.join(EV, 's2t38_runs.json'))
        cids = list(runs['with_table']['cid'].values()) + list(runs['empty']['cid'].values())
        self.assertEqual(len(cids), 4)
        for cid in cids:
            self.assertTrue(any(cid.startswith(prefix) for prefix in CID_PREFIXES), cid)
            self.assertTrue(cid.startswith('DMR12_SHORT_'), cid)


# ====================================================================================================== S2-T-39
class S2G39ClearHold(unittest.TestCase):
    maxDiff = None

    def test_01_clear_open_hold(self):
        eng = GEngine('s2t39', ('HA', 'HB'))
        eng.start()
        commands = ThreadPoolExecutor(max_workers=1, thread_name_prefix='bit-multi-commands')
        try:
            eng.holds.put('HA/USDT', 'qty_mismatch', 'side=long')
            eng.holds.put('HA/USDT', 'foreign_order', 'kind=normal id=77', ref_ids=['77'])
            mark = eng.count('gate_event')
            op_id, ack, finished = eng.run_command('clear_open_hold', symbol='HA/USDT')
            self.assertEqual((finished, ack['status'], ack['reason']), (1, 'ok', None))
            self.assertEqual(ack['per_position'], [{'symbol': 'HAUSDT', 'side': None, 'result': 'cleared',
                                                    'reason': 'qty_mismatch,foreign_order', 'order_id': None,
                                                    'remaining_amount': None}])
            self.assertEqual(eng.holds.all(), {})
            events = eng.rows('SELECT reason, symbol, detail FROM gate_event ORDER BY id')[mark:]
            self.assertEqual(events, [
                {'reason': 'open_hold_cleared', 'symbol': 'HA/USDT',
                 'detail': 'reason=qty_mismatch by=command:%s after_cycles=0 operator=stub' % op_id},
                {'reason': 'open_hold_cleared', 'symbol': 'HA/USDT',
                 'detail': 'reason=foreign_order by=command:%s after_cycles=0 operator=stub' % op_id}])
            detail = json.loads(eng.rows('SELECT detail FROM command_log WHERE op_id = ?', (op_id,))[0]['detail'])
            self.assertEqual([i['reason'] for i in detail['cleared']['items']], ['qty_mismatch', 'foreign_order'])
            _op, ack, _n = eng.run_command('clear_open_hold', symbol='HA/USDT')
            self.assertEqual((ack['status'], ack['reason']), ('refused', 'no_open_hold'))
            # 币种不合格
            bad = uuid.uuid4().hex
            atomic_write_json(os.path.join(eng.paths['commands'], '000000-%s.json' % bad), {
                'op_id': bad, 'kind': 'clear_open_hold', 'symbol': 'HA-USDT', 'operator': 'stub',
                'created_ms': B.now_ms(), 'expires_ms': B.now_ms() + 60_000})
            eng.poll()
            self.assertEqual((eng.ack(bad)['status'], eng.ack(bad)['reason']), ('failed', 'malformed'))
            # 应急通道的执行器
            from bit.bit_multi_rescue import RescueRunner
            rescue = RescueRunner('dry', eng.dispatcher, eng.pool, eng.ledger, eng.reader, None)
            eng.holds.put('HB/USDT', 'qty_mismatch', 'side=long')
            rescue_op, _path = eng.command('clear_open_hold', symbol='HB/USDT')
            rescue.poll_once()
            self.assertEqual((eng.ack(rescue_op)['status'], eng.ack(rescue_op)['reason']), ('refused', 'rescue_close_only'))
            self.assertIsNotNone(eng.holds.get('HB/USDT'))
            # 该币的锁被别的线程占着：照样立刻完成（不等这把锁）
            with eng.dispatcher.symbol_lock('HB/USDT'):
                op_id, _path = eng.command('clear_open_hold', symbol='HB/USDT')
                self.assertEqual(commands.submit(eng.runner.poll_once).result(timeout=10), 1)
            self.assertEqual(eng.ack(op_id)['status'], 'ok')
            self.assertIsNone(eng.holds.get('HB/USDT'))
        finally:
            commands.shutdown(wait=True)
            eng.close()

    def test_02_engine_without_a_guard_refuses(self):
        eng = GEngine('s2t39_noguard', ('HA',), use_guard=False)
        eng.start()
        try:
            _op, ack, _n = eng.run_command('clear_open_hold', symbol='HA/USDT')
            self.assertEqual((ack['status'], ack['reason']), ('refused', 'open_hold_unsupported'))
        finally:
            eng.close()


# ====================================================================================================== S2-T-40
class S2G40OpenFailed(unittest.TestCase):
    def test_01_dry_book_refusal_is_visible_as_open_failed(self):
        """演练账簿以 minQty 拒开仓 → symbol_cycle.action='open_failed'、error 是拒单文字（E2-9 在 _record 里，与外包层
        无关；这里用不装外包层的引擎，否则外包层第 ⑤ 项按同一个最小数量先拒，原策略根本不会下单）。"""
        specs = {'OF': {'amount_min': 1}}
        eng = GEngine('s2t40', ('OF', 'OK'), use_guard=False, sim=GSim(('OF', 'OK'), specs=specs))
        eng.start()
        try:
            eng.arm_and_seed()
            eng.cross_up('OF', 'OK')
            summary = eng.cycle('running')
            rows = eng.symbol_rows(summary['cycle_id'])
            row = rows['OF/USDT']
            self.assertEqual((row['action'], row['permit']), ('open_failed', 'granted'), row)
            self.assertIn('-1013', row['error'])
            self.assertIn('minQty', row['error'])
            self.assertLessEqual(len(row['error']), 200)
            self.assertEqual(rows['OK/USDT']['action'], 'open')
        finally:
            eng.close()


# ====================================================================================================== S2-T-41
class S2G41MainAssembly(unittest.TestCase):
    maxDiff = None

    def test_01_main_run_once_dry(self):
        sim = GSim(('AA', 'AB'))
        for base in ('AA', 'AB'):
            sim.set_path(base + 'USDT', TF_S, 'down')
            sim.set_path(base + 'USDT', TF_L, 'up')
        root = os.path.join(EV, 'main41')
        bridge = os.path.join(root, 'bridge')
        B.move_aside(D.state_dir(multi_cfg.DRY_DATA_ROOT), os.path.join(root, 'state_before'))
        B.move_aside(os.path.join(multi_cfg.DRY_DATA_ROOT, 'dry_book.json'), os.path.join(root, 'state_before'))
        clock = StepClock()
        now = clock()
        B.write_json(os.path.join(bridge, 'control', 'settings.json'), B.settings_doc('stopped', 1, written_ms=now))
        B.write_json(os.path.join(bridge, 'control', 'watchlist.json'),
                     B.watchlist_doc(('AA', 'AB'), now - 3600_000, written_ms=now))
        created = []

        class Recording(OpenGuard):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created.append(self)

        with mock.patch.object(M, 'OpenGuard', Recording):
            code = M.main(['--run-once', '--timeframe', TF_S, '--bridge-dir', bridge], now_ms=clock,
                          client_factory=sim.client_factory)
        self.assertEqual(code, M.EXIT_OK)
        self.assertEqual(len(created), 1)
        guard = created[0]
        self.assertEqual(guard.cid_prefixes, ('DMR12_SHORT_', 'DMR6_LONG_'))
        self.assertEqual(guard.pool.hooks.hold_sink, guard.hold_from_pool)
        listener = guard.pool.hooks.margin_listener
        self.assertIsInstance(listener.__self__, OpenArbiter)
        self.assertIs(listener.__func__, OpenArbiter.note_insufficient_funds)
        self.assertIs(guard._arbiter, listener.__self__)
        db = os.path.join(bridge, 'engine_dry.sqlite')
        pointer = H.read_json(os.path.join(bridge, 'engine_current.json'))
        started = pointer['started_ms']
        state = {r['key']: r for r in ro_rows(db, 'SELECT key, value, updated_ms FROM engine_state')}
        self.assertEqual(json.loads(state['capabilities']['value']), list(multi_cfg.ENGINE_CAPABILITIES))
        self.assertGreaterEqual(state['capabilities']['updated_ms'], started)
        self.assertEqual(state['ledger_ext']['value'], '2')
        self.assertGreaterEqual(state['ledger_ext']['updated_ms'], started)          # E2-11 的重写生效（v1.2 D-S-2）
        self.assertNotIn('ledger_ext_error', state)
        self.assertEqual(json.loads(state['open_holds']['value']), {})
        self.assertGreater(state['open_holds']['updated_ms'], started)
        self.assertEqual(json.loads(state['account_config']['value'])['status'], 'dry_not_checked')
        orders = json.loads(state['exchange_orders']['value'])
        self.assertEqual((orders['read_ok'], orders['open_count'], orders['inflight']), (True, 0, []))
        self.assertEqual(json.loads(state['stop_missing']['value']), [])
        snapshot = ro_rows(db, 'SELECT positions_ext, exchange_orders, holds FROM account_snapshot ORDER BY id DESC')[0]
        self.assertEqual(json.loads(snapshot['holds']), {})
        self.assertEqual(json.loads(snapshot['exchange_orders'])['checked_ms'], orders['checked_ms'])
        self.assertEqual(json.loads(snapshot['positions_ext']), [])
        cycles = ro_rows(db, 'SELECT symbols, errors, note, mode FROM cycle')
        self.assertEqual(cycles, [{'symbols': 2, 'errors': 0, 'note': None, 'mode': 'dry'}])
        self.assertEqual((sim.writes, sim.signed, sim.unhandled), ([], 0, []))


# ====================================================================================================== S2-T-42
class S2G42Compat(unittest.TestCase):
    """Dispatcher(guard=None) 跑一轮与改动前的行为一致（场景同 test_p2_permit_cycle PCA test_01：闸关着暖机、闸开着
    两个币上穿、一个币下穿）；装了外包层而各项检查都通过时，订单与持仓和不装一样。"""
    maxDiff = None
    BASES = ('PA', 'PB', 'PC', 'PD')

    def scenario(self, name, use_guard):
        eng = GEngine(name, self.BASES, use_guard=use_guard)
        eng.start()
        try:
            prepare_short(eng, 'PC')
            for base in ('PA', 'PB', 'PD'):
                eng.sim.set_path(base + 'USDT', TF_S, 'down')
                eng.sim.set_path(base + 'USDT', TF_L, 'up')
            warm = eng.cycle('stopped')
            self.assertEqual((warm['errors'], warm['opens']), (0, 0))
            eng.cross_up('PA', 'PB')
            cross_down_to(eng, 'PC', 100.0)
            summary = eng.cycle('running')
            snapshot = eng.rows('SELECT positions_ext, exchange_orders, holds FROM account_snapshot ORDER BY id DESC')[0]
            return {'summary': {k: summary[k] for k in ('symbols', 'ok', 'errors', 'opens', 'closes', 'note')},
                    'orders': sorted((o['symbol'], o['category'], o['side'], o['position_side'], o['reason'], o['result'],
                                      o['req_amount']) for o in eng.orders_of(summary['cycle_id'])),
                    'held': sorted(eng.held()), 'book': {'%s|%s' % k: v for k, v in eng.book().items()},
                    'events': [(e['reason'], e['symbol']) for e in eng.gate_events(summary['cycle_id'])],
                    'keys': sorted(k for k in ('open_holds', 'exchange_orders', 'stop_missing', 'account_config',
                                               'capabilities', 'liq_warnings') if eng.state(k) is not None),
                    'snapshot': snapshot, 'writes': list(eng.sim.writes)}
        finally:
            eng.close()

    def test_01_guard_none_is_the_original_path(self):
        plain = self.scenario('s2t42_plain', False)
        guarded = self.scenario('s2t42_guarded', True)
        write_evidence('s2t42_runs.json', {'plain': plain, 'guarded': guarded})
        self.assertEqual(plain['summary'], {'symbols': 4, 'ok': 4, 'errors': 0, 'opens': 3, 'closes': 0, 'note': None})
        self.assertEqual(plain['orders'], [('PA/USDT', 'open', 'buy', 'LONG', 'signal', 'dry', 0.1),
                                           ('PB/USDT', 'open', 'buy', 'LONG', 'signal', 'dry', 0.1),
                                           ('PC/USDT', 'open', 'sell', 'SHORT', 'signal', 'dry', 0.1)])
        self.assertEqual(plain['events'], [])
        self.assertEqual(plain['keys'], [])                                         # 第二阶段的键一个都不写
        self.assertEqual(plain['snapshot'], {'positions_ext': None, 'exchange_orders': None, 'holds': None})
        for key in ('summary', 'orders', 'held', 'book', 'events', 'writes'):
            self.assertEqual(plain[key], guarded[key], key)
        self.assertEqual(guarded['keys'], ['account_config', 'exchange_orders', 'open_holds', 'stop_missing'])


# ====================================================================================================== S2-T-43
class StubArbiter:
    def __init__(self, answer):
        self.answer = answer

    def precheck(self, symbol):
        return self.answer


class S2G43Precheck(unittest.TestCase):
    maxDiff = None

    def test_01_precheck_returns_the_same_code_and_changes_nothing(self):
        rig = UnitRig('t43', ('PA', 'PB'), listed=('PA',))
        try:
            arbiter = rig.arbiter

            def compare(label, symbol='PA'):
                mark, denials = rig.mark(), rig.denials()
                armed_state, armed = rig.state('gate_armed'), arbiter._armed
                pre = arbiter.precheck(symbol + '/USDT')
                self.assertEqual((rig.mark(), rig.denials(), rig.state('gate_armed'), arbiter._armed),
                                 (mark, denials, armed_state, armed), label)
                result = arbiter.permit_for(symbol + '/USDT')(symbol + '/USDT', 'long', 10.0, {})
                self.assertIsNotNone(pre, label)
                self.assertEqual(result, (False, pre[0]), label)
                return pre

            # 0 没有进行中的轮次 / 自检没过
            arbiter.end_cycle()
            self.assertEqual(compare('no_cycle'), ('self_check_failed', 'no_active_cycle'))
            rig.open_cycle(selfcheck_ok=False, guard=False)
            self.assertEqual(compare('selfcheck'), ('self_check_failed', 'hedge_mode'))
            # 1 设置过期、周期不合法、没确认真实交易
            rig.open_cycle(guard=False)
            rig.write_control(settings_ms=rig.clock() - 120_000)
            self.assertEqual(compare('stale'), ('settings_stale', 'not_fresh'))
            rig.fields.update(timeframe_short='2h', timeframe_long='30m')
            rig.open_cycle(guard=False)
            self.assertEqual(compare('timeframes')[0], 'settings_invalid')
            rig.fields.update(timeframe_short=TF_S, timeframe_long=TF_L, live_confirm=False)
            rig.open_cycle(guard=False)
            self.assertEqual(compare('live_confirm')[0], 'live_not_confirmed')
            rig.fields.update(live_confirm=True)
            # 2 开仓闸关着
            rig.gate = 'stopped'
            rig.open_cycle(guard=False)
            self.assertEqual(compare('gate'), ('gate_closed', 'gate=stopped'))
            rig.gate = 'running'
            # 3 名单失效、币不在名单
            rig.list_fields = {'valid': False}
            rig.open_cycle(guard=False)
            self.assertEqual(compare('list_invalid')[0], 'list_invalid')
            rig.list_fields = {}
            rig.open_cycle(guard=False)
            self.assertEqual(compare('not_in_list', 'PB'), ('not_in_list', None))
            # 4 限频
            rig.pool.rate.note_limit(rig.clock(), 600)
            try:
                self.assertEqual(compare('rate_limited'), ('rate_limited', None))
            finally:
                rig.pool.rate.until_ms = 0
            self.assertIsNone(arbiter.precheck('PA/USDT'))
            self.assertIsNone(arbiter.precheck(None))
            # 读到「已停止」也不解锁：只有原许可的 _ask 解锁（D15）
            unarmed = OpenArbiter('live', rig.reader, rig.pool.rate, rig.ledger, lambda: set(), rig.clock)
            rig.write_control()                                       # 开仓闸运行中：begin_cycle 不会解锁
            unarmed.begin_cycle(99, 'short', 'm1', True, '', {'ok': True, 'equity': 1000.0, 'gross_notional': 0.0},
                                ['PA/USDT'], rig.reader.read_settings())
            self.assertFalse(unarmed._armed)
            rig.gate, rig.version = 'stopped', rig.version + 1
            rig.write_control()
            mark = rig.mark()
            self.assertEqual(unarmed.precheck('PA/USDT'), ('gate_closed', 'not_armed'))
            self.assertEqual((unarmed._armed, rig.state('gate_armed'), rig.mark()), (False, '0', mark))
            self.assertEqual(unarmed.permit_for('PA/USDT')('PA/USDT', 'long', 10.0, {}), (False, 'gate_closed'))
            self.assertTrue(unarmed._armed)
        finally:
            rig.close()

    def test_02_guard_hands_the_call_to_the_original_permit_when_precheck_denies(self):
        bases = ('LTC', 'PB')
        rig = UnitRig('t43_handover', bases, sim=GSim(bases, specs=EXCHANGE_SPECS), listed=('LTC',))
        try:
            def only_the_permit_code(label, setup, teardown, code, base='LTC'):
                setup()
                try:
                    mark = rig.mark()
                    result, calls = rig.ask(base, ltc_info())
                    events = rig.events(mark)
                finally:
                    teardown()
                self.assertEqual((result, calls), ((False, code), 1), label)
                self.assertEqual([e['reason'] for e in events], [code], label)        # 没有 exchange_rule

            def gate_closed():
                rig.gate = 'stopped'
                rig.open_cycle()

            def gate_open():
                rig.gate = 'running'

            only_the_permit_code('gate', gate_closed, gate_open, 'gate_closed')

            def list_invalid():
                rig.list_fields = {'valid': False}
                rig.open_cycle()

            def list_ok():
                rig.list_fields = {}

            only_the_permit_code('list', list_invalid, list_ok, 'list_invalid')
            only_the_permit_code('not_in_list', rig.open_cycle, lambda: None, 'not_in_list', base='PB')

            def limited():
                rig.open_cycle()
                rig.pool.rate.note_limit(rig.clock(), 600)

            def unlimited():
                rig.pool.rate.until_ms = 0

            only_the_permit_code('rate', limited, unlimited, 'rate_limited')
            only_the_permit_code('selfcheck', lambda: rig.open_cycle(selfcheck_ok=False), lambda: None,
                                 'self_check_failed')
            # 预检内部出错 → 外包层照常检查
            rig.open_cycle()
            with mock.patch.object(rig.arbiter, '_checks_0_to_4', side_effect=RuntimeError('broken')):
                self.assertIsNone(rig.arbiter.precheck('LTC/USDT'))
                mark = rig.mark()
                result, calls = rig.ask('LTC', ltc_info())
            self.assertEqual((result, calls), ((False, 'exchange_rule'), 0))
            self.assertEqual([e['reason'] for e in rig.events(mark)], ['exchange_rule'])
        finally:
            rig.close()

    def test_03_cycle_not_ready_is_guard_error(self):
        """v1.2 D-S-9 的 _cycle_ready（单元层）：构造后没调 begin_cycle、begin_cycle 中途抛异常（直接调用时照样抛给
        调用方）、end_cycle 之后：预检通过时 _check 拒 guard_error，原许可没被调用；begin_cycle 正常之后放行。
        修复第 2 轮（§10 R-17 ③）：调度器改为经 _safe 调 begin_cycle，「begin_cycle 中途抛异常」那一轮的调度器行为
        （本轮照常处理各币、新开一律 guard_cycle_not_ready、写 guard_error 事件、平仓照常）见 test_05。"""
        rig = UnitRig('t43_ready', ('RA',))
        try:
            def denied_not_ready(label):
                mark = rig.mark()
                result, calls = rig.ask('RA', {'price': 100.0, 'quantity': 0.1})
                self.assertEqual((result, calls), ((False, 'guard_error'), 0), label)
                self.assertEqual([(e['reason'], e['detail']) for e in rig.events(mark)],
                                 [('guard_error', 'RuntimeError: guard_cycle_not_ready')], label)

            rig.open_cycle(guard=False)                       # 原许可开了轮，外包层还没 begin_cycle
            denied_not_ready('never_begun')
            settings = rig.reader.read_settings()
            with self.assertRaises(KeyError):
                rig.guard.begin_cycle(SimpleNamespace(cycle_id=99, model='m1'), {'untracked': [{'symbol': 'RA/USDT'}]},
                                      {'config': None}, settings)
            denied_not_ready('begin_raised')
            rig.open_cycle()
            self.assertEqual(rig.ask('RA', {'price': 100.0, 'quantity': 0.1}), ((True, ''), 1))
            rig.guard.end_cycle()
            rig.open_cycle(guard=False)
            denied_not_ready('after_end')
        finally:
            rig.close()

    def test_04_r2_race_precheck_denies_but_the_permit_grants(self):
        """主控裁定 R-2：S2-T-43a / 43b / 43c。"""
        rig = UnitRig('t43_race', ('RA', 'RB'))
        try:
            guard = rig.new_guard(arbiter=StubArbiter(('gate_closed', 'gate=stopped')))
            rig.open_cycle()
            granted = (True, '')
            # 43a：预检拒 → 原许可批 → 外包层 ① 拒
            rig.holds.put('RA/USDT', 'qty_mismatch', 'side=long')
            permit = Counted(lambda *args: granted)
            mark, denials = rig.mark(), rig.denials()
            result = guard.wrap(permit, 'RA/USDT', rig.client)('RA/USDT', 'long', 10.0, {'price': 100.0, 'quantity': 0.1})
            self.assertEqual((result, permit.calls), ((False, 'open_hold'), 1))
            self.assertEqual([e['reason'] for e in rig.events(mark)], ['open_hold'])
            self.assertEqual(rig.denials(), denials + 1)
            # 43b：预检拒 → 原许可批 → 外包层全过：原样返回原许可的结果
            permit = Counted(lambda *args: granted)
            mark = rig.mark()
            result = guard.wrap(permit, 'RB/USDT', rig.client)('RB/USDT', 'long', 10.0, {'price': 100.0, 'quantity': 0.1})
            self.assertIs(result, granted)
            self.assertEqual((permit.calls, rig.events(mark)), (1, []))
            # 43c：预检拒 → 原许可拒：原样返回原许可的结果，外包层不写任何事件、不调用 _check
            refusal = (False, 'gate_closed')
            permit = Counted(lambda *args: refusal)
            mark, denials = rig.mark(), rig.denials()
            with mock.patch.object(guard, '_check', side_effect=AssertionError('_check must not run')) as check:
                result = guard.wrap(permit, 'RA/USDT', rig.client)('RA/USDT', 'long', 10.0, {})
            self.assertIs(result, refusal)
            self.assertEqual((permit.calls, check.call_count, rig.events(mark), rig.denials()), (1, 0, [], denials))
        finally:
            rig.close()

    def test_05_fix2_e2s4_begin_cycle_error_in_a_real_cycle(self):
        """修复第 2 轮 E2-S-4（主控裁定 §10 R-17 ③）：调度器经 _safe('外包层开轮', …) 调 guard.begin_cycle。它中途抛异常
        的那一轮照常处理各币（不是 cycle_error）：新开一律 guard_error guard_cycle_not_ready，写 guard_error 事件
        （带本轮轮次）、denials_today 加一；原策略的信号平仓照常下单。端到端（演练，原策略经原入口）：KA 持空仓、反手；
        KB 没持仓、开多。"""
        eng = GEngine('s2t43_begin', ('KA', 'KB'))
        eng.start()
        try:
            prepare_short(eng, 'KA')
            eng.sim.set_path('KBUSDT', TF_S, 'down')
            eng.sim.set_path('KBUSDT', TF_L, 'up')
            seeded = eng.cycle('stopped')
            self.assertEqual((seeded['errors'], seeded['opens']), (0, 0), seeded)
            cross_down_to(eng, 'KA', 100.0)
            opened = eng.cycle('running')
            self.assertEqual(opened['opens'], 1, opened)
            self.assertEqual(eng.record('KA')['side'], 'short')
            reverse_up_to(eng, 'KA', 100.0)
            eng.cross_up('KB')
            real_begin = eng.guard.begin_cycle
            calls = []

            def broken_begin(ctx, extras, account, settings):
                calls.append(ctx.cycle_id)
                # 真实的 begin_cycle：未记录仓位里一项缺 side —— 先把 _cycle_ready 置假、记下轮次，再在中途抛 KeyError
                return real_begin(ctx, {'untracked': [{'symbol': 'KA/USDT'}]}, account, settings)

            denials = int(eng.state('denials_today') or 0)
            with mock.patch.object(eng.guard, 'begin_cycle', side_effect=broken_begin):
                summary = eng.cycle('running')
            cycle_id = summary['cycle_id']
            self.assertEqual(calls, [cycle_id])
            self.assertEqual((summary['note'], summary['symbols'], summary['errors'], summary['opens']),
                             (None, 2, 0, 0), summary)                                       # 不是 cycle_error
            rows = eng.symbol_rows(cycle_id)
            ka, kb = rows['KA/USDT'], rows['KB/USDT']
            self.assertEqual((ka['signal'], ka['action'], ka['permit'], ka['permit_reason'], ka['error']),
                             ('LONG', 'reverse', 'denied', 'guard_error', None))
            self.assertEqual((kb['signal'], kb['action'], kb['permit'], kb['permit_reason'], kb['error']),
                             ('LONG', 'none', 'denied', 'guard_error', None))
            self.assertEqual([(o['category'], o['side'], o['position_side'], o['reason'], o['result'])
                              for o in eng.orders_of(cycle_id, 'KA')],
                             [('close', 'buy', 'SHORT', 'reverse', 'dry')])                 # 平仓照常下单
            self.assertEqual(eng.orders_of(cycle_id, 'KB'), [])
            self.assertIsNone(eng.record('KA'))                                              # 没有反向开仓
            self.assertIsNone(eng.record('KB'))
            self.assertEqual(sorted((e['reason'], e['symbol'], e['detail']) for e in eng.gate_events(cycle_id)),
                             [('guard_error', 'KA/USDT', 'RuntimeError: guard_cycle_not_ready'),
                              ('guard_error', 'KB/USDT', 'RuntimeError: guard_cycle_not_ready')])
            self.assertEqual(int(eng.state('denials_today') or 0), denials + 2)
            self.assertFalse(eng.guard._cycle_ready)                                         # 收轮后仍为假
            self.assertEqual(eng.sim.writes, [])
        finally:
            eng.close()


if __name__ == '__main__':
    H.main(__file__)
