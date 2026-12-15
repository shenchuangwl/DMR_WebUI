# -*- coding: utf-8 -*-
"""第二阶段 T 层：只读账户检查工具 bit/multi/tools/readonly_check.py 的离线测试（约定 §4.2 S2-T-60..62；
WP-21；§10 R-10 ⑦ / E1-S-5）。整份替换 E1 的占位文件。

只经 tests/offline/run_multi.py --only test_s2_readonly_check 运行（隔离树 isolated_p2：引擎副本、禁网、生产路径禁读、
子进程环境从零构造、没有任何密钥变量）。交易所只用「真实 ccxt.binance + 换掉传输层 fetch 的桩」：请求的拼装、签名、
错误映射都是真实 ccxt，桩按路径回固定 JSON，绝不联网。密钥一律是假的（fake-not-a-key）。

各类：
  S2RC60NoSwitch   S2-T-60 不带开关 → 退出码 2、工厂没被调用、不写文件；全新子进程里以 -m 运行（项目根放假 .env），
                   结束前 'bit.config' not in sys.modules。
                   说明（约定 v1.2 D-I-16）：P2 隔离树的 bit/config/__init__.py 是 run_multi.py 写的空文件，本来就不会
                   载入 .env，所以有分量的是「'bit.config' not in sys.modules」这一项，os.environ 那一项只是附带。
  S2RC61Offline    S2-T-61 假密钥 + 桩 fetch → 输出 0600、各判定正确、输出里没有假密钥与 signature= 原文、请求全是 GET；
                   错误文字里带完整网址和请求头时照样打码（E1-S-5：不把请求参数、请求头、客户端选项原样写进输出）。
                   第 1 轮修复补：test_06「止损单号只缺不多」三种情形（T-V-1）、test_07 账户级不合格分支（T-V-2）。
                   R-26 补做：test_08 条件单回答形状认不出 → FAIL「读不到」（T-V-4）。
  S2RC62Blocked    S2-T-62 任何非 GET 在发出前被拦（传输层一个非 GET 都没收到）、之后不再发请求、退出码 3。
"""
import argparse
import ast
import contextlib
import copy
import hashlib
import io
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import unittest
import urllib.parse

import p1_harness as H

H.assert_sandbox()

import ccxt  # noqa: E402

from bit.multi.tools import readonly_check as RC  # noqa: E402  模块顶部只导入标准库与 bit.multi.redact

FAKE_KEY = 'fake-not-a-key'
FAKE_SECRET = 'fake-secret-not-real-0123456789abcdef'
NOW = 1765584000000                      # 2025-12-13T00:00:00Z（注入时钟，固定）
UNREDACTED_SIGNATURE = re.compile(r'signature=(?!\*\*\*)', re.IGNORECASE)
SWITCH = '--i-understand-this-sends-signed-get-requests'


def exchange_info_row(base, min_notional='5', step='0.001'):
    """/fapi/v1/exchangeInfo 的一行（写法同 test_s2_guard.exchange_info_row）。"""
    return {
        'symbol': base + 'USDT', 'pair': base + 'USDT', 'contractType': 'PERPETUAL', 'deliveryDate': 4133404800000,
        'onboardDate': 1600000000000, 'status': 'TRADING', 'baseAsset': base, 'quoteAsset': 'USDT',
        'marginAsset': 'USDT', 'pricePrecision': 3, 'quantityPrecision': 3, 'baseAssetPrecision': 8,
        'quotePrecision': 8, 'underlyingType': 'COIN', 'underlyingSubType': [],
        'filters': [{'filterType': 'PRICE_FILTER', 'tickSize': '0.001', 'minPrice': '0.001', 'maxPrice': '1000000'},
                    {'filterType': 'LOT_SIZE', 'stepSize': step, 'minQty': step, 'maxQty': '1000000'},
                    {'filterType': 'MARKET_LOT_SIZE', 'stepSize': step, 'minQty': step, 'maxQty': '1000000'},
                    {'filterType': 'MIN_NOTIONAL', 'notional': min_notional}],
        'orderTypes': ['LIMIT', 'MARKET', 'STOP', 'STOP_MARKET', 'TAKE_PROFIT', 'TAKE_PROFIT_MARKET'],
        'timeInForce': ['GTC', 'IOC', 'FOK', 'GTX']}


def risk_row(market_id, side, amount, leverage='20', margin='cross'):
    return {'symbol': market_id, 'positionSide': side, 'positionAmt': str(amount), 'entryPrice': '100',
            'markPrice': '100', 'unRealizedProfit': '0', 'liquidationPrice': '0', 'leverage': leverage,
            'marginType': margin, 'isolatedMargin': '0', 'notional': '0', 'updateTime': NOW - 1000}


def problem_answers():
    """一套「有问题」的交易所回答（每个判定项都有确定的预期）。"""
    return {
        '/fapi/v1/time': {'serverTime': NOW + 300},
        '/sapi/v1/account/apiRestrictions': {
            'ipRestrict': False, 'createTime': 1700000000000, 'enableReading': True, 'enableFutures': True,
            'enableWithdrawals': False, 'enableInternalTransfer': False, 'permitsUniversalTransfer': True,
            'enableMargin': False, 'enableSpotAndMarginTrading': False, 'enableVanillaOptions': False},
        '/fapi/v1/positionSide/dual': {'dualSidePosition': True},
        '/fapi/v1/multiAssetsMargin': {'multiAssetsMargin': False},
        '/fapi/v1/accountConfig': {'feeTier': 0, 'canTrade': True, 'canDeposit': True, 'canWithdraw': True,
                                   'dualSidePosition': True, 'multiAssetsMargin': False, 'tradeGroupId': -1},
        '/fapi/v2/account': {'feeTier': 0, 'canTrade': True, 'totalWalletBalance': '66.0',
                             'totalUnrealizedProfit': '0.0', 'availableBalance': '60.0',
                             'assets': [{'asset': 'USDT', 'walletBalance': '66.0', 'marginBalance': '66.0',
                                         'availableBalance': '60.0'},
                                        {'asset': 'BNB', 'walletBalance': '0', 'marginBalance': '0',
                                         'availableBalance': '0'}]},
        '/fapi/v2/positionRisk': [
            risk_row('LTCUSDT', 'LONG', '0.5', leverage='20', margin='cross'),
            risk_row('LTCUSDT', 'SHORT', '0', leverage='20', margin='cross'),
            risk_row('UNIUSDT', 'LONG', '0', leverage='10', margin='isolated'),
            risk_row('UNIUSDT', 'SHORT', '0', leverage='10', margin='isolated'),
            risk_row('XRPUSDT', 'SHORT', '-30', leverage='5', margin='cross'),
        ],
        '/fapi/v1/openOrders': [{'symbol': 'LTCUSDT', 'orderId': 81, 'clientOrderId': 'manual_1', 'type': 'LIMIT',
                                 'side': 'BUY', 'positionSide': 'LONG', 'origQty': '0.1', 'price': '90',
                                 'stopPrice': '0', 'reduceOnly': False, 'closePosition': False, 'status': 'NEW',
                                 'time': NOW - 5000}],
        '/fapi/v1/openAlgoOrders': [
            {'symbol': 'LTCUSDT', 'algoId': 4000000001, 'clientAlgoId': 'x1', 'algoType': 'CONDITIONAL',
             'orderType': 'STOP_MARKET', 'side': 'SELL', 'positionSide': 'LONG', 'quantity': '0.5',
             'triggerPrice': '95', 'reduceOnly': False, 'closePosition': True, 'algoStatus': 'NEW',
             'createTime': NOW - 9000},
            {'symbol': 'XRPUSDT', 'algoId': 4000000099, 'clientAlgoId': 'x2', 'algoType': 'CONDITIONAL',
             'orderType': 'STOP_MARKET', 'side': 'BUY', 'positionSide': 'SHORT', 'quantity': '30',
             'triggerPrice': '3', 'reduceOnly': False, 'closePosition': True, 'algoStatus': 'NEW',
             'createTime': NOW - 9000}],
        '/fapi/v1/commissionRate': {'symbol': 'BTCUSDT', 'makerCommissionRate': '0.0002',
                                    'takerCommissionRate': '0.0005'},
        '/fapi/v1/income': [
            {'symbol': 'LTCUSDT', 'incomeType': 'REALIZED_PNL', 'income': '0.5', 'asset': 'USDT', 'time': NOW - 7200000},
            {'symbol': 'LTCUSDT', 'incomeType': 'COMMISSION', 'income': '-0.02', 'asset': 'USDT', 'time': NOW - 7200000},
            {'symbol': '', 'incomeType': 'TRANSFER', 'income': '10', 'asset': 'USDT', 'time': NOW - 3600000},
            {'symbol': '', 'incomeType': 'TRANSFER', 'income': '-5', 'asset': 'USDT', 'time': NOW - 1800000}],
        '/fapi/v1/exchangeInfo': {'symbols': [exchange_info_row('LTC', min_notional='20'),
                                              exchange_info_row('UNI', min_notional='5'),
                                              exchange_info_row('AAA', min_notional='5')]},
        '/fapi/v1/ticker/price': [{'symbol': 'LTCUSDT', 'price': '100', 'time': NOW},
                                  {'symbol': 'UNIUSDT', 'price': '5', 'time': NOW}],
    }


def clean_answers():
    """一套「全部正常」的回答：账户与账本一致、没有挂单、没有非交易流水。"""
    answers = problem_answers()
    answers['/sapi/v1/account/apiRestrictions'].update(ipRestrict=True, permitsUniversalTransfer=False)
    answers['/fapi/v2/positionRisk'] = [risk_row('LTCUSDT', 'LONG', '0.5', leverage='5', margin='cross'),
                                        risk_row('LTCUSDT', 'SHORT', '0', leverage='5', margin='cross'),
                                        risk_row('UNIUSDT', 'LONG', '0', leverage='5', margin='cross'),
                                        risk_row('UNIUSDT', 'SHORT', '0', leverage='5', margin='cross'),
                                        risk_row('AAAUSDT', 'LONG', '0', leverage='5', margin='cross')]
    answers['/fapi/v1/openOrders'] = []
    answers['/fapi/v1/openAlgoOrders'] = answers['/fapi/v1/openAlgoOrders'][:1]
    answers['/fapi/v1/income'] = answers['/fapi/v1/income'][:2]
    answers['/fapi/v1/ticker/price'].append({'symbol': 'AAAUSDT', 'price': '2', 'time': NOW})
    return answers


class StubTransport:
    """真实 ccxt.binance 的传输层桩：按路径回固定 JSON；记下传输层真正收到的每一个请求（方法、路径、是否带签名、
    是否带 API Key 请求头）。没有回答的路径抛 ccxt.ExchangeNotAvailable。绝不联网。"""

    def __init__(self, answers, fail=None):
        self.answers = answers
        self.fail = dict(fail or {})        # 路径 -> 'echo'：抛一个把完整网址和请求头原样写进文字的异常
        self.received = []

    def fetch(self, url, method='GET', headers=None, body=None):
        parts = urllib.parse.urlsplit(url)
        query = urllib.parse.parse_qs(parts.query)
        headers = dict(headers or {})
        self.received.append({'method': method, 'path': parts.path, 'signed': 'signature' in query,
                              'apikey_header': headers.get('X-MBX-APIKEY') == FAKE_KEY, 'query': dict(query)})
        if self.fail.get(parts.path) == 'echo':
            # 最坏的情形：异常文字里有完整网址（含 signature=）、请求头（含 API Key）和请求体
            raise ccxt.ExchangeError('binance %s %s headers=%s body=%r' % (method, url, json.dumps(headers), body))
        if parts.path not in self.answers:
            raise ccxt.ExchangeNotAvailable('stub has no answer for %s %s' % (method, parts.path))
        answer = self.answers[parts.path]
        return copy.deepcopy(answer(query) if callable(answer) else answer)


class Factory:
    """readonly_check.main 的 client_factory：真实 ccxt.binance（假密钥）+ 桩传输层。记下每次调用的 with_keys。"""

    def __init__(self, transport, tweak=None):
        self.transport = transport
        self.tweak = tweak
        self.calls = []
        self.clients = []

    def __call__(self, with_keys):
        self.calls.append(with_keys)
        options = {'enableRateLimit': False,
                   'options': {'defaultType': 'future', 'recvWindow': 10000, 'fetchCurrencies': False}}
        if with_keys:
            options.update(apiKey=FAKE_KEY, secret=FAKE_SECRET)
        client = ccxt.binance(options)
        client.fetch = self.transport.fetch
        if self.tweak is not None:
            self.tweak(client)
        self.clients.append(client)
        return client


def make_bridge(root, settings=None, members=('LTCUSDT', 'UNIUSDT', 'AAAUSDT'), ledger_rows=None, pointer_mode='live'):
    """桥接目录：control/settings.json、control/watchlist.json、engine_current.json、真实账本 engine.sqlite（position 表）。"""
    control = os.path.join(root, 'control')
    os.makedirs(control, exist_ok=True)
    if settings is None:
        settings = {'version': 7, 'trade_notional_usdt': 10.0, 'trade_notional_by_symbol': {'UNIUSDT': 25.0},
                    'expected_leverage_max': 10, 'expected_margin_mode': 'cross', 'expected_multi_assets': True}
    with open(os.path.join(control, 'settings.json'), 'w', encoding='utf-8') as handle:
        json.dump(settings, handle)
    with open(os.path.join(control, 'watchlist.json'), 'w', encoding='utf-8') as handle:
        json.dump({'valid': True, 'business_date': '2025-12-13', 'members': [{'symbol': s} for s in members]}, handle)
    with open(os.path.join(root, 'engine_current.json'), 'w', encoding='utf-8') as handle:
        json.dump({'mode': pointer_mode, 'db_file': 'engine.sqlite' if pointer_mode == 'live' else 'engine_dry.sqlite',
                   'pid': 1, 'started_ms': NOW - 3600000}, handle)
    if ledger_rows is not None:
        conn = sqlite3.connect(os.path.join(root, 'engine.sqlite'))
        conn.execute('CREATE TABLE position(symbol TEXT, side TEXT, program TEXT, amount REAL, entry_price REAL, '
                     'entry_ms INTEGER, origin TEXT, timeframe_short TEXT, timeframe_long TEXT, stop_price REAL, '
                     'stop_order_id TEXT, kline_cycle_count INTEGER, mark_price REAL, unrealized_pnl REAL, '
                     'in_list INTEGER, version INTEGER, updated_ms INTEGER, PRIMARY KEY(symbol, side, program))')
        for symbol, side, amount, stop_id in ledger_rows:
            conn.execute('INSERT INTO position(symbol, side, program, amount, stop_order_id) VALUES (?,?,?,?,?)',
                         (symbol, side, 'short_term', amount, stop_id))
        conn.commit()
        conn.close()
    return root


def run_tool(argv, factory):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = RC.main(argv, client_factory=factory, now_ms=NOW)
    return code, out.getvalue()


def outputs(out_dir):
    names = sorted(os.listdir(out_dir))
    return names, [n for n in names if n.endswith('.json')], [n for n in names if n.endswith('.txt')]


def by_id(doc):
    return {check['id']: check for check in doc['checks']}


def sha(path):
    with open(path, 'rb') as handle:
        return hashlib.sha256(handle.read()).hexdigest()


class S2RC60NoSwitch(unittest.TestCase):
    """S2-T-60：不带开关只打印清单、退出码 2；不调用工厂、不写文件、不导入会载入 .env 的模块。"""

    def test_01_in_process_exit_2_factory_not_called(self):
        base = H.fresh_dir('rc60')
        out_dir = os.path.join(base, 'out')
        transport = StubTransport(problem_answers())
        factory = Factory(transport)
        code, text = run_tool(['--out', out_dir, '--bridge-dir', make_bridge(os.path.join(base, 'bridge'))], factory)
        self.assertEqual(code, 2)
        self.assertEqual(factory.calls, [])
        self.assertEqual(transport.received, [])
        self.assertFalse(os.path.exists(out_dir), '不带开关不应建输出目录、不应写文件')
        for name, _ in RC.EXCHANGE_READS:
            self.assertIn(name, text)
        self.assertIn(os.path.abspath(out_dir), text)
        self.assertIn(SWITCH, text)

    def test_02_usage_errors_exit_2(self):
        factory = Factory(StubTransport({}))
        with contextlib.redirect_stderr(io.StringIO()):
            code_missing_out, _ = run_tool([SWITCH], factory)                       # 缺 --out
            code_bad_notional, _ = run_tool(['--out', H.fresh_dir('rc60u'), '--notional', '-3', SWITCH], factory)
        self.assertEqual(code_missing_out, 2)
        self.assertEqual(code_bad_notional, 2)
        self.assertEqual(factory.calls, [])

    def test_03_module_top_imports_only_stdlib_and_redact(self):
        """静态核对（v1.1 I-M3、m4）：模块顶层的 import 只有标准库与 bit.multi.redact。"""
        with open(RC.__file__, 'r', encoding='utf-8') as handle:
            tree = ast.parse(handle.read())
        top = []
        for node in tree.body:
            if isinstance(node, ast.Import):
                top.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                top.append(node.module)
        self.assertEqual([n for n in top if n.split('.')[0] in ('bit', 'ccxt', 'common')], ['bit.multi.redact'])
        stdlib = set(getattr(sys, 'stdlib_module_names', ()))
        self.assertTrue(stdlib)
        self.assertEqual([n for n in top if n != 'bit.multi.redact' and n.split('.')[0] not in stdlib], [])

    def test_04_fresh_subprocess_with_fake_env(self):
        """全新子进程、项目根放一个假 .env（只有假的 API Key），以 -m 方式运行（不带开关）。"""
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(RC.__file__)))))  # 项目根
        self.assertTrue(H.inside_sandbox(root))
        self.assertTrue(os.path.isfile(os.path.join(root, 'bit', 'multi', 'tools', 'readonly_check.py')))
        env_path = os.path.join(root, '.env')
        self.assertFalse(os.path.lexists(env_path), '隔离树里不应已有 .env')
        out_dir = os.path.join(H.fresh_dir('rc60s'), 'out')
        wrapper = (
            'import json, os, runpy, sys\n'
            'sys.argv = ["readonly_check", "--out", %r]\n'
            'code = None\n'
            'try:\n'
            '    runpy.run_module("bit.multi.tools.readonly_check", run_name="__main__", alter_sys=True)\n'
            'except SystemExit as exc:\n'
            '    code = exc.code\n'
            'print("RESULT " + json.dumps({"exit": code, "bit_config_loaded": "bit.config" in sys.modules,\n'
            '    "key_in_env": "BINANCE_API_KEY" in os.environ,\n'
            '    "exchange_pool_loaded": "bit.multi.exchange_pool" in sys.modules,\n'
            '    "ccxt_loaded": "ccxt" in sys.modules}))\n' % out_dir)
        try:
            with open(env_path, 'w', encoding='utf-8') as handle:
                handle.write('BINANCE_API_KEY=fake-not-a-key\nBINANCE_API_SECRET=fake-secret-not-real\n')
            os.chmod(env_path, 0o600)
            env = dict(os.environ)
            self.assertNotIn('BINANCE_API_KEY', env)
            wrapped = subprocess.run([sys.executable, '-B', '-c', wrapper], cwd=root, env=env, capture_output=True,
                                     text=True, timeout=120)
            plain = subprocess.run([sys.executable, '-B', '-m', 'bit.multi.tools.readonly_check', '--out', out_dir],
                                   cwd=root, env=env, capture_output=True, text=True, timeout=120)
        finally:
            if os.path.lexists(env_path):
                os.unlink(env_path)
        result_lines = [line for line in wrapped.stdout.splitlines() if line.startswith('RESULT ')]
        self.assertEqual(len(result_lines), 1, wrapped.stderr[-800:])
        result = json.loads(result_lines[0][len('RESULT '):])
        self.assertEqual(result['exit'], 2)
        self.assertFalse(result['bit_config_loaded'], "'bit.config' 不应在 sys.modules 里（有分量的一项）")
        self.assertFalse(result['key_in_env'])
        self.assertFalse(result['exchange_pool_loaded'])
        self.assertFalse(result['ccxt_loaded'])
        self.assertEqual(plain.returncode, 2, plain.stderr[-800:])
        for text in (wrapped.stdout, wrapped.stderr, plain.stdout, plain.stderr):
            self.assertNotIn('fake-not-a-key', text)
            self.assertNotIn('fake-secret-not-real', text)
        self.assertIn('fapiPrivateGetOpenAlgoOrders', plain.stdout)
        self.assertFalse(os.path.exists(out_dir))


class S2RC61Offline(unittest.TestCase):
    """S2-T-61：假密钥 + 桩 fetch。"""

    def assert_clean_output(self, out_dir, stdout_text):
        names, json_files, txt_files = outputs(out_dir)
        self.assertEqual(len(json_files), 1, names)
        self.assertEqual(len(txt_files), 1, names)
        self.assertEqual(json_files[0][:-5], txt_files[0][:-4])
        self.assertTrue(re.fullmatch(r'readonly-check-\d{8}T\d{6}Z\.json', json_files[0]), json_files[0])
        for name in names:
            path = os.path.join(out_dir, name)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600, name)
            text = H.read_text(path)
            self.assertNotIn(FAKE_KEY, text)
            self.assertNotIn(FAKE_SECRET, text)
            self.assertIsNone(UNREDACTED_SIGNATURE.search(text), name)
            self.assertNotIn('recvWindow', text)          # 请求参数（查询串）不进输出
            self.assertNotIn('timestamp=', text)
        self.assertNotIn(FAKE_KEY, stdout_text)
        self.assertNotIn(FAKE_SECRET, stdout_text)
        self.assertIsNone(UNREDACTED_SIGNATURE.search(stdout_text))
        doc = H.read_json(os.path.join(out_dir, json_files[0]))
        txt = H.read_text(os.path.join(out_dir, txt_files[0]))
        return doc, txt

    def test_01_problem_account_judgements(self):
        base = H.fresh_dir('rc61a')
        bridge = make_bridge(os.path.join(base, 'bridge'),
                             ledger_rows=[('LTC/USDT', 'long', 0.5, '4000000001'),
                                          ('BNB/USDT', 'short', 2.0, '4000000002')])
        ledger_sha = sha(os.path.join(bridge, 'engine.sqlite'))
        out_dir = os.path.join(base, 'out')
        transport = StubTransport(problem_answers(), fail={'/fapi/v1/commissionRate': 'echo'})
        factory = Factory(transport)
        code, stdout_text = run_tool(['--out', out_dir, '--bridge-dir', bridge, SWITCH], factory)
        self.assertEqual(code, 1)
        self.assertEqual(factory.calls, [True])
        doc, txt = self.assert_clean_output(out_dir, stdout_text)
        checks = by_id(doc)
        expect = {'time_skew': 'PASS', 'withdrawals': 'PASS', 'ip_restrict': 'WARN', 'universal_transfer': 'WARN',
                  'spot_margin_trading': 'PASS', 'position_mode': 'PASS', 'multi_assets': 'FAIL',
                  'account': 'INFO', 'commission': 'INFO', 'member_config': 'WARN', 'rule_precheck': 'INFO',
                  'positions': 'FAIL', 'open_orders': 'FAIL', 'algo_orders': 'FAIL', 'income': 'WARN'}
        self.assertEqual({k: checks[k]['status'] for k in expect}, expect)
        # 名单成员杠杆 / 保证金模式：LTC 杠杆 20 > 10，UNI isolated ≠ cross，AAA 没有行（都不符）
        mism = {item['symbol']: item['mismatch'] for item in checks['member_config']['items']}
        self.assertEqual(mism, {'LTCUSDT': ['leverage'], 'UNIUSDT': ['margin_mode'],
                                'AAAUSDT': ['leverage', 'margin_mode']})
        # 规则预检：LTC 10 USDT < 最小名义 20 → 会被跳过；UNI 用单币种金额 25 → 满足；AAA 没有最新价 → 未判
        skipped = checks['rule_precheck']['items']
        self.assertEqual([item['symbol'] for item in skipped], ['LTCUSDT'])
        self.assertIn('rule=min_notional', skipped[0]['detail'])
        self.assertEqual(skipped[0]['notional'], 10.0)
        self.assertEqual(doc['facts']['rule_precheck']['passed'], 1)
        self.assertEqual([u['symbol'] for u in doc['facts']['rule_precheck']['unchecked']], ['AAAUSDT'])
        # 持仓对照：XRP 空只在交易所；BNB 空只在账本；LTC 多对上
        where = sorted((item['symbol'], item['side'], item['where']) for item in checks['positions']['items'])
        self.assertEqual(where, [('BNB/USDT', 'short', 'only_ledger'), ('XRP/USDT', 'short', 'only_exchange')])
        # 条件单：数字 algoId 4000000001 对上账本的 '4000000001'；4000000099 多出；账本 4000000002 找不到
        algo = sorted((str(item.get('algoId') or item.get('stop_order_id')), item['where'])
                      for item in checks['algo_orders']['items'])
        self.assertEqual(algo, [('4000000002', 'only_ledger'), ('4000000099', 'only_exchange')])
        # 资金流水：TRANSFER 2 笔
        self.assertEqual([(e['type'], e['count']) for e in checks['income']['items']], [('TRANSFER', 2)])
        # 手续费率那一个接口的错误文字带了完整网址和请求头：已打码（E1-S-5）
        err = doc['errors']['fapiPrivateGetCommissionRate']
        self.assertIn('/fapi/v1/commissionRate?<查询串已省略>', err)
        self.assertNotIn('signature', err)
        self.assertNotIn('symbol=BTCUSDT', err)
        self.assertNotIn(FAKE_KEY, err)
        # 请求：全是 GET，只记方法 + 路径；传输层收到的也全是 GET，私有接口都带了签名和假 API Key（说明打码真的在起作用）
        self.assertTrue(doc['requests'])
        self.assertTrue(all(r['method'] == 'GET' and r['sent'] for r in doc['requests']))
        self.assertTrue(all(set(r) == {'method', 'path', 'sent'} and '?' not in r['path'] for r in doc['requests']))
        self.assertEqual(doc['non_get_attempts'], 0)
        self.assertFalse(doc['blocked'])
        self.assertEqual(len(doc['requests']), len(transport.received))
        self.assertTrue(all(r['method'] == 'GET' for r in transport.received))
        private = [r for r in transport.received if '/fapi/v1/time' not in r['path']
                   and '/exchangeInfo' not in r['path'] and '/ticker/price' not in r['path']]
        self.assertTrue(private and all(r['signed'] and r['apikey_header'] for r in private))
        self.assertEqual(len(transport.received), len(RC.EXCHANGE_READS))      # 资金流水 1 页
        income = [r for r in transport.received if r['path'] == '/fapi/v1/income']
        self.assertEqual(income[0]['query']['startTime'], [str(NOW - 24 * 3600 * 1000)])
        self.assertEqual(income[0]['query']['endTime'], [str(NOW)])
        commission = [r for r in transport.received if r['path'] == '/fapi/v1/commissionRate']
        self.assertEqual(commission[0]['query']['symbol'], ['BTCUSDT'])
        # 客户端选项（apiKey / secret / options）不进输出
        self.assertNotIn('apiKey', json.dumps(doc))
        self.assertNotIn('"secret"', json.dumps(doc))
        # 最后一行
        self.assertEqual(stdout_text.strip().splitlines()[-1], '请求 %d 个，非 GET 0 个' % len(transport.received))
        self.assertEqual(txt.strip().splitlines()[-1], '请求 %d 个，非 GET 0 个' % len(transport.received))
        self.assertEqual(doc['exit_code'], 1)
        # 账本只读：字节不变、没有留下 -wal / -shm / -journal
        self.assertEqual(sha(os.path.join(bridge, 'engine.sqlite')), ledger_sha)
        self.assertEqual(sorted(n for n in os.listdir(bridge) if n.startswith('engine.sqlite')), ['engine.sqlite'])

    def test_02_clean_account_exit_0(self):
        base = H.fresh_dir('rc61b')
        settings = {'version': 3, 'trade_notional_usdt': 10.0, 'trade_notional_by_symbol': {},
                    'expected_leverage_max': None, 'expected_margin_mode': None, 'expected_multi_assets': None}
        bridge = make_bridge(os.path.join(base, 'bridge'), settings=settings,
                             ledger_rows=[('LTC/USDT:USDT', 'long', 0.5, '4000000001')])
        out_dir = os.path.join(base, 'out')
        transport = StubTransport(clean_answers())
        code, stdout_text = run_tool(['--out', out_dir, '--bridge-dir', bridge, '--notional', '30', SWITCH],
                                     Factory(transport))
        doc, _ = self.assert_clean_output(out_dir, stdout_text)
        checks = by_id(doc)
        self.assertEqual(code, 0, json.dumps([c for c in doc['checks'] if c['status'] != 'PASS'], ensure_ascii=False))
        self.assertEqual(doc['summary']['FAIL'], 0)
        self.assertEqual(doc['summary']['WARN'], 0)
        for key in ('multi_assets', 'member_config', 'rule_precheck'):
            self.assertEqual(checks[key]['status'], 'INFO', key)
        for key in ('positions', 'algo_orders', 'open_orders', 'income', 'position_mode', 'withdrawals', 'ip_restrict'):
            self.assertEqual(checks[key]['status'], 'PASS', key)
        # --notional 30 覆盖全局金额：LTC 30 USDT ≥ 最小名义 20，三个币都满足规则
        self.assertEqual(doc['facts']['notional_source'], '--notional')
        self.assertEqual(doc['facts']['rule_precheck']['passed'], 3)
        self.assertEqual(doc['facts']['rule_precheck']['skipped'], 0)
        self.assertEqual(stdout_text.strip().splitlines()[-1], '请求 %d 个，非 GET 0 个' % len(transport.received))

    def test_03_time_skew_ledger_missing_and_dry_pointer(self):
        """时差 > 1000 毫秒 → WARN；真实账本不存在且交易所没有持仓 → PASS；指向文件是演练时注明按真实账本对照。"""
        base = H.fresh_dir('rc61c')
        settings = {'version': 3, 'trade_notional_usdt': 10.0, 'trade_notional_by_symbol': {},
                    'expected_leverage_max': None, 'expected_margin_mode': None, 'expected_multi_assets': False}
        bridge = make_bridge(os.path.join(base, 'bridge'), settings=settings, pointer_mode='dry', ledger_rows=None)
        answers = clean_answers()
        answers['/fapi/v1/time'] = {'serverTime': NOW + 2500}
        answers['/fapi/v2/positionRisk'] = [risk_row('LTCUSDT', 'LONG', '0', leverage='5')]
        answers['/fapi/v1/openAlgoOrders'] = []
        out_dir = os.path.join(base, 'out')
        code, stdout_text = run_tool(['--out', out_dir, '--bridge-dir', bridge, SWITCH], Factory(StubTransport(answers)))
        doc, _ = self.assert_clean_output(out_dir, stdout_text)
        checks = by_id(doc)
        self.assertEqual(checks['time_skew']['status'], 'WARN')
        self.assertEqual(doc['facts']['server_time_skew_ms'], 2500)
        self.assertEqual(checks['positions']['status'], 'PASS')
        self.assertFalse(doc['facts']['ledger']['exists'])
        self.assertIn('不是真实模式', doc['facts']['ledger']['note'])
        self.assertEqual(checks['algo_orders']['status'], 'PASS')
        self.assertEqual(checks['multi_assets']['status'], 'INFO')          # 与期望值 False 一致
        self.assertEqual(code, 0, json.dumps([c for c in doc['checks'] if c['status'] == 'FAIL'], ensure_ascii=False))

    def test_04_income_pagination_max_3_pages(self):
        """资金流水每页 1000 行时最多读 3 页，标明可能还有更多；startTime 逐页前进。"""
        base = H.fresh_dir('rc61d')
        bridge = make_bridge(os.path.join(base, 'bridge'), ledger_rows=[('LTC/USDT', 'long', 0.5, '4000000001')])
        answers = clean_answers()

        def income(query):
            start = int(query['startTime'][0])
            return [{'symbol': 'LTCUSDT', 'incomeType': 'FUNDING_FEE', 'income': '-0.001', 'asset': 'USDT',
                     'time': start + i} for i in range(1000)]
        answers['/fapi/v1/income'] = income
        out_dir = os.path.join(base, 'out')
        transport = StubTransport(answers)
        _, stdout_text = run_tool(['--out', out_dir, '--bridge-dir', bridge, SWITCH], Factory(transport))
        doc, _ = self.assert_clean_output(out_dir, stdout_text)
        pages = [r for r in transport.received if r['path'] == '/fapi/v1/income']
        self.assertEqual(len(pages), 3)
        starts = [int(p['query']['startTime'][0]) for p in pages]
        self.assertEqual(starts, [NOW - 86400000, NOW - 86400000 + 1000, NOW - 86400000 + 2000])
        self.assertEqual(doc['facts']['income_24h']['rows'], 3000)
        self.assertFalse(doc['facts']['income_24h']['complete'])
        self.assertIn('可能还有更多', by_id(doc)['income']['detail'])

    def test_05_reads_fail_are_reported_not_passed(self):
        """读取失败（交易所报错）：对应项不判成 PASS（持仓、挂单、条件单、持仓模式 → FAIL），错误文字打过码。"""
        base = H.fresh_dir('rc61e')
        bridge = make_bridge(os.path.join(base, 'bridge'), ledger_rows=[])
        answers = clean_answers()
        for path in ('/fapi/v2/positionRisk', '/fapi/v1/openAlgoOrders', '/fapi/v1/positionSide/dual'):
            del answers[path]
        out_dir = os.path.join(base, 'out')
        transport = StubTransport(answers, fail={'/fapi/v1/openOrders': 'echo'})
        code, stdout_text = run_tool(['--out', out_dir, '--bridge-dir', bridge, SWITCH], Factory(transport))
        doc, _ = self.assert_clean_output(out_dir, stdout_text)
        checks = by_id(doc)
        self.assertEqual(code, 1)
        for key in ('positions', 'open_orders', 'algo_orders', 'position_mode'):
            self.assertEqual(checks[key]['status'], 'FAIL', key)
        self.assertIn('读取失败', checks['open_orders']['detail'])
        self.assertIn('/fapi/v1/openOrders?<查询串已省略>', doc['errors']['fapiPrivateGetOpenOrders'])

    def run_case(self, tag, answers, ledger_rows, settings=None):
        base = H.fresh_dir(tag)
        bridge = make_bridge(os.path.join(base, 'bridge'), settings=settings, ledger_rows=ledger_rows)
        out_dir = os.path.join(base, 'out')
        transport = StubTransport(answers)
        code, stdout_text = run_tool(['--out', out_dir, '--bridge-dir', bridge, '--notional', '30', SWITCH],
                                     Factory(transport))
        doc, txt = self.assert_clean_output(out_dir, stdout_text)
        self.assertEqual(stdout_text.strip().splitlines()[-1], '请求 %d 个，非 GET 0 个' % len(transport.received))
        return code, doc, txt

    def test_06_stop_id_missing_only(self):
        """T-V-1（第 1 轮修复）：账本止损单号在条件单里找不到、且没有多出的条件单（「只缺不多」）。
        ① 交易所仍持有该仓（同币同方向）→ algo_orders FAIL、退出码 1；② 交易所已没有该仓 → WARN（持仓对照一项 FAIL）；
        ③ 交易所持仓读不到 → WARN，明细里 exchange_position 为 None。"""
        settings = {'version': 3, 'trade_notional_usdt': 10.0, 'trade_notional_by_symbol': {},
                    'expected_leverage_max': None, 'expected_margin_mode': None, 'expected_multi_assets': None}
        # ① LTC 多在交易所有 0.5 张，账本单号 4000000005 不在条件单里（条件单为空）
        answers = clean_answers()
        answers['/fapi/v1/openAlgoOrders'] = []
        code, doc, txt = self.run_case('rc61f1', answers, [('LTC/USDT:USDT', 'long', 0.5, '4000000005')], settings)
        checks = by_id(doc)
        self.assertEqual(checks['positions']['status'], 'PASS')
        self.assertEqual(checks['algo_orders']['status'], 'FAIL')
        self.assertEqual(code, 1)
        self.assertEqual(doc['summary']['FAIL'], 1, json.dumps([c for c in doc['checks'] if c['status'] == 'FAIL'],
                                                                ensure_ascii=False))
        items = checks['algo_orders']['items']
        self.assertEqual([(i['stop_order_id'], i['where'], i['exchange_position']) for i in items],
                         [('4000000005', 'only_ledger', True)])
        self.assertIn('交易所仍持有', checks['algo_orders']['detail'])
        self.assertIn('[FAIL] 条件单与引擎账本的止损单号对照', txt)
        # ② 账本 LTC 多对上 4000000001；账本 BNB 空的单号 4000000002 找不到，交易所没有 BNB 仓
        answers = clean_answers()
        code, doc, txt = self.run_case('rc61f2', answers, [('LTC/USDT', 'long', 0.5, '4000000001'),
                                                           ('BNB/USDT', 'short', 2.0, '4000000002')], settings)
        checks = by_id(doc)
        self.assertEqual(checks['algo_orders']['status'], 'WARN')
        self.assertEqual([(i['stop_order_id'], i['where'], i['exchange_position'])
                          for i in checks['algo_orders']['items']], [('4000000002', 'only_ledger', False)])
        self.assertIn('请人工核对', checks['algo_orders']['detail'])
        self.assertIn('[WARN] 条件单与引擎账本的止损单号对照', txt)
        self.assertEqual(checks['positions']['status'], 'FAIL')
        self.assertEqual(code, 1)
        # ③ 交易所持仓读不到：无法判断仓位是否仍在 → WARN（持仓对照一项 FAIL）
        answers = clean_answers()
        answers['/fapi/v1/openAlgoOrders'] = []
        del answers['/fapi/v2/positionRisk']
        code, doc, _ = self.run_case('rc61f3', answers, [('LTC/USDT', 'long', 0.5, '4000000005')], settings)
        checks = by_id(doc)
        self.assertEqual(checks['algo_orders']['status'], 'WARN')
        self.assertEqual([(i['stop_order_id'], i['exchange_position']) for i in checks['algo_orders']['items']],
                         [('4000000005', None)])
        self.assertIn('交易所持仓读不到', checks['algo_orders']['detail'])
        self.assertEqual(checks['positions']['status'], 'FAIL')
        self.assertEqual(code, 1)

    def test_07_account_flags_unqualified(self):
        """T-V-2（第 1 轮修复）：账户级判定的不合格分支——提现开着 → FAIL；现货杠杆交易开着 → WARN；
        持仓模式不是双向（布尔 False 与文字 'false' 各一次）→ FAIL；退出码 1。其余与全部正常的账户相同。"""
        settings = {'version': 3, 'trade_notional_usdt': 10.0, 'trade_notional_by_symbol': {},
                    'expected_leverage_max': None, 'expected_margin_mode': None, 'expected_multi_assets': None}
        for tag, dual in (('rc61g1', False), ('rc61g2', 'false')):
            answers = clean_answers()
            answers['/sapi/v1/account/apiRestrictions'].update(enableWithdrawals=True, enableSpotAndMarginTrading=True)
            answers['/fapi/v1/positionSide/dual'] = {'dualSidePosition': dual}
            code, doc, txt = self.run_case(tag, answers, [('LTC/USDT', 'long', 0.5, '4000000001')], settings)
            checks = by_id(doc)
            expect = {'withdrawals': 'FAIL', 'spot_margin_trading': 'WARN', 'position_mode': 'FAIL',
                      'ip_restrict': 'PASS', 'universal_transfer': 'PASS', 'positions': 'PASS', 'algo_orders': 'PASS',
                      'open_orders': 'PASS'}
            self.assertEqual({k: checks[k]['status'] for k in expect}, expect, tag)
            self.assertEqual(doc['summary']['FAIL'], 2, tag)
            self.assertEqual(doc['summary']['WARN'], 1, tag)
            self.assertIn('enableWithdrawals=true', checks['withdrawals']['detail'])
            self.assertIn('enableSpotAndMarginTrading=true', checks['spot_margin_trading']['detail'])
            self.assertIn('dualSidePosition=false', checks['position_mode']['detail'])
            self.assertEqual(code, 1, tag)
            self.assertEqual(doc['exit_code'], 1, tag)
            self.assertIn('[FAIL] 提现权限关闭', txt)
            self.assertIn('[FAIL] 持仓模式双向', txt)

    def test_08_algo_answer_shape_unrecognised_is_fail(self):
        """T-V-4（R-26 ②）：条件单回答既不是列表、也不是带列表 orders/data 的字典 → algo_orders FAIL「读不到」、
        退出码 1（账本没有止损单号时，改前会落成「0 张」判 PASS）；认得出的字典形状照常判定。"""
        settings = {'version': 3, 'trade_notional_usdt': 10.0, 'trade_notional_by_symbol': {},
                    'expected_leverage_max': None, 'expected_margin_mode': None, 'expected_multi_assets': None}
        no_stop = [('LTC/USDT', 'long', 0.5, None)]               # 账本这笔仓没有止损单号
        for tag, answer, shape in (('rc61h1', {'total': 0, 'rows': []}, 'dict'), ('rc61h2', 'oops', 'str'),
                                   ('rc61h3', {'orders': {'algoId': 1}}, 'dict'), ('rc61h4', 7, 'int')):
            answers = clean_answers()
            answers['/fapi/v1/openAlgoOrders'] = answer
            code, doc, txt = self.run_case(tag, answers, no_stop, settings)
            checks = by_id(doc)
            self.assertEqual(checks['algo_orders']['status'], 'FAIL', tag)
            self.assertEqual(checks['algo_orders']['detail'], '条件单读不到：条件单回答形状认不出（%s）' % shape, tag)
            self.assertNotIn('items', checks['algo_orders'], tag)
            self.assertEqual(checks['positions']['status'], 'PASS', tag)
            self.assertEqual(doc['summary']['FAIL'], 1, tag)
            self.assertEqual(code, 1, tag)
            self.assertIn('[FAIL] 条件单与引擎账本的止损单号对照', txt)
        # 认得出的字典形状：带列表 data（空）→ 0 张、PASS；带列表 orders、单号与账本对上 → PASS
        for tag, answer, ledger in (('rc61h5', {'orders': 'x', 'data': []}, no_stop),
                                    ('rc61h6', {'orders': clean_answers()['/fapi/v1/openAlgoOrders']},
                                     [('LTC/USDT', 'long', 0.5, '4000000001')])):
            answers = clean_answers()
            answers['/fapi/v1/openAlgoOrders'] = answer
            code, doc, _ = self.run_case(tag, answers, ledger, settings)
            checks = by_id(doc)
            self.assertEqual(checks['algo_orders']['status'], 'PASS', tag)
            self.assertEqual(code, 0, json.dumps([c for c in doc['checks'] if c['status'] != 'PASS'
                                                  and c['status'] != 'INFO'], ensure_ascii=False))


class S2RC62Blocked(unittest.TestCase):
    """S2-T-62：非 GET 在发出前被拦、退出码 3。"""

    def test_01_non_get_blocked_before_sending_exit_3(self):
        base = H.fresh_dir('rc62a')
        bridge = make_bridge(os.path.join(base, 'bridge'), ledger_rows=[('LTC/USDT', 'long', 0.5, '4000000001')])
        out_dir = os.path.join(base, 'out')
        transport = StubTransport(clean_answers())

        def tweak(client):
            # 假设某个读取在实现里被误写成了写接口：第 4 个读取改发 POST /fapi/v1/multiAssetsMargin
            client.fapiPrivateGetMultiAssetsMargin = (
                lambda params=None: client.fapiPrivatePostMultiAssetsMargin({'multiAssetsMargin': 'true'}))

        code, stdout_text = run_tool(['--out', out_dir, '--bridge-dir', bridge, SWITCH], Factory(transport, tweak))
        self.assertEqual(code, 3)
        # 传输层一个非 GET 都没收到；拦下之后不再发任何请求（只收到前 3 个 GET）
        self.assertTrue(all(r['method'] == 'GET' for r in transport.received))
        self.assertEqual([r['path'] for r in transport.received],
                         ['/fapi/v1/time', '/sapi/v1/account/apiRestrictions', '/fapi/v1/positionSide/dual'])
        names, json_files, _ = outputs(out_dir)
        doc = H.read_json(os.path.join(out_dir, json_files[0]))
        self.assertTrue(doc['blocked'])
        self.assertEqual(doc['exit_code'], 3)
        self.assertEqual(doc['non_get_attempts'], 1)
        self.assertEqual(doc['requests'][-1]['method'], 'POST')
        self.assertFalse(doc['requests'][-1]['sent'])
        self.assertTrue(doc['requests'][-1]['path'].endswith('/fapi/v1/multiAssetsMargin'))
        self.assertEqual(stdout_text.strip().splitlines()[-1], '请求 4 个，非 GET 1 个')
        for name in names:
            text = H.read_text(os.path.join(out_dir, name))
            self.assertNotIn(FAKE_KEY, text)
            self.assertNotIn(FAKE_SECRET, text)
            self.assertIsNone(UNREDACTED_SIGNATURE.search(text))
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(out_dir, name)).st_mode), 0o600)

    def test_02_guarded_fetch_blocks_every_write_method(self):
        """挡板本身：POST / PUT / DELETE / 小写 post / PATCH 都在调用原 fetch 之前抛 WriteBlocked；GET 照常转给原 fetch。"""
        transport = StubTransport(clean_answers())
        run = RC._Run(argparse.Namespace(out=H.fresh_dir('rc62b'), bridge_dir=None, notional=None, confirmed=True),
                      Factory(transport), lambda: NOW)
        client = run.make_client()
        for method in ('POST', 'PUT', 'DELETE', 'post', 'PATCH'):
            with self.assertRaises(RC.WriteBlocked):
                client.fetch('https://fapi.binance.com/fapi/v1/order?symbol=LTCUSDT&signature=abc', method, {}, None)
        self.assertEqual(transport.received, [])
        self.assertEqual(client.fetch('https://fapi.binance.com/fapi/v1/time', 'GET', {}, None), {'serverTime': NOW + 300})
        self.assertEqual(len(transport.received), 1)
        self.assertEqual([c['method'] for c in run.calls], ['POST', 'PUT', 'DELETE', 'POST', 'PATCH', 'GET'])
        self.assertTrue(all('?' not in c['path'] for c in run.calls))
        # 打码：密钥原值与签名都换掉
        cleaned = run.clean('key=%s url=...&signature=deadbeef X-MBX-APIKEY: %s' % (FAKE_KEY, FAKE_KEY))
        self.assertNotIn(FAKE_KEY, cleaned)
        self.assertIn('signature=***', cleaned)
        cleaned = run.clean('binance GET https://fapi.binance.com/fapi/v2/account?timestamp=1&recvWindow=10000&signature=ab12 x')
        self.assertEqual(cleaned, 'binance GET https://fapi.binance.com/fapi/v2/account?<查询串已省略> x')


if __name__ == '__main__':
    H.main(__file__)
