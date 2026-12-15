# -*- coding: utf-8 -*-
"""WP-21 只读账户检查工具（第二阶段约定 §3 T-1；负责人要求「四.5 交易所只读查询」）。

用法（在项目根目录下，用引擎的虚拟环境）::

    python -m bit.multi.tools.readonly_check --out <目录> [--bridge-dir DIR] [--notional N] \\
        --i-understand-this-sends-signed-get-requests

- 不带最后那个开关：只打印将要读取的接口清单和输出位置，退出码 2；不建交易所客户端、不读 .env、不写任何文件。
- 带开关：用与引擎同一个客户端工厂（exchange_pool._default_client_factory(with_keys=True)，密钥来自 bit/config
  载入的 .env）建客户端，随后在它的 fetch 上装 GET-only 挡板：方法不是 GET 的请求一律在发出之前抛 WriteBlocked、
  不会发出去；所有请求只记「方法 + 路径」（不记查询串、请求参数、请求头、客户端选项），写进输出。
- 读取（全部 GET）：服务器时间、API Key 权限、持仓模式、联合保证金、账户配置、账户（V2）、持仓风险（V2）、普通挂单、
  条件单、手续费率（BTCUSDT）、近 24 小时资金流水（分页最多 3 次）、合约规则、最新价；本地只读：桥接目录下的
  control/settings.json、control/watchlist.json、engine_current.json，引擎账本（mode=ro + query_only，只读 position 表）。
- 判定：每项 PASS / WARN / FAIL / INFO，写进输出；退出码 0 = 没有 FAIL，1 = 有 FAIL，2 = 用法错误，
  3 = 挡板拦下了非 GET（不应发生；拦下后不再发任何请求）。
- 输出：<目录>/readonly-check-<UTC>.json（0600）和同名 .txt 摘要；任何字段里都不含密钥和签名，错误文字先把密钥
  原值换成 ***、省略网址的查询串、再过 redact_text；标准输出最后一行是「请求 N 个，非 GET M 个」。

为做到「不带开关时不读 .env」：模块顶部只导入标准库和 bit.multi.redact（它只导入 re）；bit.multi.exchange_pool、
bit.config.*、bit.multi.control_reader、bit.multi.open_guard 等一律在「开关已确认」之后的函数里导入
（bit/config/__init__.py 会把项目 .env 载入进程环境）。main 的 client_factory、now_ms 两个参数只给离线测试：
传了 client_factory 时同样遵守——开关不在就直接退出，不导入这些模块、不调用工厂。

只读：不下单、不撤单、不改杠杆 / 保证金模式 / 持仓模式、不划转；不写桥接目录、不写账本。本工具由项目负责人
当时同意后带密钥运行（约定 §5.4 第 4、7 条）；开发与测试只用假密钥和桩，并在禁网环境里跑。
"""
import argparse
import json
import math
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone

from bit.multi.redact import redact_text

TOOL_VERSION = 1
SWITCH = '--i-understand-this-sends-signed-get-requests'
EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_BLOCKED = 0, 1, 2, 3

# 将要读取的交易所接口（ccxt 4.5.78 的隐式接口名，全部是 GET）与说明；顺序就是请求顺序
EXCHANGE_READS = (
    ('fapiPublicGetTime', '服务器时间（本机时差）'),
    ('sapiGetAccountApiRestrictions', 'API Key 权限（提现、绑定 IP、万向划转、现货杠杆交易）'),
    ('fapiPrivateGetPositionSideDual', '持仓模式（是否双向）'),
    ('fapiPrivateGetMultiAssetsMargin', '联合保证金'),
    ('fapiPrivateGetAccountConfig', '账户配置'),
    ('fapiPrivateV2GetAccount', '账户余额（V2）'),
    ('fapiPrivateV2GetPositionRisk', '持仓、各币杠杆与保证金模式（V2）'),
    ('fapiPrivateGetOpenOrders', '普通挂单'),
    ('fapiPrivateGetOpenAlgoOrders', '条件单'),
    ('fapiPrivateGetCommissionRate', '手续费率（BTCUSDT）'),
    ('fapiPrivateGetIncome', '近 24 小时资金流水（每页最多 1000 行，最多 3 页）'),
    ('fapiPublicGetExchangeInfo', '合约规则'),
    ('fapiPublicGetTickerPrice', '最新价'),
)
LOCAL_READS = ('<桥接目录>/control/settings.json', '<桥接目录>/control/watchlist.json',
               '<桥接目录>/engine_current.json', '引擎账本（真实账本 engine.sqlite；mode=ro + query_only，只读 position 表）')

TIME_SKEW_WARN_MS = 1000
INCOME_WINDOW_MS = 24 * 3600 * 1000
INCOME_PAGE_LIMIT = 1000
INCOME_MAX_PAGES = 3
TRADE_INCOME_TYPES = ('REALIZED_PNL', 'COMMISSION', 'FUNDING_FEE')    # 交易类流水；其余（TRANSFER 等）列出来提醒
COMMISSION_SYMBOL = 'BTCUSDT'
MAX_LISTED = 50                  # 每项最多列出多少条明细（总数照实写）
MAX_ERROR_TEXT = 300
LIVE_DB_FILE = 'engine.sqlite'   # 同 bit_multi_config.ENGINE_DB_LIVE（本模块顶部不导入 bit.config）
POINTER_FILE = 'engine_current.json'
STATUSES = ('FAIL', 'WARN', 'PASS', 'INFO')
_URL_QUERY = re.compile(r"""(https?://[^\s?'"<>]+)\?[^\s'"<>]*""")    # 错误文字里网址的查询串（请求参数）


class WriteBlocked(Exception):
    """GET-only 挡板拦下了一个不是 GET 的请求（请求没有发出去）。"""


def _clock(now_ms):
    if now_ms is None:
        return lambda: int(time.time() * 1000)
    if callable(now_ms):
        return lambda: int(now_ms())
    fixed = int(now_ms)
    return lambda: fixed


def _utc_stamp(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime('%Y%m%dT%H%M%SZ')


def _utc_text(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')


def _num(value):
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _flag(value):
    """交易所的布尔值：True/False，或文字 'true'/'false'；别的一律 None（不按 bool('false') 判）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ('true', 'false'):
        return value.strip().lower() == 'true'
    return None


def _fmt(value):
    if value is None:
        return '-'
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, float):
        return '%.10g' % value
    return str(value)


def _positive_number(text):
    try:
        value = float(text)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError('必须是正数，收到 %r' % (text,)) from None
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError('必须是正数，收到 %r' % (text,))
    return value


def build_parser():
    parser = argparse.ArgumentParser(
        prog='python -m bit.multi.tools.readonly_check', allow_abbrev=False,
        description='只读账户检查（WP-21）：只发带签名的 GET 请求，不下单、不撤单、不改任何设置。')
    parser.add_argument('--out', required=True, metavar='目录', help='输出目录（不存在就建，权限 0700）')
    parser.add_argument('--bridge-dir', default=None, metavar='DIR', help='桥接目录（缺省与引擎相同：<项目根>/data/bit_multi）')
    parser.add_argument('--notional', type=_positive_number, default=None, metavar='N',
                        help='预检用的全局单笔金额（USDT），覆盖 settings.json 的全局金额；单币种金额表照旧生效')
    parser.add_argument(SWITCH, dest='confirmed', action='store_true',
                        help='确认用 .env 里的密钥发带签名的 GET 请求（不带这个开关只打印清单）')
    return parser


def plan_lines(out_dir):
    lines = ['只读账户检查（WP-21）将要读取的交易所接口（全部 GET，带签名的用 .env 里的密钥）：']
    for index, (name, text) in enumerate(EXCHANGE_READS, 1):
        lines.append('  %2d. %s —— %s' % (index, name, text))
    lines.append('本地只读：' + '；'.join(LOCAL_READS))
    lines.append('输出位置：%s/readonly-check-<UTC 时间>.json（0600）和同名 .txt 摘要' % os.path.abspath(out_dir))
    lines.append('没有带 %s：什么都没做（没有建交易所客户端、没有读 .env、没有写文件），退出码 2。' % SWITCH)
    return lines


def main(argv=None, client_factory=None, now_ms=None):
    """入口。返回退出码（0 没有 FAIL；1 有 FAIL；2 用法错误；3 挡板拦下了非 GET）。"""
    parser = build_parser()
    try:
        args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    except SystemExit as exc:                           # argparse 的用法错误（退出码 2）与 -h（0）
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE
    if not args.confirmed:
        print('\n'.join(plan_lines(args.out)))
        return EXIT_USAGE
    return _Run(args, client_factory, _clock(now_ms)).run()


# ====================================================================== 开关已确认之后


class _Run:
    """一次检查。只有 run() 会导入可能载入 .env 的模块（开关已确认之后）。"""

    def __init__(self, args, client_factory, clock):
        self.args = args
        self.factory = client_factory
        self.now = clock
        self.calls = []              # [{'method', 'path', 'sent'}]：只有方法和路径
        self.errors = {}             # 接口名或本地读取 -> 打过码的错误文字
        self.checks = []
        self.facts = {}
        self.blocked = False
        self._secrets = ()

    # ---------------------------------------------------------------- 打码
    def clean(self, text):
        """错误文字：先把密钥原值换成 ***，再把网址的查询串整段省略（查询串就是请求参数，含签名；E1-S-5），
        最后过 redact_text（签名、密钥类查询参数、API Key 请求头），截 300 字。"""
        try:
            value = str(text)
        except Exception:
            value = '<无法转成文字>'
        for secret in self._secrets:
            value = value.replace(secret, '***')
        value = _URL_QUERY.sub(r'\1?<查询串已省略>', value)
        return redact_text(value)[:MAX_ERROR_TEXT]

    def scrub(self, text):
        """输出前的最后一道（不应改动任何东西）：密钥原值与签名一律换成 ***。"""
        for secret in self._secrets:
            text = text.replace(secret, '***')
        return redact_text(text)

    def error_text(self, exc):
        return '%s: %s' % (type(exc).__name__, self.clean(exc))

    def why(self, name):
        """某个读取为什么没有结果：有错误就给打码后的错误；挡板拦下非 GET 之后的读取说明没有再发。"""
        if name in self.errors:
            return self.errors[name]
        return '挡板拦下非 GET 后没有再发请求' if self.blocked else '没有读到'

    # ---------------------------------------------------------------- 检查项
    def add(self, check_id, name, status, detail, items=None):
        entry = {'id': check_id, 'name': name, 'status': status, 'detail': detail}
        if items is not None:
            entry['count'] = len(items)
            entry['items'] = items[:MAX_LISTED]
        self.checks.append(entry)

    # ---------------------------------------------------------------- 客户端与挡板
    def make_client(self):
        if self.factory is None:
            from bit.multi import exchange_pool        # 开关已确认之后才导入（会经 bit.config 载入 .env）
            client = exchange_pool._default_client_factory(with_keys=True)
        else:
            client = self.factory(with_keys=True)
        self._secrets = tuple(value for value in (getattr(client, 'apiKey', None), getattr(client, 'secret', None))
                              if isinstance(value, str) and len(value) >= 4)
        original = client.fetch
        calls = self.calls

        def guarded(url, method='GET', headers=None, body=None):
            verb = str(method or 'GET').upper()
            path = str(url).split('?', 1)[0]               # 只记路径：查询串里有签名
            calls.append({'method': verb, 'path': path, 'sent': verb == 'GET'})
            if verb != 'GET':
                raise WriteBlocked('blocked non-GET %s %s' % (verb, path))
            return original(url, method, headers, body)

        client.fetch = guarded
        return client

    def call(self, client, name, params=None):
        """调用一个隐式 GET 接口。出错返回 None 并记打码后的错误；挡板拦下非 GET 时 WriteBlocked 原样上抛。"""
        try:
            func = getattr(client, name)
        except AttributeError:
            self.errors[name] = 'ccxt 里没有这个隐式接口'
            return None
        try:
            return func(dict(params or {}))
        except WriteBlocked:
            raise
        except Exception as exc:
            self.errors[name] = self.error_text(exc)
            return None

    # ---------------------------------------------------------------- 本地只读
    def read_json(self, label, path):
        try:
            with open(path, 'r', encoding='utf-8') as handle:
                return json.load(handle)
        except FileNotFoundError:
            self.errors[label] = '文件不存在：%s' % path
        except Exception as exc:
            self.errors[label] = self.error_text(exc)
        return None

    def local_settings(self, path, to_ccxt_symbol):
        raw = self.read_json('settings.json', path)
        out = {'readable': isinstance(raw, dict), 'global_notional': None, 'by_symbol': {},
               'expected_leverage_max': None, 'expected_margin_mode': None, 'expected_multi_assets': None,
               'problems': []}
        if not isinstance(raw, dict):
            if raw is not None:
                out['problems'].append('settings.json 不是对象')
            return out
        value = raw.get('trade_notional_usdt')
        if _num(value) is not None and _num(value) > 0:
            out['global_notional'] = _num(value)
        table = raw.get('trade_notional_by_symbol', {})
        if isinstance(table, dict):
            for key, amount in table.items():
                symbol = to_ccxt_symbol(key) if isinstance(key, str) else None
                if symbol is None or _num(amount) is None or _num(amount) <= 0:
                    out['problems'].append('单币种金额表里 %r 不合格，未采用' % (key,))
                    continue
                out['by_symbol'][symbol] = _num(amount)
        else:
            out['problems'].append('trade_notional_by_symbol 不是对象，未采用')
        lev = raw.get('expected_leverage_max')
        if isinstance(lev, int) and not isinstance(lev, bool) and 1 <= lev <= 125:
            out['expected_leverage_max'] = lev
        elif lev is not None:
            out['problems'].append('expected_leverage_max 不合格，按未设处理')
        margin = raw.get('expected_margin_mode')
        if margin in ('cross', 'isolated'):
            out['expected_margin_mode'] = margin
        elif margin is not None:
            out['problems'].append('expected_margin_mode 不合格，按未设处理')
        multi = raw.get('expected_multi_assets')
        if isinstance(multi, bool):
            out['expected_multi_assets'] = multi
        elif multi is not None:
            out['problems'].append('expected_multi_assets 不合格，按未设处理')
        return out

    def local_watchlist(self, path):
        raw = self.read_json('watchlist.json', path)
        members = []
        if isinstance(raw, dict) and isinstance(raw.get('members'), list):
            for item in raw['members']:
                symbol = item.get('symbol') if isinstance(item, dict) else None
                if isinstance(symbol, str) and symbol and symbol not in members:
                    members.append(symbol)
        info = {'readable': isinstance(raw, dict), 'members': len(members)}
        if isinstance(raw, dict):
            info.update(valid=raw.get('valid'), business_date=raw.get('business_date'))
        return members, info

    def local_ledger(self, bridge_dir, pointer):
        """真实账本的持仓行。交易所是真实的，所以总是对照真实账本 engine.sqlite（指向文件是演练时也一样）。
        返回 (持仓行列表或 None = 读不了, 说明)。账本文件不存在 = 引擎还没有任何真实持仓记录，按空表对照。"""
        mode = pointer.get('mode') if isinstance(pointer, dict) else None
        path = os.path.join(bridge_dir, LIVE_DB_FILE)
        info = {'path': path, 'pointer_mode': mode,
                'pointer_db_file': pointer.get('db_file') if isinstance(pointer, dict) else None}
        if mode != 'live':
            info['note'] = '引擎指向文件不是真实模式（%s）：交易所持仓按真实账本 %s 对照' % (_fmt(mode), LIVE_DB_FILE)
        if not os.path.isfile(path):
            info['exists'] = False
            info['note'] = (info.get('note', '') + '；' if info.get('note') else '') + \
                '真实账本不存在：按「引擎没有任何真实持仓记录」对照'
            return [], info
        info['exists'] = True
        try:
            uri = 'file:%s?mode=ro' % os.path.abspath(path)
            conn = sqlite3.connect(uri, uri=True, timeout=2, isolation_level=None)
            try:
                conn.execute('PRAGMA query_only = 1')
                rows = conn.execute('SELECT symbol, side, program, amount, stop_order_id FROM position').fetchall()
            finally:
                conn.close()
        except Exception as exc:
            self.errors['engine_ledger'] = self.error_text(exc)
            return None, info
        return [{'symbol': r[0], 'side': r[1], 'program': r[2], 'amount': r[3], 'stop_order_id': r[4]}
                for r in rows], info

    # ---------------------------------------------------------------- 主流程
    def run(self):
        args = self.args
        started = self.now()
        out_dir = os.path.abspath(args.out)
        try:
            os.makedirs(out_dir, mode=0o700, exist_ok=True)
        except OSError as exc:
            print('输出目录建不了：%s（%s）' % (out_dir, type(exc).__name__), file=sys.stderr)
            return EXIT_USAGE
        # 开关已确认：这之后才导入会间接载入 .env 的模块
        from bit.multi.control_reader import to_ccxt_symbol
        if args.bridge_dir:
            bridge_dir = os.path.abspath(args.bridge_dir)
        else:
            from bit.config import bit_multi_config
            bridge_dir = bit_multi_config.BRIDGE_DIR
        settings = self.local_settings(os.path.join(bridge_dir, 'control', 'settings.json'), to_ccxt_symbol)
        members, watchlist_info = self.local_watchlist(os.path.join(bridge_dir, 'control', 'watchlist.json'))
        pointer = self.read_json(POINTER_FILE, os.path.join(bridge_dir, POINTER_FILE))
        ledger_rows, ledger_info = self.local_ledger(bridge_dir, pointer)
        self.facts.update(bridge_dir=bridge_dir, watchlist=watchlist_info, ledger=ledger_info,
                          settings={k: v for k, v in settings.items() if k != 'by_symbol'},
                          settings_by_symbol_count=len(settings['by_symbol']))
        global_notional = args.notional if args.notional is not None else settings['global_notional']
        self.facts['notional_global_used'] = global_notional
        self.facts['notional_source'] = ('--notional' if args.notional is not None
                                         else 'settings.json' if settings['global_notional'] is not None else None)

        reads, client = {}, None
        try:
            client = self.make_client()
            try:
                import ccxt
                self.facts['ccxt_version'] = getattr(ccxt, '__version__', None)
            except Exception:
                self.facts['ccxt_version'] = None
            self.read_all(client, reads)
        except WriteBlocked:
            self.blocked = True
        except Exception as exc:
            self.errors['client'] = self.error_text(exc)

        try:
            self.judge(reads, settings, members, ledger_rows, ledger_info, global_notional, to_ccxt_symbol, client)
        except Exception as exc:                        # 判定本身出错：照样写出已有的结果，并按 FAIL 计
            self.errors['judge'] = self.error_text(exc)
            self.add('internal', '检查工具自身', 'FAIL', '判定过程出错：%s' % self.errors['judge'])
        return self.finish(out_dir, started)

    def read_all(self, client, reads):
        """按 EXCHANGE_READS 的顺序读；挡板拦下非 GET 时 WriteBlocked 上抛，之后不再发任何请求。"""
        t0 = self.now()
        reads['time'] = self.call(client, 'fapiPublicGetTime')
        t1 = self.now()
        reads['time_local'] = (t0, t1)
        reads['restrictions'] = self.call(client, 'sapiGetAccountApiRestrictions')
        reads['dual'] = self.call(client, 'fapiPrivateGetPositionSideDual')
        reads['multi'] = self.call(client, 'fapiPrivateGetMultiAssetsMargin')
        reads['account_config'] = self.call(client, 'fapiPrivateGetAccountConfig')
        reads['account'] = self.call(client, 'fapiPrivateV2GetAccount')
        reads['risk'] = self.call(client, 'fapiPrivateV2GetPositionRisk')
        reads['open_orders'] = self.call(client, 'fapiPrivateGetOpenOrders')
        reads['algo'] = self.call(client, 'fapiPrivateGetOpenAlgoOrders')
        reads['commission'] = self.call(client, 'fapiPrivateGetCommissionRate', {'symbol': COMMISSION_SYMBOL})
        now = self.now()
        start, rows, pages, complete = now - INCOME_WINDOW_MS, [], 0, False
        while pages < INCOME_MAX_PAGES:
            page = self.call(client, 'fapiPrivateGetIncome',
                             {'startTime': int(start), 'endTime': int(now), 'limit': INCOME_PAGE_LIMIT})
            pages += 1
            if not isinstance(page, list):
                rows = None if pages == 1 else rows
                break
            rows.extend(item for item in page if isinstance(item, dict))
            if len(page) < INCOME_PAGE_LIMIT:
                complete = True
                break
            times = [int(_num(item.get('time')) or 0) for item in page if isinstance(item, dict)]
            if not times or max(times) + 1 <= start:
                break
            start = max(times) + 1
        reads['income'] = rows
        reads['income_pages'] = pages
        reads['income_complete'] = complete
        reads['exchange_info'] = self.call(client, 'fapiPublicGetExchangeInfo')
        reads['prices'] = self.call(client, 'fapiPublicGetTickerPrice')

    # ---------------------------------------------------------------- 判定
    def judge(self, reads, settings, members, ledger_rows, ledger_info, global_notional, to_ccxt_symbol, client):
        def failed(name):
            return '读取失败：%s' % self.why(name)

        # 服务器时差
        server = reads.get('time')
        server_ms = _num(server.get('serverTime')) if isinstance(server, dict) else None
        if server_ms is None:
            self.add('time_skew', '服务器时差', 'WARN', failed('fapiPublicGetTime'))
        else:
            t0, t1 = reads['time_local']
            skew = int(round(server_ms - (t0 + t1) / 2))
            self.facts['server_time_skew_ms'] = skew
            self.facts['server_rtt_ms'] = int(t1 - t0)
            status = 'WARN' if abs(skew) > TIME_SKEW_WARN_MS else 'PASS'
            self.add('time_skew', '服务器时差', status,
                     '本机比交易所%s %d 毫秒（阈值 %d）' % ('慢' if skew > 0 else '快', abs(skew), TIME_SKEW_WARN_MS))

        # API Key 权限
        restrictions = reads.get('restrictions')
        if isinstance(restrictions, dict):
            self.facts['api_restrictions'] = {key: restrictions.get(key) for key in (
                'ipRestrict', 'createTime', 'enableReading', 'enableFutures', 'enableWithdrawals',
                'enableInternalTransfer', 'permitsUniversalTransfer', 'enableMargin', 'enableSpotAndMarginTrading',
                'enableVanillaOptions', 'enablePortfolioMarginTrading', 'enableFixApiTrade', 'enableFixReadOnly')}
        rule_rows = (
            ('withdrawals', '提现权限关闭', 'enableWithdrawals', 'FAIL', True),
            ('ip_restrict', '绑定 IP', 'ipRestrict', 'WARN', False),
            ('universal_transfer', '万向划转权限关闭', 'permitsUniversalTransfer', 'WARN', True),
            ('spot_margin_trading', '现货杠杆交易权限关闭', 'enableSpotAndMarginTrading', 'WARN', True),
        )
        for check_id, name, key, bad_status, bad_when in rule_rows:
            value = _flag(restrictions.get(key)) if isinstance(restrictions, dict) else None
            if value is None:
                detail = failed('sapiGetAccountApiRestrictions') if not isinstance(restrictions, dict) \
                    else '%s 取值认不出：%s' % (key, _fmt(restrictions.get(key)))
                self.add(check_id, name, bad_status, detail)
            else:
                self.add(check_id, name, bad_status if value == bad_when else 'PASS', '%s=%s' % (key, _fmt(value)))

        # 持仓模式
        dual = reads.get('dual')
        value = _flag(dual.get('dualSidePosition')) if isinstance(dual, dict) else None
        if value is None:
            self.add('position_mode', '持仓模式双向', 'FAIL',
                     failed('fapiPrivateGetPositionSideDual') if not isinstance(dual, dict) else '取值认不出')
        else:
            self.add('position_mode', '持仓模式双向', 'PASS' if value else 'FAIL', 'dualSidePosition=%s' % _fmt(value))

        # 联合保证金
        multi = reads.get('multi')
        multi_value = _flag(multi.get('multiAssetsMargin')) if isinstance(multi, dict) else None
        expected_multi = settings['expected_multi_assets']
        self.facts['multi_assets_margin'] = multi_value
        if multi_value is None:
            detail = failed('fapiPrivateGetMultiAssetsMargin') if not isinstance(multi, dict) else '取值认不出'
            self.add('multi_assets', '联合保证金', 'FAIL' if expected_multi is not None else 'INFO',
                     detail + '；期望值 %s' % _fmt(expected_multi))
        elif expected_multi is not None and multi_value != expected_multi:
            self.add('multi_assets', '联合保证金', 'FAIL', 'multiAssetsMargin=%s，与 settings.json 的期望值 %s 不一致'
                     % (_fmt(multi_value), _fmt(expected_multi)))
        else:
            self.add('multi_assets', '联合保证金', 'INFO', 'multiAssetsMargin=%s（期望值 %s）'
                     % (_fmt(multi_value), '未设' if expected_multi is None else _fmt(expected_multi)))

        # 账户配置、账户余额、手续费率（只记录）
        config = reads.get('account_config')
        if isinstance(config, dict):
            self.facts['account_config'] = {key: config.get(key) for key in (
                'feeTier', 'canTrade', 'canDeposit', 'canWithdraw', 'dualSidePosition', 'multiAssetsMargin',
                'tradeGroupId')}
        account = reads.get('account')
        if isinstance(account, dict):
            summary = {key: account.get(key) for key in (
                'feeTier', 'canTrade', 'totalWalletBalance', 'totalUnrealizedProfit', 'totalMarginBalance',
                'availableBalance', 'maxWithdrawAmount', 'totalInitialMargin', 'totalMaintMargin',
                'totalPositionInitialMargin', 'totalOpenOrderInitialMargin', 'totalCrossWalletBalance')}
            assets = [{key: item.get(key) for key in ('asset', 'walletBalance', 'marginBalance', 'availableBalance')}
                      for item in (account.get('assets') or []) if isinstance(item, dict)
                      and _num(item.get('walletBalance')) not in (None, 0.0)]
            self.facts['account'] = summary
            self.facts['assets_nonzero'] = assets
            self.add('account', '账户余额', 'INFO', '钱包余额 %s，可用 %s，未实现盈亏 %s（USDT 口径，交易所原值）' % (
                _fmt(summary.get('totalWalletBalance')), _fmt(summary.get('availableBalance')),
                _fmt(summary.get('totalUnrealizedProfit'))))
        else:
            self.add('account', '账户余额', 'INFO', failed('fapiPrivateV2GetAccount'))
        commission = reads.get('commission')
        if isinstance(commission, dict):
            self.facts['commission_rate'] = {'symbol': COMMISSION_SYMBOL, 'maker': commission.get('makerCommissionRate'),
                                             'taker': commission.get('takerCommissionRate')}
            self.add('commission', '手续费率（%s）' % COMMISSION_SYMBOL, 'INFO', 'maker %s，taker %s' % (
                _fmt(commission.get('makerCommissionRate')), _fmt(commission.get('takerCommissionRate'))))
        else:
            self.add('commission', '手续费率（%s）' % COMMISSION_SYMBOL, 'INFO', failed('fapiPrivateGetCommissionRate'))

        # 各币杠杆与保证金模式（名单成员）
        risk = reads.get('risk')
        config_of = {}
        exchange_positions = {}
        if isinstance(risk, list):
            for row in risk:
                if not isinstance(row, dict) or not isinstance(row.get('symbol'), str):
                    continue
                market_id = row['symbol']
                lev = _num(row.get('leverage'))
                margin = row.get('marginType')
                config_of[market_id] = (int(lev) if lev is not None else None,
                                        margin.lower() if isinstance(margin, str) else None)
                amount = _num(row.get('positionAmt'))
                if amount in (None, 0.0):
                    continue
                side = str(row.get('positionSide') or '').upper()
                side = side.lower() if side in ('LONG', 'SHORT') else ('long' if amount > 0 else 'short')
                symbol = to_ccxt_symbol(market_id) or market_id
                key = (symbol, side)
                entry = exchange_positions.setdefault(key, {'symbol': symbol, 'side': side, 'contracts': 0.0,
                                                             'market_id': market_id})
                entry['contracts'] += abs(amount)
        self.judge_member_config(risk, config_of, members, settings)

        # 名单成员 × 本币生效金额：按外包层第 ⑤ 项同一套规则预检
        self.judge_rules(reads, members, settings, global_notional, to_ccxt_symbol, client)

        # 交易所持仓与引擎账本持仓
        self.judge_positions(risk, exchange_positions, ledger_rows, ledger_info)

        # 普通挂单
        orders = reads.get('open_orders')
        if not isinstance(orders, list):
            self.add('open_orders', '普通挂单为 0', 'FAIL', failed('fapiPrivateGetOpenOrders'))
        else:
            rows = [{key: item.get(key) for key in ('symbol', 'orderId', 'clientOrderId', 'type', 'side',
                                                     'positionSide', 'origQty', 'price', 'stopPrice', 'reduceOnly',
                                                     'closePosition', 'status', 'time')}
                    for item in orders if isinstance(item, dict)]
            self.add('open_orders', '普通挂单为 0', 'FAIL' if rows else 'PASS',
                     '交易所有 %d 张普通挂单' % len(rows) if rows else '没有普通挂单', rows if rows else None)

        # 条件单与引擎账本的止损单号
        self.judge_algo(reads.get('algo'), ledger_rows, exchange_positions if isinstance(risk, list) else None)

        # 近 24 小时资金流水
        self.judge_income(reads)

    def judge_member_config(self, risk, config_of, members, settings):
        lev_max, margin_expect = settings['expected_leverage_max'], settings['expected_margin_mode']
        expected_text = '期望杠杆上限 %s，期望保证金模式 %s' % (
            '未设' if lev_max is None else lev_max, '未设' if margin_expect is None else margin_expect)
        if not isinstance(risk, list):
            status = 'WARN' if (lev_max is not None or margin_expect is not None) else 'INFO'
            self.add('member_config', '名单成员的杠杆与保证金模式', status,
                     '读取失败：%s；%s' % (self.why('fapiPrivateV2GetPositionRisk'), expected_text))
            return
        lev_dist, margin_dist, mismatched = {}, {}, []
        for market_id in members:
            lev, margin = config_of.get(market_id, (None, None))
            lev_dist[_fmt(lev)] = lev_dist.get(_fmt(lev), 0) + 1
            margin_dist[_fmt(margin)] = margin_dist.get(_fmt(margin), 0) + 1
            bad = []
            if lev_max is not None and (lev is None or lev > lev_max):
                bad.append('leverage')
            if margin_expect is not None and (margin is None or margin != margin_expect):
                bad.append('margin_mode')
            if bad:
                mismatched.append({'symbol': market_id, 'leverage': lev, 'margin_mode': margin, 'mismatch': bad})
        self.facts['member_leverage_distribution'] = lev_dist
        self.facts['member_margin_mode_distribution'] = margin_dist
        detail = '名单 %d 个币；杠杆分布 %s；保证金模式分布 %s；%s' % (
            len(members), json.dumps(lev_dist, ensure_ascii=False, sort_keys=True),
            json.dumps(margin_dist, ensure_ascii=False, sort_keys=True), expected_text)
        if mismatched:
            self.add('member_config', '名单成员的杠杆与保证金模式', 'WARN',
                     detail + '；与期望值不符 %d 个' % len(mismatched), mismatched)
        else:
            self.add('member_config', '名单成员的杠杆与保证金模式', 'INFO', detail)

    def judge_rules(self, reads, members, settings, global_notional, to_ccxt_symbol, client):
        name = '名单成员按交易所下单规则预检（外包层第 ⑤ 项同一套规则）'
        info, prices = reads.get('exchange_info'), reads.get('prices')
        if global_notional is None and not settings['by_symbol']:
            self.add('rule_precheck', name, 'INFO', '没有可用的单笔金额（settings.json 读不到全局金额，也没有给 --notional），'
                                                    '未预检；关键参数不填缺省值')
            return
        if client is None or not isinstance(info, dict) or not isinstance(prices, list):
            self.add('rule_precheck', name, 'INFO', '未预检：合约规则或最新价读取失败（合约规则：%s；最新价：%s）' % (
                '已读到' if isinstance(info, dict) else self.why('fapiPublicGetExchangeInfo'),
                '已读到' if isinstance(prices, list) else self.why('fapiPublicGetTickerPrice')))
            return
        from bit.multi.open_guard import OpenGuard      # 外包层第 ⑤ 项（只读的静态方法；导入它不载入 .env）
        markets, parse_failed = [], 0
        for row in info.get('symbols') or []:
            if not isinstance(row, dict):
                continue
            try:
                markets.append(client.parse_market(row))
            except Exception:
                parse_failed += 1
        try:
            client.set_markets(markets)
        except Exception as exc:
            self.add('rule_precheck', name, 'INFO', '未预检：合约规则装不进 ccxt（%s）' % self.error_text(exc))
            return
        price_of = {}
        for item in prices:
            if isinstance(item, dict) and isinstance(item.get('symbol'), str):
                price_of[item['symbol']] = _num(item.get('price'))

        class _Shim:                                    # 外包层的规则检查只用 client.raw
            raw = client

        skipped, unchecked, passed = [], [], 0
        for market_id in members:
            symbol = to_ccxt_symbol(market_id)
            if symbol is None:
                unchecked.append({'symbol': market_id, 'why': '不是 USDT 合约代码'})
                continue
            notional = settings['by_symbol'].get(symbol, global_notional)
            price = price_of.get(market_id)
            if notional is None:
                unchecked.append({'symbol': market_id, 'why': '没有可用的单笔金额'})
                continue
            if price is None or price <= 0:
                unchecked.append({'symbol': market_id, 'why': '没有最新价', 'notional': notional})
                continue
            try:
                denial = OpenGuard._check_exchange_rule(symbol, notional, {'price': price, 'quantity': notional / price},
                                                        _Shim)
            except Exception as exc:
                unchecked.append({'symbol': market_id, 'why': self.error_text(exc), 'notional': notional})
                continue
            if denial is None:
                passed += 1
            else:
                skipped.append({'symbol': market_id, 'notional': notional, 'price': price, 'detail': denial[1]})
        self.facts['rule_precheck'] = {'passed': passed, 'skipped': len(skipped), 'unchecked': unchecked[:MAX_LISTED],
                                       'markets_parse_failed': parse_failed}
        self.add('rule_precheck', name, 'INFO', '名单 %d 个币：%d 个满足规则，%d 个会被跳过（exchange_rule），%d 个未判；'
                                                '全局金额 %s（%s），单币种表 %d 项' % (
                     len(members), passed, len(skipped), len(unchecked), _fmt(global_notional),
                     self.facts.get('notional_source') or '无', len(settings['by_symbol'])), skipped)

    def judge_positions(self, risk, exchange_positions, ledger_rows, ledger_info):
        name = '交易所持仓与引擎账本持仓逐一对照（同币同方向）'
        if not isinstance(risk, list):
            self.add('positions', name, 'FAIL', '交易所持仓读取失败：%s' % self.why('fapiPrivateV2GetPositionRisk'))
            return
        if ledger_rows is None:
            self.add('positions', name, 'FAIL', '引擎账本读不了：%s' % self.errors.get('engine_ledger', '-'))
            return
        ledger = {}
        for row in ledger_rows:
            symbol = str(row.get('symbol') or '')
            if symbol.endswith(':USDT'):
                symbol = symbol[:-len(':USDT')]
            side = str(row.get('side') or '').lower()
            entry = ledger.setdefault((symbol, side), {'symbol': symbol, 'side': side, 'amount': 0.0, 'programs': []})
            entry['amount'] += abs(_num(row.get('amount')) or 0.0)
            entry['programs'].append(row.get('program'))
        only_exchange = [dict(value, where='only_exchange') for key, value in sorted(exchange_positions.items())
                         if key not in ledger]
        only_ledger = [dict(value, where='only_ledger') for key, value in sorted(ledger.items())
                       if key not in exchange_positions]
        both = len(set(ledger) & set(exchange_positions))
        detail = '交易所 %d 笔、账本 %d 笔，同币同方向对上 %d 笔；只在交易所 %d 笔、只在账本 %d 笔（账本：%s）' % (
            len(exchange_positions), len(ledger), both, len(only_exchange), len(only_ledger),
            ledger_info.get('note') or ledger_info.get('path'))
        extra = only_exchange + only_ledger
        self.add('positions', name, 'FAIL' if extra else 'PASS', detail, extra if extra else None)

    def judge_algo(self, algo, ledger_rows, exchange_positions=None):
        """exchange_positions：交易所持仓 {(XXX/USDT, long|short): …}；持仓读不到时为 None（无法判断仓位是否仍在）。"""
        name = '条件单与引擎账本的止损单号对照'
        if algo is None:
            self.add('algo_orders', name, 'FAIL', '条件单读取失败：%s' % self.why('fapiPrivateGetOpenAlgoOrders'))
            return
        shape = type(algo).__name__
        if isinstance(algo, dict):                       # 与引擎 read_open_algo_orders 同一口径（先 orders 后 data）
            lists = [algo.get(key) for key in ('orders', 'data') if isinstance(algo.get(key), list)]
            algo = next((value for value in lists if value), lists[0] if lists else None)
        if not isinstance(algo, list):
            # R-26 ② / T-V-4：既不是列表、也不是带列表 orders/data 的字典 → 看不到不等于正常，与持仓、普通挂单一致判 FAIL
            self.add('algo_orders', name, 'FAIL', '条件单读不到：条件单回答形状认不出（%s）' % shape)
            return
        rows = [row for row in algo if isinstance(row, dict)]
        if ledger_rows is None:
            self.add('algo_orders', name, 'FAIL', '引擎账本读不了：%s；交易所有 %d 张条件单' % (
                self.errors.get('engine_ledger', '-'), len(rows)))
            return
        stops = {}
        for row in ledger_rows:
            stop_id = row.get('stop_order_id')
            if stop_id not in (None, ''):
                stops[str(stop_id)] = {'symbol': row.get('symbol'), 'side': row.get('side'), 'program': row.get('program'),
                                       'stop_order_id': str(stop_id)}
        algo_ids = set()
        extra = []
        for row in rows:
            algo_id = row.get('algoId')
            algo_ids.add(str(algo_id))
            if str(algo_id) not in stops:
                extra.append(dict({key: row.get(key) for key in (
                    'symbol', 'algoId', 'clientAlgoId', 'algoType', 'orderType', 'side', 'positionSide', 'quantity',
                    'triggerPrice', 'reduceOnly', 'closePosition', 'algoStatus', 'createTime')}, where='only_exchange'))
        missing = []
        for key, value in sorted(stops.items()):
            if key in algo_ids:
                continue
            symbol = str(value.get('symbol') or '')
            if symbol.endswith(':USDT'):
                symbol = symbol[:-len(':USDT')]
            side = str(value.get('side') or '').lower()
            # 该仓在交易所是否仍有持仓（同币同方向）：True / False；交易所持仓读不到时 None
            held = None if exchange_positions is None else (symbol, side) in exchange_positions
            missing.append(dict(value, where='only_ledger', exchange_position=held))
        # T-V-1（第 1 轮修复，取 (a)）：交易所仍持有该仓而账本记的止损单号不在条件单里 → 该仓可能没有止损 → FAIL
        unprotected = [item for item in missing if item['exchange_position'] is True]
        detail = '交易所条件单 %d 张、账本止损单号 %d 个；条件单多出 %d 张，账本单号在条件单里找不到 %d 个' % (
            len(rows), len(stops), len(extra), len(missing))
        if unprotected:
            detail += '（其中 %d 个所在仓位交易所仍持有：该仓可能没有止损，或单号对应关系不符，请人工核对）' % len(unprotected)
        if extra or unprotected:
            self.add('algo_orders', name, 'FAIL', detail, extra + missing)
        elif missing:
            if exchange_positions is None:
                note = '（交易所持仓读不到，无法判断这些仓位是否仍在；请人工核对该仓有没有止损）'
            else:
                note = '（这些单号所在仓位交易所已没有持仓，见持仓对照一项；止损单可能已触发，请人工核对）'
            self.add('algo_orders', name, 'WARN', detail + note, missing)
        else:
            self.add('algo_orders', name, 'PASS', detail)

    def judge_income(self, reads):
        name = '近 24 小时资金流水里的非交易类型'
        rows = reads.get('income')
        if rows is None:
            self.add('income', name, 'WARN', '读取失败：%s' % self.why('fapiPrivateGetIncome'))
            return
        by_type = {}
        for item in rows:
            kind = str(item.get('incomeType') or '?')
            entry = by_type.setdefault(kind, {'type': kind, 'count': 0, 'sum': 0.0})
            entry['count'] += 1
            entry['sum'] += _num(item.get('income')) or 0.0
        for entry in by_type.values():
            entry['sum'] = round(entry['sum'], 8)
        self.facts['income_24h'] = {'rows': len(rows), 'pages': reads.get('income_pages'),
                                    'complete': reads.get('income_complete'),
                                    'by_type': sorted(by_type.values(), key=lambda e: e['type'])}
        others = sorted((entry for kind, entry in by_type.items() if kind not in TRADE_INCOME_TYPES),
                        key=lambda e: e['type'])
        tail = '' if reads.get('income_complete') else '（读满 %d 页，可能还有更多）' % INCOME_MAX_PAGES
        if others:
            self.add('income', name, 'WARN', '共 %d 行；非交易类型：%s%s' % (
                len(rows), '、'.join('%s %d 笔' % (e['type'], e['count']) for e in others), tail), others)
        else:
            self.add('income', name, 'PASS', '共 %d 行，没有非交易类型%s' % (len(rows), tail))

    # ---------------------------------------------------------------- 输出
    def finish(self, out_dir, started):
        counts = {status: sum(1 for c in self.checks if c['status'] == status) for status in STATUSES}
        non_get = sum(1 for c in self.calls if c['method'] != 'GET')
        code = EXIT_BLOCKED if (self.blocked or non_get) else EXIT_FAIL if counts['FAIL'] else EXIT_OK
        stamp = _utc_stamp(started)
        doc = {
            'tool': 'bit.multi.tools.readonly_check', 'version': TOOL_VERSION,
            'generated_utc': _utc_text(started), 'generated_ms': started,
            'checks': self.checks, 'summary': counts, 'facts': self.facts, 'errors': self.errors,
            'requests': self.calls, 'requests_total': len(self.calls), 'non_get_attempts': non_get,
            'blocked': self.blocked, 'exit_code': code,
        }
        json_path, txt_path = self._paths(out_dir, stamp)
        lines = ['只读账户检查（WP-21）%s，工具版本 %d' % (_utc_text(started), TOOL_VERSION),
                 '输出：%s' % json_path]
        for check in self.checks:
            lines.append('[%s] %s：%s' % (check['status'], check['name'], check['detail']))
            if check['status'] in ('FAIL', 'WARN') and check.get('items'):
                for item in check['items'][:10]:
                    lines.append('       - ' + json.dumps(item, ensure_ascii=False, sort_keys=True, default=str))
                if check.get('count', 0) > 10:
                    lines.append('       …共 %d 条，全部见 JSON 输出' % check['count'])
        if self.errors:
            lines.append('读取出错 %d 处（文字已打码）：' % len(self.errors))
            for key, text in sorted(self.errors.items()):
                lines.append('       - %s：%s' % (key, text))
        if self.blocked:
            lines.append('挡板拦下了非 GET 请求（没有发出去），之后没有再发任何请求：这不应发生，请把输出交给项目总开发师')
        lines.append('汇总：FAIL %d，WARN %d，PASS %d，INFO %d；退出码 %d' % (
            counts['FAIL'], counts['WARN'], counts['PASS'], counts['INFO'], code))
        lines.append('请求 %d 个，非 GET %d 个' % (len(self.calls), non_get))
        text = self.scrub('\n'.join(lines) + '\n')
        body = self.scrub(json.dumps(doc, ensure_ascii=False, indent=1, default=str) + '\n')
        self._write(json_path, body)
        self._write(txt_path, text)
        sys.stdout.write(text)
        sys.stdout.flush()
        return code

    @staticmethod
    def _paths(out_dir, stamp):
        base = os.path.join(out_dir, 'readonly-check-%s' % stamp)
        for n in range(0, 100):
            suffix = '' if n == 0 else '-%d' % n
            if not os.path.lexists(base + suffix + '.json') and not os.path.lexists(base + suffix + '.txt'):
                return base + suffix + '.json', base + suffix + '.txt'
        raise FileExistsError(base)

    @staticmethod
    def _write(path, text):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                fd = None
                handle.write(text)
        finally:
            if fd is not None:
                os.close(fd)


if __name__ == '__main__':
    sys.exit(main())
