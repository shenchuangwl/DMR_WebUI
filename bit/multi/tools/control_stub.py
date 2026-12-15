# -*- coding: utf-8 -*-
"""P2 专用的替身内核（BM-14 的配套工具）：代替 WebUI 内核写桥接目录里的设置、名单和指令。

在项目根目录运行： python -m bit.multi.tools.control_stub <serve|set|command> …

- 不导入策略，也不导入 bit.config 的任何模块（本进程不会读 .env）。
- kernel_boot_id 永远是 "stub-<pid>-<启动毫秒>"，live_confirm 永远是 false，没有任何参数能改
  （引擎遇到 stub 编号会拒绝真实模式，契约 D1）。
- 唯一可能发出的网络请求：给了 --from-live-list 时对本机选币服务名单接口的 GET（见 LIVE_LIST_URL）。
- control/stub_overrides.json 相当于内核保存下来的设置：`set` 写入的值一直有效，直到再次 `set`；
  serve 启动时的命令行参数只是没有被覆盖的那些项的初值。
"""
import argparse
import fcntl
import json
import math
import os
import re
import signal
import sys
import time
import urllib.request
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from bit.multi.control_reader import atomic_write_json, bridge_layout, to_ccxt_symbol, to_list_symbol

LIVE_LIST_URL = 'http://127.0.0.1:18080/api/v1/onlycoin/live'
LIVE_LIST_TIMEOUT_S = 10
COMMAND_KINDS = ('close_one', 'partial_close', 'close_all', 'switch_model', 'reset_symbol', 'dry_inject_position')
DAY_MS = 86400000
_TRUE = ('true', '1', 'yes', 'on')
_FALSE = ('false', '0', 'no', 'off')


def _real_now_ms():
    return int(time.time() * 1000)


def _read_json(path):
    """读一个 JSON 对象；不存在、读不了或不是对象时返回 None。"""
    try:
        with open(path, 'rb') as f:
            obj = json.loads(f.read().decode('utf-8'))
    except (OSError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _utc_date(ms):
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime('%Y-%m-%d')


def _iso_to_ms(text):
    """'2026-12-02T01:15:00Z'（可带小数秒）-> 毫秒。没有时区的按 UTC 算。"""
    if not isinstance(text, str):
        raise ValueError('时间不是字符串')
    dt = datetime.fromisoformat(text.strip().replace('Z', '+00:00'))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(round(dt.timestamp() * 1000))


def _parse_symbols(text):
    """'A,B' -> ['AUSDT 写法', …]；去重保序。有不合格的币种就抛 ValueError。"""
    result = []
    for part in str(text).split(','):
        part = part.strip()
        if not part:
            continue
        list_symbol = to_list_symbol(part)
        if to_ccxt_symbol(list_symbol) is None:
            raise ValueError('币种写法不对（应为 XXXUSDT）：%s' % part)
        if list_symbol not in result:
            result.append(list_symbol)
    return result


def _parse_bool(text):
    low = str(text).strip().lower()
    if low in _TRUE:
        return True
    if low in _FALSE:
        return False
    raise ValueError('应为 true 或 false：%s' % text)


def _parse_choice(choices):
    def parse(text):
        if text not in choices:
            raise ValueError('应为 %s 之一：%s' % ('/'.join(choices), text))
        return text
    return parse


def _parse_capital(text):
    return None if str(text).strip().lower() in ('null', 'none') else float(text)


def _parse_date(text):
    if not isinstance(text, str) or not re.match(r'^\d{4}-\d{2}-\d{2}$', text):
        raise ValueError('日期应为 YYYY-MM-DD：%r' % (text,))
    datetime.strptime(text, '%Y-%m-%d')
    return text


# `set` 能改的键 -> 解析函数。只检查类型；取值是否合理由引擎的读取器判断（方便做反向测试）。
OVERRIDE_PARSERS = {
    'gate': _parse_choice(('running', 'stopped')),
    'model': _parse_choice(('m1', 'm2')),
    'trade_notional_usdt': float,
    'capital_usdt': _parse_capital,
    'timeframe_short': str,
    'timeframe_long': str,
    'max_symbols': int,
    'leverage_cap': float,
    'long_program': _parse_bool,
    'symbols': _parse_symbols,
    'list_valid': _parse_bool,
    'business_date': _parse_date,
}
_SETTINGS_OVERRIDE_KEYS = ('gate', 'model', 'trade_notional_usdt', 'capital_usdt', 'timeframe_short',
                           'timeframe_long', 'max_symbols', 'leverage_cap', 'long_program')


# ---------------------------------------------------------------- 覆盖文件

@contextmanager
def _control_lock(paths):
    """对 control 目录加排他锁：覆盖文件的「读-改-写」和指令序号的分配不会互相踩。"""
    os.makedirs(paths['control'], exist_ok=True)
    fd = os.open(paths['control'], os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _load_overrides(paths):
    """返回 {'values': {...}, 'engine_boot_id': str|None}；文件不在或坏了就当作空的。"""
    raw = _read_json(paths['stub_overrides']) or {}
    values = raw.get('values')
    boot_id = raw.get('engine_boot_id')
    return {'values': dict(values) if isinstance(values, dict) else {},
            'engine_boot_id': boot_id if isinstance(boot_id, str) else None}


def _save_overrides(paths, overrides, now_ms):
    atomic_write_json(paths['stub_overrides'], {'written_ms': now_ms, 'values': overrides['values'],
                                                'engine_boot_id': overrides['engine_boot_id']})


_REMOVE = object()      # update_overrides 里表示「删掉这项覆盖」


def update_overrides(bridge_dir, changes, now_ms=None):
    """把 changes（{键: 值}，值为 _REMOVE 表示删掉这项覆盖）合并进覆盖文件，返回合并后的全部覆盖项。"""
    paths = bridge_layout(bridge_dir)
    with _control_lock(paths):
        overrides = _load_overrides(paths)
        for key, value in changes.items():
            if value is _REMOVE:
                overrides['values'].pop(key, None)
            else:
                overrides['values'][key] = value
        _save_overrides(paths, overrides, (now_ms or _real_now_ms)())
        return dict(overrides['values'])


def parse_assignments(items):
    """['gate=running', 'symbols=A,B', 'business_date='] -> {键: 值}；'键=' 表示删掉这项覆盖。出错抛 ValueError。"""
    changes = {}
    for item in items:
        key, sep, text = item.partition('=')
        key = key.strip()
        if not sep or key not in OVERRIDE_PARSERS:
            raise ValueError('不认识的设置项：%s（可用：%s）' % (item, ', '.join(OVERRIDE_PARSERS)))
        if text.strip() == '':
            changes[key] = _REMOVE
            continue
        try:
            changes[key] = OVERRIDE_PARSERS[key](text.strip())
        except (ValueError, TypeError) as exc:
            raise ValueError('%s 的值不对：%s' % (key, exc))
    return changes


# ---------------------------------------------------------------- 选币服务名单

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):      # 不跟随跳转：只允许访问这一个地址
        return None


def fetch_live_list():
    """GET 本机选币服务的名单接口（只此一个地址、只用 GET、10 秒超时、不走代理、不跟随跳转）。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    request = urllib.request.Request(LIVE_LIST_URL, method='GET')
    with opener.open(request, timeout=LIVE_LIST_TIMEOUT_S) as response:
        return json.loads(response.read(8 * 1024 * 1024).decode('utf-8'))


def map_live_list(response, limit=None):
    """把名单接口的返回转成 watchlist.json 的内容（不含 written_ms）。字段缺失或不合格时抛 ValueError。

    onlycoin[] -> members（symbol、first_selected_at -> 毫秒、direction、total_score -> score）；
    顶层 valid、valid_until_utc -> 毫秒、business_date。
    """
    if not isinstance(response, dict) or not isinstance(response.get('onlycoin'), list):
        raise ValueError('返回里没有 onlycoin 列表')
    if not isinstance(response.get('valid'), bool):
        raise ValueError('返回里没有 valid')
    business_date = _parse_date(response.get('business_date'))
    valid_until_ms = _iso_to_ms(response.get('valid_until_utc'))
    members, seen = [], set()
    for item in response['onlycoin']:
        if not isinstance(item, dict):
            raise ValueError('成员不是对象')
        symbol, direction, score = item.get('symbol'), item.get('direction'), item.get('total_score')
        if to_ccxt_symbol(symbol) is None:
            raise ValueError('成员币种不合格：%r' % (symbol,))
        if not isinstance(direction, str):
            raise ValueError('成员缺 direction：%s' % symbol)
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
            raise ValueError('成员缺 total_score：%s' % symbol)
        first_selected_ms = _iso_to_ms(item.get('first_selected_at'))
        if symbol in seen:
            continue
        seen.add(symbol)
        members.append({'symbol': symbol, 'first_selected_ms': first_selected_ms,
                        'direction': direction, 'score': score})
    if limit is not None:
        # 只留引擎会最先处理的 N 个：首次入选早的在前，同一时间分数高的在前
        members.sort(key=lambda m: (m['first_selected_ms'], -m['score'], m['symbol']))
        members = members[:max(int(limit), 0)]
    valid = response['valid']
    reason = None if valid else 'upstream_%s' % (response.get('status') or 'invalid')
    return {'valid': valid, 'reason': reason, 'business_date': business_date,
            'valid_until_ms': valid_until_ms, 'members': members}


# ---------------------------------------------------------------- serve

class StubServer:
    """每调用一次 tick() 就重写一遍 settings.json 和 watchlist.json。"""

    def __init__(self, bridge_dir, gate='stopped', model='m1', notional=10.0, capital=None, tf_short='30m',
                 tf_long='2h', max_symbols=30, leverage_cap=10.0, symbols=None, from_live_list=False,
                 limit=None, list_refresh_s=60.0, now_ms=None, fetch=None, log=None):
        self.paths = bridge_layout(bridge_dir)
        self._now_ms = now_ms or _real_now_ms
        self._fetch = fetch or fetch_live_list
        self._log = log or (lambda text: print(text, flush=True))
        self.start_ms = self._now_ms()
        self.boot_id = 'stub-%d-%d' % (os.getpid(), self.start_ms)
        self._base = {'gate': gate, 'model': model, 'trade_notional_usdt': notional, 'capital_usdt': capital,
                      'timeframe_short': tf_short, 'timeframe_long': tf_long, 'max_symbols': max_symbols,
                      'leverage_cap': leverage_cap, 'long_program': False}
        self._symbols = list(symbols or [])
        self._from_live_list = bool(from_live_list)
        self._limit = limit
        self._list_refresh_ms = int(float(list_refresh_s) * 1000)
        self._first_selected = {}           # 币种 -> 首次入选时间（--symbols 模式）
        self._last_fetch_ms = None
        self._last_good = None              # 最近一次成功取到的名单
        self._last_values = None            # 上次写出的设置（不含写入时间和版本号）
        previous = _read_json(self.paths['settings']) or {}
        version = previous.get('settings_version')
        self._version = version if isinstance(version, int) and not isinstance(version, bool) else 0
        self._last_notice = None

    def tick(self):
        """写一遍两个文件，返回 {'settings': …, 'watchlist': …}。"""
        now = self._now_ms()
        values = self._apply_overrides(now)
        settings = self._build_settings(values, now)
        watchlist = self._build_watchlist(values, now)
        atomic_write_json(self.paths['settings'], settings)
        atomic_write_json(self.paths['watchlist'], watchlist)
        notice = 'gate=%s model=%s members=%d list_valid=%s settings_version=%d' % (
            settings['gate'], settings['model'], len(watchlist['members']), watchlist['valid'],
            settings['settings_version'])
        if notice != self._last_notice:     # 只在有变化时打印
            self._log('[stub] ' + notice)
            self._last_notice = notice
        return {'settings': settings, 'watchlist': watchlist}

    def _apply_overrides(self, now):
        """读覆盖文件；发现引擎启动编号变了，就把开仓闸写回 stopped（直到下一次 set gate=running）。"""
        with _control_lock(self.paths):
            overrides = _load_overrides(self.paths)
            pointer = _read_json(self.paths['pointer']) or {}
            engine_boot_id = pointer.get('boot_id')
            if isinstance(engine_boot_id, str) and engine_boot_id != overrides['engine_boot_id']:
                overrides['engine_boot_id'] = engine_boot_id
                overrides['values']['gate'] = 'stopped'
                _save_overrides(self.paths, overrides, now)
                self._log('[stub] 引擎启动编号变为 %s：开仓闸置回 stopped，等待 set gate=running' % engine_boot_id)
            return overrides['values']

    def _build_settings(self, overrides, now):
        values = dict(self._base)
        for key in _SETTINGS_OVERRIDE_KEYS:
            if key in overrides:
                values[key] = overrides[key]
        values['live_confirm'] = False              # 替身内核永远不确认真实模式
        values['kernel_boot_id'] = self.boot_id
        if values != self._last_values:             # 有任何一项变化，版本号加一
            self._version += 1
            self._last_values = dict(values)
        settings = {'written_ms': now, 'settings_version': self._version}
        settings.update(values)
        return settings

    def _build_watchlist(self, overrides, now):
        symbols = overrides.get('symbols')
        if isinstance(symbols, list):
            content = self._static_list(symbols, now)
        elif self._from_live_list:
            content = self._live_list(now)
        else:
            content = self._static_list(self._symbols, now)
        content = dict(content)
        if overrides.get('list_valid') is False:
            content['valid'], content['reason'] = False, 'stub_override'
        if isinstance(overrides.get('business_date'), str):
            content['business_date'] = overrides['business_date']
        watchlist = {'written_ms': now}
        watchlist.update(content)
        return watchlist

    def _static_list(self, symbols, now):
        if self._limit is not None:
            symbols = symbols[:max(int(self._limit), 0)]
        members = []
        for symbol in symbols:
            if symbol not in self._first_selected:      # 首次入选时间 = 启动时间 + 出现的先后次序
                self._first_selected[symbol] = self.start_ms + len(self._first_selected)
            members.append({'symbol': symbol, 'first_selected_ms': self._first_selected[symbol],
                            'direction': 'LONG', 'score': 0})
        return {'valid': True, 'reason': None, 'business_date': _utc_date(now),
                'valid_until_ms': (now // DAY_MS + 1) * DAY_MS,       # 当天（UTC）结束
                'members': members}

    def _live_list(self, now):
        if self._last_fetch_ms is None or now - self._last_fetch_ms >= self._list_refresh_ms:
            self._last_fetch_ms = now
            try:
                self._last_good = map_live_list(self._fetch(), self._limit)
            except Exception as exc:        # 取不到或字段不对：继续写上一份好的名单，有效期不变
                self._log('[stub] 名单刷新失败（沿用上一份）：%s: %s' % (type(exc).__name__, exc))
        if self._last_good is None:
            return {'valid': False, 'reason': 'list_unavailable', 'business_date': _utc_date(now),
                    'valid_until_ms': 0, 'members': []}
        return self._last_good


def _cmd_serve(args):
    try:
        symbols = _parse_symbols(args.symbols) if args.symbols is not None else []
    except ValueError as exc:
        print('错误：%s' % exc, file=sys.stderr)
        return 2
    server = StubServer(args.bridge_dir, gate=args.gate, model=args.model, notional=args.notional,
                        capital=args.capital, tf_short=args.tf_short, tf_long=args.tf_long,
                        max_symbols=args.max_symbols, leverage_cap=args.leverage_cap, symbols=symbols,
                        from_live_list=args.from_live_list, limit=args.limit,
                        list_refresh_s=args.list_refresh)
    print('[stub] kernel_boot_id=%s bridge=%s' % (server.boot_id, server.paths['root']), flush=True)
    if args.once:
        try:
            server.tick()
        except Exception as exc:
            print('[stub] 写入失败：%s: %s' % (type(exc).__name__, exc), file=sys.stderr, flush=True)
            return 1
        return 0

    def _stop(signum, frame):
        raise KeyboardInterrupt
    previous_handler = None
    try:
        previous_handler = signal.signal(signal.SIGTERM, _stop)     # 收到 TERM 也正常收尾
    except ValueError:      # 不在主线程里
        pass
    try:
        while True:
            try:
                server.tick()
            except Exception as exc:    # 这一轮写不成就等下一轮；文件变旧后引擎自己会停止新开仓
                print('[stub] 本轮写入失败：%s: %s' % (type(exc).__name__, exc), file=sys.stderr, flush=True)
            time.sleep(max(args.interval, 0.2))
    except KeyboardInterrupt:
        print('[stub] 已停止', flush=True)
        return 0
    finally:
        if previous_handler is not None:
            signal.signal(signal.SIGTERM, previous_handler)


# ---------------------------------------------------------------- set

def _cmd_set(args):
    try:
        changes = parse_assignments(args.assignments)
    except ValueError as exc:
        print('错误：%s' % exc, file=sys.stderr)
        return 2
    values = update_overrides(args.bridge_dir, changes)
    print('[stub] 覆盖项现在是：%s' % json.dumps(values, ensure_ascii=False, sort_keys=True))
    return 0


# ---------------------------------------------------------------- command

def write_command(bridge_dir, kind, symbol=None, side=None, fraction=None, model=None, amount=None,
                  entry_price=None, ttl_s=60.0, operator='stub', now_ms=None):
    """写一条指令文件 control/commands/{序号:06d}-{op_id}.json，返回 (op_id, 路径)。"""
    paths = bridge_layout(bridge_dir)
    created_ms = (now_ms or _real_now_ms)()
    op_id = uuid.uuid4().hex
    command = {'op_id': op_id, 'kind': kind,
               'symbol': to_list_symbol(symbol) if symbol else None,
               'side': side, 'fraction': fraction, 'model': model, 'operator': operator,
               'created_ms': created_ms, 'expires_ms': created_ms + int(float(ttl_s) * 1000)}
    if kind == 'dry_inject_position':
        command['amount'] = amount
        command['entry_price'] = entry_price
    with _control_lock(paths):          # 序号 = 已有指令（含已归档的）的最大序号 + 1
        seq = 0
        for directory in (paths['commands'], paths['commands_done']):
            try:
                names = os.listdir(directory)
            except OSError:
                continue
            for name in names:
                head = name.split('-', 1)[0]
                if name.endswith('.json') and head.isdigit():
                    seq = max(seq, int(head))
        path = os.path.join(paths['commands'], '%06d-%s.json' % (seq + 1, op_id))
        atomic_write_json(path, command)
    return op_id, path


def wait_for_ack(bridge_dir, op_id, timeout_s, poll_s=0.2):
    """等回执文件出现；超时返回 None。"""
    path = os.path.join(bridge_layout(bridge_dir)['acks'], op_id + '.json')
    deadline = time.monotonic() + float(timeout_s)
    while True:
        ack = _read_json(path)
        if ack is not None:
            return ack
        if time.monotonic() >= deadline:
            return None
        time.sleep(poll_s)


def _cmd_command(args):
    op_id, path = write_command(args.bridge_dir, args.kind, symbol=args.symbol, side=args.side,
                                fraction=args.fraction, model=args.model, amount=args.amount,
                                entry_price=args.entry_price, ttl_s=args.ttl)
    print('[stub] 指令已写入：op_id=%s 文件=%s' % (op_id, path), flush=True)
    if args.wait is None:
        return 0
    ack = wait_for_ack(args.bridge_dir, op_id, args.wait)
    if ack is None:
        print('[stub] 等了 %s 秒没有回执' % args.wait, file=sys.stderr)
        return 3
    print(json.dumps(ack, ensure_ascii=False, indent=2, sort_keys=True))
    if ack.get('status') != 'ok':
        return 1
    if args.kind == 'switch_model' and args.model:
        # 引擎切换成功后，设置里的模型跟着改（真正的内核也会这样做）
        update_overrides(args.bridge_dir, {'model': args.model})
        print('[stub] 覆盖项 model=%s' % args.model)
    return 0


# ---------------------------------------------------------------- 入口

def build_parser():
    parser = argparse.ArgumentParser(prog='python -m bit.multi.tools.control_stub',
                                     description='P2 替身内核：写桥接目录里的设置、名单和指令（不下单，不读 .env）')
    sub = parser.add_subparsers(dest='sub', required=True)

    serve = sub.add_parser('serve', help='定时重写 settings.json 和 watchlist.json')
    serve.add_argument('--bridge-dir', required=True)
    serve.add_argument('--gate', choices=('stopped', 'running'), default='stopped')
    serve.add_argument('--model', choices=('m1', 'm2'), default='m1')
    serve.add_argument('--notional', type=float, default=10.0)
    serve.add_argument('--capital', type=float, default=None)
    serve.add_argument('--tf-short', default='30m')
    serve.add_argument('--tf-long', default='2h')
    serve.add_argument('--max-symbols', type=int, default=30)
    serve.add_argument('--leverage-cap', type=float, default=10.0)
    source = serve.add_mutually_exclusive_group(required=True)
    source.add_argument('--symbols', help='固定名单，如 BTCUSDT,ETHUSDT')
    source.add_argument('--from-live-list', action='store_true', help='从本机选币服务取名单（只读 GET）')
    serve.add_argument('--limit', type=int, default=None, help='名单最多保留几个币')
    serve.add_argument('--interval', type=float, default=10.0, help='重写间隔（秒）')
    serve.add_argument('--list-refresh', type=float, default=60.0, help='向选币服务取名单的最小间隔（秒）')
    serve.add_argument('--once', action='store_true', help='只写一次就退出')
    serve.set_defaults(func=_cmd_serve)

    set_parser = sub.add_parser('set', help='改设置或名单；serve 在下一次重写时生效')
    set_parser.add_argument('--bridge-dir', required=True)
    set_parser.add_argument('assignments', nargs='+', metavar='key=value',
                            help='可用的键：%s；「键=」表示取消这项覆盖' % ', '.join(OVERRIDE_PARSERS))
    set_parser.set_defaults(func=_cmd_set)

    command = sub.add_parser('command', help='写一条指令文件')
    command.add_argument('--bridge-dir', required=True)
    command.add_argument('kind', choices=COMMAND_KINDS)
    command.add_argument('--symbol')
    command.add_argument('--side', choices=('long', 'short'))
    command.add_argument('--fraction', type=float)
    command.add_argument('--model', choices=('m1', 'm2'))
    command.add_argument('--amount', type=float)
    command.add_argument('--entry-price', type=float)
    command.add_argument('--ttl', type=float, default=60.0, help='指令有效期（秒）')
    command.add_argument('--wait', type=float, default=None, help='等回执的秒数；等到后打印回执')
    command.set_defaults(func=_cmd_command)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == '__main__':
    sys.exit(main())
