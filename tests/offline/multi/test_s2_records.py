# -*- coding: utf-8 -*-
"""第二阶段 E3 层的引擎测试：记账（约定 §4.2 S2-T-50..57）。整份替换 E1 的占位文件。

只经 tests/offline/run_multi.py --only test_s2_records 运行（隔离树 isolated_p2：引擎副本、禁网、生产路径禁读）。
真实模式只用假交易所（sim_multi.MultiSim，真实 ccxt 之上只换传输层）、假密钥，或测试里的桩客户端；不运行交易入口。

两种夹具：
  Rig       真实账本 + 调度器对象（池、开仓许可是桩），注入时钟；直接调用调度器的记账函数（_sync_position、
            _add_trade、_add_unrecorded_trade、_backfill、_fetch_funding、_finish_cycle）和账本的成本方法。
  REngine   test_p2_bridge_commands.Engine 的引擎对象（按 bit_multi_main._run 的顺序建），另按 E2-11 装上外包层；
            用原策略经原入口跑真实的轮次（演练，或真实模式 + 假交易所），墙上时间。
两种夹具的请求权重预算都只记不睡（写法同 test_p2_live_paths / test_s2_guard）。

各类（按类名顺序运行；类内各用例按名字顺序）：
  S2R50EntryFields      S2-T-50 持仓行的开仓字段（signal / reverse / correction / claimed、单币种金额、设置版本、
                        杠杆取本币设置）与交易所值，之后各轮原样带上（单元）；R-26 补做 test_03：两个字段函数
                        出错只让新字段为空（E3-V-5）
  S2R50bEndToEnd        S2-T-50、S2-T-51 端到端（演练）：开仓 → 带上 → 反手；反手平掉的那笔逐笔带开仓字段
  S2R51TradeFields      S2-T-51 平仓逐笔的新字段；真实模式外部平仓登记成交回补的起点（单元）
  S2R52CommandCloses    S2-T-52 指令部分平仓、整仓平仓后扩展列不丢（演练端到端）
  S2R53Unrecorded       S2-T-53 崩溃窗口补记（演练端到端，真实重启）；查重规则与真实模式的回补起点（单元）
  S2R54ApplyCosts       S2-T-54 apply_costs 各分支（单元，真实账本）
  S2R55ExternalExit     S2-T-55 外部平仓配平仓成交、订单类型归类、查询失败、限频（单元）
  S2R56Funding          S2-T-56 资金费分页、去重、读完才写 funding_checked_ms、失败只写一次事件、演练不读；
                        _finish_cycle 的触发条件；真实模式端到端（假交易所）；R-26 补做 test_07：回答不是列表、
                        坏行、页与页之间的限频（E3-V-4）
  S2R57Compat           S2-T-57 apply_fills_to_trades 转调；ext_ready 为假的账本（注入方式同 S2-T-16）
"""
import contextlib
import json
import os
import sqlite3
import unittest
import urllib.parse
import uuid
from types import SimpleNamespace
from unittest import mock

import p1_harness as H

H.assert_sandbox()

import test_p2_bridge_commands as B  # noqa: E402  只用夹具：它的 TestCase 不会从这里加载

import ccxt  # noqa: E402
import sim_multi  # noqa: E402
from bit.config import bit_long_term_config as long_cfg  # noqa: E402
from bit.config import bit_multi_config as multi_cfg  # noqa: E402
from bit.config import bit_short_term_config as short_cfg  # noqa: E402
from bit.multi import dispatcher as D  # noqa: E402
from bit.multi import engine_ledger as EL  # noqa: E402
from bit.multi.commands import CommandRunner  # noqa: E402
from bit.multi.engine_ledger import EngineLedger  # noqa: E402
from bit.multi.exchange_pool import RateLimitState, WeightBudget  # noqa: E402
from bit.multi.open_guard import HoldStore, OpenGuard  # noqa: E402

TREE = B.TREE
EV = os.path.join(H.E, 'p2_tvb', 'test_s2_records')
B.EV = EV                                           # 共用的 Engine 夹具写在本标签的目录下
TF_S, TF_L = B.TF_SHORT, B.TF_LONG
CID_PREFIXES = tuple(sorted({short_cfg.STRATEGY_ID_SHORT + '_', long_cfg.STRATEGY_ID_LONG + '_'}))
REAL_CONNECT = sqlite3.connect
NOW = 1_800_000_000_000                             # 单元用例的注入时钟起点
MIN, HOUR, DAY = 60_000, 3_600_000, 86_400_000
ENTRY_KEYS = EL.POSITION_ENTRY_KEYS
EXCHANGE_KEYS = EL.POSITION_EXCHANGE_KEYS
COST_COLUMNS = ('entry_fill_price', 'entry_fee', 'exit_fee', 'fee_asset', 'funding')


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


def quiet_budget():
    """真实大小的权重预算，等待只记不睡。"""
    return WeightBudget(multi_cfg.WEIGHT_BUDGET_PER_MIN, sleep=B.SleepRecorder())


class Clock:
    """注入时钟（毫秒）；调用一次返回当前值，测试自己拨。"""

    def __init__(self, start=NOW):
        self.ms = int(start)

    def __call__(self):
        return self.ms

    def advance(self, ms):
        self.ms += int(ms)


class FailingAlter(sqlite3.Connection):
    """S2-T-16 的注入（约定 §4.1「迁移失败演示」(1)）：SQL 以 ALTER TABLE 开头时抛 OperationalError。"""

    def execute(self, sql, *args, **kwargs):
        if isinstance(sql, str) and sql.lstrip().upper().startswith('ALTER TABLE'):
            raise sqlite3.OperationalError('injected ALTER failure')
        return super().execute(sql, *args, **kwargs)


@contextlib.contextmanager
def connection_factory(factory):
    """engine_ledger 里 sqlite3.connect 建的连接换成 factory 类（不 mock 连接实例的 execute，v1.2 D-I-9）。"""
    def connect(*args, **kwargs):
        kwargs.setdefault('factory', factory)
        return REAL_CONNECT(*args, **kwargs)
    with mock.patch('bit.multi.engine_ledger.sqlite3.connect', side_effect=connect):
        yield


class StubClient:
    """桩客户端：成交回补（fetch_my_trades）、查订单（read_order）、资金流水（read_income）。记下每一次调用。"""

    def __init__(self):
        self.trades = {}            # ccxt 合约写法 → [ccxt 成交]
        self.orders = {}            # 订单号 → 原始行，或异常对象（调用时抛出）
        self.pages = []             # read_income 依次回答的页（列表），或异常对象
        self.calls = []

    def fetch_my_trades(self, symbol=None, since=None, limit=None, params=None):
        self.calls.append(('fetch_my_trades', symbol, since))
        return [t for t in self.trades.get(symbol, []) if since is None or t['timestamp'] >= since]

    def read_order(self, symbol, client_order_id=None, order_id=None):
        self.calls.append(('read_order', symbol, order_id))
        answer = self.orders.get(str(order_id))
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            raise ccxt.OrderNotFound('binance {"code":-2013,"msg":"Order does not exist."}')
        return answer

    def read_income(self, income_type, start_ms, limit=1000):
        self.calls.append(('read_income', income_type, start_ms, limit))
        if not self.pages:
            return []
        page = self.pages.pop(0)
        if isinstance(page, Exception):
            raise page
        return page

    def count(self, name):
        return sum(1 for c in self.calls if c[0] == name)


def ccxt_trade(trade_id, order_id, side, position_side, amount, price, fee, asset, realized, ts):
    """ccxt 的成交（engine_ledger._fill_row 读的字段）。"""
    return {'id': trade_id, 'order': order_id, 'side': side, 'amount': amount, 'price': price,
            'fee': {'cost': fee, 'currency': asset}, 'timestamp': ts,
            'info': {'positionSide': position_side, 'realizedPnl': None if realized is None else repr(realized)}}


class Rig:
    """真实账本（注入时钟）+ 调度器对象；池是桩（限频状态 + 桩客户端），开仓许可只答状态。"""

    def __init__(self, name, mode='live', ledger=None):
        self.dir = os.path.join(EV, 'unit', name)
        os.makedirs(self.dir, exist_ok=True)
        self.mode = mode
        self.clock = Clock()
        if ledger is None:
            self.db = os.path.join(self.dir, 'engine_%s.sqlite' % uuid.uuid4().hex[:8])
            ledger = EngineLedger(self.db, mode, self.clock)
        else:
            self.db = ledger.db_path
        self.ledger = ledger
        self.client = StubClient()
        self.rate = RateLimitState()
        self.pool = SimpleNamespace(rate=self.rate, client_for_thread=lambda: self.client)
        self.arbiter = SimpleNamespace(status=lambda: {}, mark_done=lambda symbol: None)
        self.disp = D.Dispatcher('short', mode, self.pool, self.ledger, self.arbiter, None, None, None,
                                 now_ms=self.clock, workers=1)
        self.cycle_id = 0

    def ctx(self, **kw):
        self.cycle_id += 1
        base = dict(cycle_id=self.cycle_id, timeframe=TF_S, trigger_ms=self.clock() - 5_000, pair=(TF_S, TF_L),
                    notional=10.0, model='m1', listed=set(), account={},
                    ledger_rows={(r['symbol'], r['side']): r for r in self.ledger.list_positions('short')},
                    notional_table={}, settings_version=3, account_ext={}, qty_check={}, symbol_config={},
                    expected={'leverage_max': None, 'margin_mode': None, 'multi_assets': None})
        base.update(kw)
        return SimpleNamespace(**base)

    def position(self, symbol, side='long'):
        found = ro_rows(self.db, 'SELECT * FROM position WHERE symbol = ? AND side = ?', (symbol, side))
        return found[0] if found else None

    def trades(self, symbol=None):
        if symbol is None:
            return ro_rows(self.db, 'SELECT * FROM trade ORDER BY id')
        return ro_rows(self.db, 'SELECT * FROM trade WHERE symbol = ? ORDER BY id', (symbol,))

    def trade(self, trade_id):
        return ro_rows(self.db, 'SELECT * FROM trade WHERE id = ?', (trade_id,))[0]

    def events(self, reason=None):
        rows = ro_rows(self.db, 'SELECT reason, symbol, detail, cycle_id FROM gate_event ORDER BY id')
        return [r for r in rows if reason is None or r['reason'] == reason]

    def marks(self):
        return json.loads(self.ledger.get_state('backfill_pending') or '{}')

    def close(self):
        self.disp.shutdown()
        self.ledger.close()


def view(side='long', amount=0.2, entry_price=100.0, entry_ms=NOW - HOUR, claimed=False, stop_price=95.0,
         stop_id='S1', cycles=1):
    """调度器 _position_view 的形状。"""
    return {'side': side, 'amount': amount, 'entry_price': entry_price, 'entry_ms': entry_ms, 'claimed': claimed,
            'stop_price': stop_price, 'stop_order_id': stop_id, 'kline_cycle_count': cycles}


def digest(*items):
    """[(ts, kind, payload)] → 调度器 _digest 的结果（事件的第 4 项是订单编号，这里为空）。"""
    return D._digest([(ts, kind, dict(payload), []) for ts, kind, payload in items])


def entry_part(row):
    return {k: row[k] for k in ENTRY_KEYS}


# ---- 端到端夹具 ----
class REngine(B.Engine):
    """test_p2_bridge_commands.Engine 的引擎对象，另按 E2-11 装上外包层（与生产装配相同）。"""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault('budget', quiet_budget())
        super().__init__(*args, **kwargs)
        self.guard = self.holds = None

    def start(self):
        super().start()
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

    def positions(self):
        return {r['symbol']: r for r in self.rows('SELECT * FROM position ORDER BY symbol')}

    def trades(self, base=None):
        rows = self.rows('SELECT * FROM trade ORDER BY id')
        return [r for r in rows if base is None or r['symbol'] == base + '/USDT']

    def orders_of(self, cycle_id, base=None, category=None):
        rows = self.rows('SELECT * FROM order_event WHERE cycle_id = ? ORDER BY id', (cycle_id,))
        return [r for r in rows if (base is None or r['symbol'] == base + '/USDT')
                and (category is None or r['category'] == category)]

    def drop_state(self, base):
        """删掉这个币的持仓记录和各周期的止损记录（模拟崩溃窗口里状态文件已清、账本行还在）。"""
        for path in [self.record_path(base)] + D.trailing_record_paths(self.data_root, base + '/USDT'):
            if os.path.exists(path):
                os.remove(path)

    def book_close(self, base, side='long'):
        """经池（演练账簿）平掉这个币：池照常记一条平仓订单事件（崩溃窗口里「平仓单已发、逐笔没记」）。"""
        client = self.pool.client_for_thread()
        client.set_context(base + '/USDT', None, 'signal')
        try:
            amount = self.book()[(base, side)]
            return client.create_market_order(base + '/USDT:USDT', 'sell' if side == 'long' else 'buy', amount, None,
                                              {'positionSide': side.upper()})
        finally:
            client.pop_order_event_ids()
            client.set_context(None, None, None)


def prepare_short(eng, base, last=100.0):
    """先让这个币开一笔空仓的准备：短周期 DMR 在零上、长周期趋势向下（写法同 test_s2_guard）。"""
    eng.sim.set_path(base + 'USDT', TF_S, 'up')
    eng.sim.set_path(base + 'USDT', TF_L, 'down')
    eng.sim.set_price(base + 'USDT', last)


def cross_down_to(eng, base, last):
    eng.sim.set_path(base + 'USDT', TF_S, B.cross_to(last, 'down'))
    eng.sim.set_price(base + 'USDT', last)


def reverse_up_to(eng, base, last):
    """持空仓时长周期趋势转上、短周期 DMR 上穿零轴：原策略先平空、再开多（反手）。"""
    eng.sim.set_path(base + 'USDT', TF_L, 'up')
    eng.sim.set_path(base + 'USDT', TF_S, B.cross_to(last, 'up'))
    eng.sim.set_price(base + 'USDT', last)


# ====================================================================================================== S2-T-50
class S2R50EntryFields(unittest.TestCase):
    """_sync_position 写持仓行的开仓字段与交易所值（约定 §3 E3-1）。"""
    maxDiff = None

    def setUp(self):
        self.rig = Rig('s2r50_%s' % self._testMethodName, mode='live')

    def tearDown(self):
        self.rig.close()

    def sync(self, ctx, symbol, before, after, appeared, dig):
        self.rig.disp._sync_position(ctx, symbol, before, after, appeared, dig, TF_S, TF_L, self.rig.clock())

    def test_01_open_signal_reverse_correction_claimed(self):
        rig = self.rig
        t = rig.clock()
        # signal：单币种金额 20、设置版本 5、杠杆和保证金模式取本币的账户设置（本轮新开，轮前没读到这笔仓）
        ctx = rig.ctx(notional_table={'SA/USDT': 20.0}, settings_version=5, trigger_ms=t - 9_000,
                      symbol_config={'SA/USDT': {'leverage': 12, 'margin_mode': 'isolated'}})
        self.sync(ctx, 'SA/USDT', None, view(), True, digest(
            (t - 3000, 'fetch', {'ok': True}), (t - 2000, 'signal', {'signal': 'LONG', 'source': 'cross'}),
            (t - 1000, 'open', {'side': 'long', 'price': 100.0, 'order_id': 555})))
        row = rig.position('SA/USDT')
        self.assertEqual(entry_part(row), {'entry_order_id': '555', 'entry_cycle_id': ctx.cycle_id,
                                           'entry_reason': 'signal', 'signal_ms': t - 2000, 'notional_usdt': 20.0,
                                           'settings_version': 5})
        self.assertEqual({k: row[k] for k in EXCHANGE_KEYS},
                         {'leverage': 12, 'margin_mode': 'isolated', 'liquidation_price': None, 'exchange_qty': None,
                          'exchange_seen_ms': None, 'qty_consistent': None})
        self.assertEqual(row['origin'], 'strategy')
        # 没有 signal 事件：signal_ms 用本轮 trigger_ms；全局金额
        ctx = rig.ctx(trigger_ms=t - 7_000)
        self.sync(ctx, 'SB/USDT', None, view(), True, digest((t - 500, 'open', {'order_id': 'X-9'})))
        row = rig.position('SB/USDT')
        self.assertEqual((row['entry_reason'], row['signal_ms'], row['notional_usdt'], row['entry_order_id'],
                          row['leverage']), ('signal', t - 7_000, 10.0, 'X-9', None))
        # reverse：先平空（reason=reverse）再开多；平掉的空仓记一笔逐笔
        rig.ledger.upsert_position({'symbol': 'SC/USDT', 'side': 'short', 'program': 'short', 'amount': 0.2,
                                    'entry_price': 100.0, 'entry_ms': t - HOUR, 'origin': 'strategy',
                                    'entry_order_id': 'OLD', 'entry_reason': 'signal', 'entry_cycle_id': 1})
        ctx = rig.ctx()
        self.sync(ctx, 'SC/USDT', view('short'), view('long'), True, digest(
            (t - 3000, 'signal', {'signal': 'LONG', 'source': 'cross'}),
            (t - 2000, 'close', {'side': 'short', 'price': 99.0, 'reason': 'reverse', 'order_id': 600}),
            (t - 1000, 'open', {'side': 'long', 'price': 99.0, 'order_id': 601})))
        row = rig.position('SC/USDT', 'long')
        self.assertEqual((row['entry_reason'], row['entry_order_id'], row['entry_cycle_id']),
                         ('reverse', '601', ctx.cycle_id))
        self.assertIsNone(rig.position('SC/USDT', 'short'))
        trade = rig.trades('SC/USDT')
        self.assertEqual([(x['side'], x['exit_reason'], x['entry_order_id'], x['entry_reason'], x['exit_cycle_id'])
                          for x in trade], [('short', 'reverse', 'OLD', 'signal', ctx.cycle_id)])
        # correction：signal 事件的 source 是 correction
        ctx = rig.ctx()
        self.sync(ctx, 'SD/USDT', None, view(), True, digest(
            (t - 2000, 'signal', {'signal': 'LONG', 'source': 'correction'}), (t - 1000, 'open', {'order_id': 7})))
        self.assertEqual(rig.position('SD/USDT')['entry_reason'], 'correction')
        # 认领：出现了持仓、没有开仓事件
        ctx = rig.ctx(settings_version=8)
        self.sync(ctx, 'SE/USDT', None, view(claimed=True), True, digest(
            (t - 2000, 'claim', {'side': 'long', 'quantity': 0.2})))
        row = rig.position('SE/USDT')
        self.assertEqual(entry_part(row), {'entry_order_id': None, 'entry_cycle_id': ctx.cycle_id,
                                           'entry_reason': 'claimed', 'signal_ms': None, 'notional_usdt': None,
                                           'settings_version': 8})
        self.assertEqual(row['origin'], 'claimed')
        self.assertEqual(rig.ledger.errors, 0)

    def test_02_carried_unchanged_and_exchange_values_each_cycle(self):
        rig = self.rig
        t = rig.clock()
        first = rig.ctx(notional_table={'SA/USDT': 20.0}, settings_version=5,
                        symbol_config={'SA/USDT': {'leverage': 12, 'margin_mode': 'isolated'}})
        self.sync(first, 'SA/USDT', None, view(), True, digest(
            (t - 2000, 'signal', {'signal': 'LONG', 'source': 'cross'}), (t - 1000, 'open', {'order_id': 555})))
        opened = entry_part(rig.position('SA/USDT'))
        # 下一轮：设置版本、单币种金额都变了，开仓字段原样带上；交易所值取本轮轮前读到的（真实）、数量一致 → 1
        rig.clock.advance(MIN)
        second = rig.ctx(notional_table={'SA/USDT': 30.0}, settings_version=6,
                         account_ext={('SA/USDT', 'long'): {'leverage': 15, 'margin_mode': 'cross',
                                                            'liquidation_price': 80.0, 'exchange_qty': 0.2,
                                                            'exchange_seen_ms': t + 100}},
                         qty_check={('SA/USDT', 'long'): True})
        self.sync(second, 'SA/USDT', view(), view(), False, digest((t, 'signal', {'signal': None})))
        row = rig.position('SA/USDT')
        self.assertEqual(entry_part(row), opened)
        self.assertEqual({k: row[k] for k in EXCHANGE_KEYS},
                         {'leverage': 15, 'margin_mode': 'cross', 'liquidation_price': 80.0, 'exchange_qty': 0.2,
                          'exchange_seen_ms': t + 100, 'qty_consistent': 1})
        # 轮前没读到这笔仓、也没有账户设置：交易所值沿用上一次；数量不一致 → 0
        third = rig.ctx(qty_check={('SA/USDT', 'long'): False})
        self.sync(third, 'SA/USDT', view(), view(), False, digest())
        row = rig.position('SA/USDT')
        self.assertEqual(entry_part(row), opened)
        self.assertEqual({k: row[k] for k in EXCHANGE_KEYS},
                         {'leverage': 15, 'margin_mode': 'cross', 'liquidation_price': 80.0, 'exchange_qty': 0.2,
                          'exchange_seen_ms': t + 100, 'qty_consistent': 0})
        # 没读到这笔仓、有本币账户设置：杠杆取设置，保证金模式设置里没有就沿用；没核对 → None
        fourth = rig.ctx(symbol_config={'SA/USDT': {'leverage': 7, 'margin_mode': None}})
        self.sync(fourth, 'SA/USDT', view(), view(), False, digest())
        row = rig.position('SA/USDT')
        self.assertEqual((row['leverage'], row['margin_mode'], row['qty_consistent']), (7, 'cross', None))
        # 演练的轮前读到（只有交易所数量和时刻）：其余为空
        fifth = rig.ctx(account_ext={('SA/USDT', 'long'): {'exchange_qty': 0.2, 'exchange_seen_ms': t + 200}})
        self.sync(fifth, 'SA/USDT', view(), view(), False, digest())
        row = rig.position('SA/USDT')
        self.assertEqual({k: row[k] for k in EXCHANGE_KEYS},
                         {'leverage': None, 'margin_mode': None, 'liquidation_price': None, 'exchange_qty': 0.2,
                          'exchange_seen_ms': t + 200, 'qty_consistent': None})
        self.assertEqual(entry_part(row), opened)
        # 账本里本来没有这笔仓的行（不是本次出现）：开仓字段全空
        sixth = rig.ctx()
        self.sync(sixth, 'SZ/USDT', view(), view(), False, digest())
        self.assertEqual(entry_part(rig.position('SZ/USDT')), dict.fromkeys(ENTRY_KEYS))
        self.assertEqual(rig.ledger.errors, 0)

    def test_03_field_function_errors_only_blank_the_new_fields(self):
        """E3-V-5（R-25 ② / R-26 ① 补做）：_position_entry_fields、_position_exchange_fields 各经 _safe(default={})；
        其中一个抛错时只让它那一组新字段为空，基础整行（数量、开仓价、止损）与止损历史照写，另一组照常。"""
        rig = self.rig
        t = rig.clock()
        for name, symbol in (('_position_entry_fields', 'SF/USDT'), ('_position_exchange_fields', 'SG/USDT')):
            ctx = rig.ctx(notional_table={symbol: 20.0}, settings_version=5,
                          symbol_config={symbol: {'leverage': 12, 'margin_mode': 'isolated'}})
            with mock.patch.object(D.Dispatcher, name, side_effect=RuntimeError('injected')) as broken:
                self.sync(ctx, symbol, None, view(), True, digest(
                    (t - 2000, 'signal', {'signal': 'LONG', 'source': 'cross'}),
                    (t - 1000, 'open', {'side': 'long', 'price': 100.0, 'order_id': 555})))
            self.assertEqual(broken.call_count, 1, name)
            row = rig.position(symbol)
            self.assertIsNotNone(row, name)
            self.assertEqual((row['amount'], row['entry_price'], row['entry_ms'], row['stop_price'],
                              row['stop_order_id'], row['kline_cycle_count'], row['origin']),
                             (0.2, 100.0, NOW - HOUR, 95.0, 'S1', 1, 'strategy'), name)
            history = ro_rows(rig.db, 'SELECT stop_price FROM stop_history WHERE symbol = ?', (symbol,))
            self.assertEqual([h['stop_price'] for h in history], [95.0], name)
            if name == '_position_entry_fields':
                self.assertEqual(entry_part(row), dict.fromkeys(ENTRY_KEYS))
                self.assertEqual((row['leverage'], row['margin_mode']), (12, 'isolated'))
            else:
                self.assertEqual((row['entry_order_id'], row['entry_reason'], row['notional_usdt']),
                                 ('555', 'signal', 20.0))
                self.assertEqual({k: row[k] for k in EXCHANGE_KEYS}, dict.fromkeys(EXCHANGE_KEYS))
        self.assertEqual(rig.ledger.errors, 0)


class S2R50bEndToEnd(unittest.TestCase):
    """演练端到端（原策略经原入口，装了外包层）：开仓 → 之后各轮带上 → 反手。"""
    maxDiff = None

    def test_01_open_carry_reverse(self):
        eng = REngine('s2r50', ('RA', 'RB'), settings={'trade_notional_by_symbol': {'RAUSDT': 20}})
        eng.start()
        try:
            prepare_short(eng, 'RA')
            eng.sim.set_path('RBUSDT', TF_S, 'down')
            eng.sim.set_path('RBUSDT', TF_L, 'up')
            seeded = eng.cycle('stopped')
            self.assertEqual((seeded['errors'], seeded['opens']), (0, 0), seeded)
            cross_down_to(eng, 'RA', 100.0)
            eng.cross_up('RB')
            opened = eng.cycle('running')
            self.assertEqual((opened['errors'], opened['opens']), (0, 2), opened)
            version = eng.version
            opens = {o['symbol']: o for o in eng.orders_of(opened['cycle_id'], category='open')}
            positions = eng.positions()
            ra, rb = positions['RA/USDT'], positions['RB/USDT']
            self.assertEqual((ra['side'], ra['amount'], rb['side'], rb['amount']), ('short', 0.2, 'long', 0.1))
            self.assertEqual({k: ra[k] for k in ENTRY_KEYS if k != 'signal_ms'},
                             {'entry_order_id': str(opens['RA/USDT']['exchange_order_id']),
                              'entry_cycle_id': opened['cycle_id'], 'entry_reason': 'signal', 'notional_usdt': 20.0,
                              'settings_version': version})
            self.assertEqual((rb['entry_reason'], rb['notional_usdt'], rb['entry_order_id']),
                             ('signal', 10.0, str(opens['RB/USDT']['exchange_order_id'])))
            for row in (ra, rb):
                self.assertTrue(opened['started_ms'] <= row['signal_ms'] <= row['updated_ms'], row)
                # 本轮新开：轮前没读到这笔仓；演练没有账户设置
                self.assertEqual({k: row[k] for k in EXCHANGE_KEYS}, dict.fromkeys(EXCHANGE_KEYS))
            opened_ra = entry_part(ra)
            # 下一轮（没有新信号）：开仓字段原样带上；交易所数量和时刻取演练账簿，杠杆等为空
            managed = eng.cycle('running')
            self.assertEqual((managed['errors'], managed['opens'], managed['closes']), (0, 0, 0), managed)
            ra = eng.positions()['RA/USDT']
            self.assertEqual(entry_part(ra), opened_ra)
            self.assertEqual((ra['exchange_qty'], ra['leverage'], ra['margin_mode'], ra['liquidation_price']),
                             (0.2, None, None, None))
            self.assertIsNotNone(ra['exchange_seen_ms'])
            self.assertIn(ra['qty_consistent'], (None, 1))      # 记录刚写过的那一轮按竞态规则不判（墙上时间）
            # 改设置（版本加一）：已有持仓的设置版本、金额不变
            eng.set(trade_notional_usdt=12)
            changed = eng.cycle('running')
            self.assertEqual(changed['opens'], 0, changed)
            self.assertEqual(entry_part(eng.positions()['RA/USDT']), opened_ra)
            # 反手：平空（逐笔带上开仓字段）→ 开多（entry_reason=reverse）
            reverse_up_to(eng, 'RA', 100.0)
            rev = eng.cycle('running')
            self.assertEqual(eng.symbol_rows(rev['cycle_id'])['RA/USDT']['action'], 'reverse')
            trades = eng.trades('RA')
            self.assertEqual(len(trades), 1, trades)
            trade = trades[0]
            self.assertEqual((trade['side'], trade['exit_reason'], trade['mode'], trade['pnl_is_estimate']),
                             ('short', 'reverse', 'dry', 1))
            self.assertEqual(entry_part(trade), opened_ra)
            self.assertEqual((trade['timeframe_short'], trade['timeframe_long'], trade['entry_leverage'],
                              trade['entry_margin_mode']), (TF_S, TF_L, None, None))
            self.assertEqual((trade['exit_cycle_id'], trade['est_exit_price'], trade['est_gross_pnl'],
                              trade['cost_note']), (rev['cycle_id'], trade['exit_price'], trade['gross_pnl'],
                                                    'dry_estimate'))
            self.assertIsNotNone(trade['exit_price'])
            self.assertEqual({k: trade[k] for k in COST_COLUMNS}, dict.fromkeys(COST_COLUMNS))
            new_open = eng.orders_of(rev['cycle_id'], 'RA', 'open')
            self.assertEqual(len(new_open), 1)
            ra_long = eng.positions()['RA/USDT']
            self.assertEqual((ra_long['side'], ra_long['entry_reason'], ra_long['entry_order_id'],
                              ra_long['entry_cycle_id'], ra_long['notional_usdt'], ra_long['settings_version']),
                             ('long', 'reverse', str(new_open[0]['exchange_order_id']), rev['cycle_id'], 20.0,
                              eng.version))
            # 演练：资金费不读、成本不算
            self.assertIsNone(eng.state('funding_checked_ms'))
            self.assertEqual(eng.count('funding'), 0)
            self.assertEqual(eng.sim.writes, [])
            write_evidence('s2r50_e2e.json', {'trade': trade, 'position': ra_long})
        finally:
            eng.close()


# ====================================================================================================== S2-T-51
class S2R51TradeFields(unittest.TestCase):
    """调度器 _add_trade：开仓字段、exit_cycle_id、est_*、cost_note；真实模式外部平仓登记回补起点（约定 §3 E3-1）。"""
    maxDiff = None

    @staticmethod
    def previous_row(rig, symbol, entry_ms):
        rig.ledger.upsert_position({
            'symbol': symbol, 'side': 'long', 'program': 'short', 'amount': 0.5, 'entry_price': 100.0,
            'entry_ms': entry_ms, 'origin': 'strategy', 'timeframe_short': TF_S, 'timeframe_long': TF_L,
            'entry_order_id': 'E1', 'entry_cycle_id': 4, 'entry_reason': 'signal', 'signal_ms': entry_ms - 100,
            'notional_usdt': 50.0, 'settings_version': 3, 'leverage': 12, 'margin_mode': 'cross',
            'liquidation_price': 60.0, 'exchange_qty': 0.5, 'exchange_seen_ms': entry_ms + 1, 'qty_consistent': 1})

    def test_01_dry_signal_close(self):
        rig = Rig('s2r51_dry', mode='dry')
        try:
            t = rig.clock()
            self.previous_row(rig, 'TA/USDT', t - HOUR)
            ctx = rig.ctx()
            rig.disp._add_trade(ctx, 'TA/USDT', view(amount=0.5, entry_ms=t - HOUR), digest(
                (t - 2000, 'signal', {'signal': 'CLOSE_LONG'}),
                (t - 1000, 'close', {'side': 'long', 'price': 103.0, 'reason': 'signal', 'order_id': 77})), t)
            trade = rig.trades('TA/USDT')[0]
            self.assertEqual((trade['exit_reason'], trade['exit_order_id'], trade['exit_price'], trade['exit_ms'],
                              trade['mode']), ('signal', '77', 103.0, t - 1000, 'dry'))
            self.assertAlmostEqual(trade['gross_pnl'], 1.5, places=9)
            self.assertEqual((trade['est_exit_price'], trade['est_gross_pnl'], trade['cost_note'],
                              trade['exit_cycle_id'], trade['pnl_is_estimate'], trade['fee']),
                             (103.0, trade['gross_pnl'], 'dry_estimate', ctx.cycle_id, 1, None))
            self.assertEqual(entry_part(trade),
                             {'entry_order_id': 'E1', 'entry_cycle_id': 4, 'entry_reason': 'signal',
                              'signal_ms': t - HOUR - 100, 'notional_usdt': 50.0, 'settings_version': 3})
            self.assertEqual((trade['timeframe_short'], trade['timeframe_long'], trade['entry_leverage'],
                              trade['entry_margin_mode']), (TF_S, TF_L, 12, 'cross'))
            self.assertEqual({k: trade[k] for k in COST_COLUMNS}, dict.fromkeys(COST_COLUMNS))
            self.assertEqual(rig.marks(), {})                       # 演练从不登记回补
        finally:
            rig.close()

    def test_02_live_external_close_notes_the_backfill_start(self):
        rig = Rig('s2r51_live', mode='live')
        try:
            t = rig.clock()
            cases = (('TB/USDT', t - 2 * HOUR, t - 2 * HOUR - MIN),          # 起点 = entry_ms − 60 秒
                     ('TC/USDT', t - 10 * DAY, t - 7 * DAY - MIN),           # 最多往回 7 天
                     ('TD/USDT', None, t - 7 * DAY - MIN))                   # 开仓时刻不知道：7 天
            for symbol, entry_ms, _since in cases:
                if entry_ms is not None:
                    self.previous_row(rig, symbol, entry_ms)
                ctx = rig.ctx()
                rig.disp._add_trade(ctx, symbol, view(amount=0.5, entry_ms=entry_ms, stop_price=96.0),
                                    digest((t - 1000, 'signal', {'signal': None})), t)
                trade = rig.trades(symbol)[0]
                self.assertEqual((trade['exit_reason'], trade['exit_price'], trade['est_exit_price'],
                                  trade['cost_note'], trade['exit_cycle_id'], trade['mode']),
                                 ('external', 96.0, 96.0, 'estimate', ctx.cycle_id, 'live'))
            self.assertEqual(rig.marks(), {s: since for s, _e, since in cases})
            # 止损平仓（有平仓事件）：_add_trade 不另登记
            ctx = rig.ctx()
            rig.disp._add_trade(ctx, 'TE/USDT', view(amount=0.5), digest(
                (t - 1000, 'stop_close', {'side': 'long', 'price': 95.0, 'order_id': 88})), t)
            self.assertNotIn('TE/USDT', rig.marks())
            self.assertEqual(rig.trades('TE/USDT')[0]['cost_note'], 'estimate')
        finally:
            rig.close()


# ====================================================================================================== S2-T-52
class S2R52CommandCloses(unittest.TestCase):
    """演练端到端：指令部分平仓、整仓平仓后扩展列不丢（约定 §3 E3-1 末段）。"""
    maxDiff = None

    def test_01_partial_then_full_close(self):
        eng = REngine('s2r52', ('PA', 'PB'))
        eng.start()
        try:
            eng.arm_and_seed()
            eng.cross_up('PA', 'PB')
            opened = eng.cycle('running')
            self.assertEqual(opened['opens'], 2, opened)
            managed = eng.cycle('running')
            self.assertEqual((managed['errors'], managed['opens']), (0, 0), managed)
            pa = eng.positions()['PA/USDT']
            self.assertEqual((pa['entry_reason'], pa['entry_cycle_id'], pa['exchange_qty']),
                             ('signal', opened['cycle_id'], 0.1))
            # 部分平仓：开仓字段与交易所值原样带上，交易所数量和数量核对结果置空
            _op, ack, finished = eng.run_command('partial_close', symbol='PA/USDT', fraction=0.5)
            self.assertEqual((finished, ack['status']), (1, 'ok'), ack)
            self.assertEqual(ack['per_position'][0]['result'], 'partially_closed', ack)
            after = eng.positions()['PA/USDT']
            self.assertAlmostEqual(after['amount'], 0.05, places=9)
            self.assertEqual(entry_part(after), entry_part(pa))
            kept = ('leverage', 'margin_mode', 'liquidation_price', 'exchange_seen_ms')
            self.assertEqual({k: after[k] for k in kept}, {k: pa[k] for k in kept})
            self.assertEqual((after['exchange_qty'], after['qty_consistent']), (None, None))
            trade = eng.trades('PA')
            self.assertEqual(len(trade), 1, trade)
            trade = trade[0]
            self.assertAlmostEqual(trade['amount'], 0.05, places=9)
            self.assertEqual(entry_part(trade), entry_part(pa))
            self.assertEqual((trade['exit_reason'], trade['exit_cycle_id'], trade['est_exit_price'],
                              trade['est_gross_pnl'], trade['cost_note'], trade['timeframe_short']),
                             ('web_command', None, trade['exit_price'], trade['gross_pnl'], 'dry_estimate', TF_S))
            # 下一轮：开仓字段仍在，交易所数量重新取演练账簿
            again = eng.cycle('running')
            self.assertEqual(again['errors'], 0, again)
            pa2 = eng.positions()['PA/USDT']
            self.assertEqual(entry_part(pa2), entry_part(pa))
            self.assertAlmostEqual(pa2['exchange_qty'], 0.05, places=9)
            # 整仓平仓（指令）：逐笔带上开仓字段，没有轮次
            pb = eng.positions()['PB/USDT']
            _op, ack, finished = eng.run_command('close_one', symbol='PB/USDT', side='long')
            self.assertEqual((finished, ack['status']), (1, 'ok'), ack)
            trade = eng.trades('PB')[0]
            self.assertEqual(entry_part(trade), entry_part(pb))
            self.assertEqual((trade['exit_reason'], trade['exit_cycle_id'], trade['cost_note'],
                              trade['entry_leverage']), ('web_command', None, 'dry_estimate', None))
            self.assertNotIn('PB/USDT', eng.positions())
            write_evidence('s2r52_e2e.json', {'partial_trade': eng.trades('PA'), 'close_trade': eng.trades('PB')})
        finally:
            eng.close()


# ====================================================================================================== S2-T-53
class S2R53Unrecorded(unittest.TestCase):
    maxDiff = None

    def test_01_crash_window_after_restart(self):
        """删状态文件、留账本行后重启（新的引擎对象、同一本账本和状态目录）：补记 unrecorded 一笔 + 事件。"""
        bases = ('CA', 'CB', 'CC', 'CD')
        eng = REngine('s2r53', bases)
        eng.start()
        try:
            eng.arm_and_seed()
            eng.cross_up(*bases)
            opened = eng.cycle('running')
            self.assertEqual(opened['opens'], 4, opened)
            rows = eng.positions()
            # CA：平仓单已经发出（池记了平仓订单事件）、状态已清，逐笔还没记就崩溃了
            order = eng.book_close('CA')
            close_event = eng.rows("SELECT * FROM order_event WHERE symbol = 'CA/USDT' AND category = 'close'")
            self.assertEqual(len(close_event), 1)
            close_event = close_event[0]
            self.assertEqual((close_event['result'], close_event['position_side']), ('dry', 'LONG'))
            self.assertEqual(str(close_event['exchange_order_id']), str(order['id']))
            self.assertIsNotNone(close_event['avg_price'])
            eng.drop_state('CA')
            # CB：指令线程已经记了逐笔、还没删账本行就崩溃了
            eng.ledger.add_trade({'symbol': 'CB/USDT', 'side': 'long', 'program': 'short', 'model': 'm1',
                                  'origin': 'strategy', 'amount': 0.1, 'entry_price': 100.0,
                                  'entry_ms': rows['CB/USDT']['entry_ms'], 'exit_price': 101.0,
                                  'exit_ms': B.now_ms(), 'exit_reason': 'web_command', 'pnl_is_estimate': 1,
                                  'cost_note': 'dry_estimate'})
            eng.book_close('CB')
            eng.drop_state('CB')
            # CC：状态文件丢了，没有任何平仓订单事件
            eng.drop_state('CC')
            # CD：同上，并且已不在名单里（这一轮不处理它）→ _drop_stale_positions 那条路
            eng.drop_state('CD')
        finally:
            eng.close()
        restart = REngine('s2r53', bases, listed=('CA', 'CB', 'CC'), reset_state=False)
        restart.label = 's2r53_restart'
        restart.start()
        try:
            trades_before = len(restart.trades())
            summary = restart.cycle('stopped')
            self.assertEqual((summary['errors'], summary['opens'], summary['symbols']), (0, 0, 3), summary)
            new = restart.trades()[trades_before:]
            by = {t['symbol']: t for t in new}
            self.assertEqual(sorted(by), ['CA/USDT', 'CC/USDT', 'CD/USDT'])      # CB 已有逐笔：不重复
            self.assertEqual(len(new), 3)
            for symbol, trade in by.items():
                row = rows[symbol]
                self.assertEqual((trade['side'], trade['exit_reason'], trade['pnl_is_estimate'], trade['fee'],
                                  trade['cost_note'], trade['exit_cycle_id'], trade['origin'], trade['model'],
                                  trade['mode']),
                                 ('long', 'unrecorded', 1, None, 'unrecorded', summary['cycle_id'], 'strategy', 'm1',
                                  'dry'), symbol)
                self.assertEqual((trade['amount'], trade['entry_price'], trade['entry_ms']),
                                 (row['amount'], row['entry_price'], row['entry_ms']), symbol)
                self.assertEqual(entry_part(trade), entry_part(row), symbol)
                self.assertEqual((trade['timeframe_short'], trade['timeframe_long']), (TF_S, TF_L))
                self.assertEqual((trade['est_exit_price'], trade['est_gross_pnl'], trade['net_pnl']),
                                 (trade['exit_price'], trade['gross_pnl'], trade['gross_pnl']), symbol)
            # 有平仓订单事件：用它的均价、时刻、订单号
            ca = by['CA/USDT']
            self.assertEqual((ca['exit_price'], ca['exit_ms'], ca['exit_order_id']),
                             (close_event['avg_price'], close_event['ts_ms'], str(close_event['exchange_order_id'])))
            self.assertAlmostEqual(ca['gross_pnl'], (close_event['avg_price'] - rows['CA/USDT']['entry_price'])
                                   * rows['CA/USDT']['amount'], places=9)
            # 没有：平仓价、毛盈亏为空，时刻是补记的时刻
            for symbol in ('CC/USDT', 'CD/USDT'):
                trade = by[symbol]
                self.assertEqual((trade['exit_price'], trade['gross_pnl'], trade['exit_order_id']), (None, None, None))
                self.assertTrue(summary['started_ms'] <= trade['exit_ms'] <= summary['finished_ms'], trade)
            events = restart.rows("SELECT reason, symbol, detail, cycle_id FROM gate_event "
                                  "WHERE reason = 'unrecorded_exit' ORDER BY id")
            self.assertEqual(sorted((e['symbol'], e['detail'], e['cycle_id']) for e in events), [
                ('CA/USDT', 'side=long amount=0.1 exit_price=%.10g source=close_event:%d'
                 % (close_event['avg_price'], close_event['id']), summary['cycle_id']),
                ('CC/USDT', 'side=long amount=0.1 exit_price=- source=none', summary['cycle_id']),
                ('CD/USDT', 'side=long amount=0.1 exit_price=- source=none', summary['cycle_id'])])
            self.assertEqual([t['exit_reason'] for t in restart.trades('CB')], ['web_command'])
            self.assertEqual(sorted(restart.positions()), [])
            # 再跑一轮：不重复补记
            again = restart.cycle('stopped')
            self.assertEqual(again['errors'], 0, again)
            self.assertEqual(len(restart.trades()), trades_before + 3)
            self.assertEqual(restart.count('gate_event', "reason = 'unrecorded_exit'"), 3)
            write_evidence('s2r53_e2e.json', {'trades': new, 'events': events})
        finally:
            restart.close()

    def test_02_lookup_rules_and_live_backfill_start(self):
        """单元：get_position 为空（指令线程已处理）不补；has_trade 为真不补；真实模式登记回补起点。"""
        rig = Rig('s2r53_unit', mode='live')
        try:
            t = rig.clock()
            ctx = rig.ctx()
            rig.disp._add_unrecorded_trade(ctx, 'UA/USDT', 'long', t)          # 账本里没有这一行
            self.assertEqual((rig.trades(), rig.events()), ([], []))
            # entry_ms 为空：按 updated_ms − 60 秒以来有没有逐笔查重；回补起点 = 现在 − 7 天 − 60 秒
            rig.ledger.upsert_position({'symbol': 'UB/USDT', 'side': 'short', 'program': 'short', 'amount': 2.0,
                                        'entry_price': 10.0, 'entry_ms': None, 'origin': 'claimed',
                                        'updated_ms': t - 10 * MIN, 'entry_reason': 'claimed'})
            rig.ledger.add_trade({'symbol': 'UB/USDT', 'side': 'short', 'program': 'short', 'exit_ms': t - 12 * MIN,
                                  'exit_reason': 'signal', 'pnl_is_estimate': 1})     # 早于 updated_ms − 60 秒：不算
            rig.ledger.add_order_event({'symbol': 'UB/USDT', 'position_side': 'SHORT', 'category': 'close',
                                        'result': 'ok', 'avg_price': 9.5, 'exchange_order_id': 'C77',
                                        'ts_ms': t - 5 * MIN})
            rig.disp._add_unrecorded_trade(ctx, 'UB/USDT', 'short', t)
            trade = rig.trades('UB/USDT')[-1]
            self.assertEqual((trade['exit_reason'], trade['exit_price'], trade['exit_order_id'], trade['exit_ms'],
                              trade['origin'], trade['entry_reason'], trade['cost_note'], trade['mode']),
                             ('unrecorded', 9.5, 'C77', t - 5 * MIN, 'claimed', 'claimed', 'unrecorded', 'live'))
            self.assertAlmostEqual(trade['gross_pnl'], 1.0, places=9)               # 空头：(10 − 9.5) × 2
            self.assertEqual(rig.marks(), {'UB/USDT': t - 7 * DAY - MIN})
            self.assertEqual([e['detail'] for e in rig.events('unrecorded_exit')],
                             ['side=short amount=2 exit_price=9.5 source=close_event:1'])
            # 同一行再来一次：已经有了（exit_ms ≥ updated_ms − 60 秒），不重复
            rig.disp._add_unrecorded_trade(ctx, 'UB/USDT', 'short', t)
            self.assertEqual(len(rig.trades('UB/USDT')), 2)
            # entry_ms 不为空：同一 entry_ms 已有逐笔就不补；回补起点 = entry_ms − 60 秒
            rig.ledger.upsert_position({'symbol': 'UC/USDT', 'side': 'long', 'program': 'short', 'amount': 1.0,
                                        'entry_price': 10.0, 'entry_ms': t - HOUR, 'origin': 'strategy'})
            rig.disp._add_unrecorded_trade(ctx, 'UC/USDT', 'long', t)
            self.assertEqual(rig.marks()['UC/USDT'], t - HOUR - MIN)
            self.assertIsNone(rig.trades('UC/USDT')[0]['exit_order_id'])
            rig.disp._add_unrecorded_trade(ctx, 'UC/USDT', 'long', t)
            self.assertEqual(len(rig.trades('UC/USDT')), 1)
            self.assertEqual(len(rig.events('unrecorded_exit')), 2)
            self.assertEqual(rig.ledger.errors, 0)
        finally:
            rig.close()


# ====================================================================================================== S2-T-54
class S2R54ApplyCosts(unittest.TestCase):
    """apply_costs 各分支（真实账本，注入时钟；约定 §2.3、§3 E3-3）。每个用例一本新账本。"""
    maxDiff = None
    ENTRY_MS, EXIT_MS = NOW - 3 * HOUR, NOW - 10 * MIN

    def setUp(self):
        self.rig = Rig('s2r54_%s' % self._testMethodName, mode='live')
        self.ledger = self.rig.ledger

    def tearDown(self):
        self.assertEqual(self.ledger.errors, 0)
        self.rig.close()

    def trade(self, symbol, **kw):
        row = {'symbol': symbol, 'side': 'long', 'program': 'short', 'model': 'm1', 'origin': 'strategy',
               'amount': 0.5, 'entry_price': 100.0, 'entry_ms': self.ENTRY_MS, 'exit_price': 103.0,
               'exit_ms': self.EXIT_MS, 'exit_reason': 'signal', 'exit_order_id': 'X-' + symbol,
               'gross_pnl': 1.5, 'fee': None, 'net_pnl': 1.5, 'pnl_is_estimate': 1, 'mode': 'live',
               'entry_order_id': 'E-' + symbol, 'est_exit_price': 103.0, 'est_gross_pnl': 1.5, 'cost_note': 'estimate'}
        row.update(kw)
        return self.ledger.add_trade(row)

    def fill(self, symbol, order_id, side, amount, price, fee=0.0, asset='USDT', realized=0.0, ts=None,
             position_side='LONG'):
        self.ledger.add_fill({'exchange_trade_id': uuid.uuid4().hex, 'exchange_order_id': order_id,
                              'symbol': symbol, 'side': side, 'position_side': position_side, 'amount': amount,
                              'price': price, 'fee': fee, 'fee_asset': asset, 'realized_pnl': realized,
                              'ts_ms': self.EXIT_MS if ts is None else ts})

    def fills(self, symbol, entry_asset='USDT', exit_asset='USDT', entry_fee=(0.012, 0.008), exit_fee=0.0206):
        self.fill(symbol, 'E-' + symbol, 'buy', 0.3, 100.0, entry_fee[0], entry_asset, 0.0, self.ENTRY_MS)
        self.fill(symbol, 'E-' + symbol, 'buy', 0.2, 100.5, entry_fee[1], entry_asset, 0.0, self.ENTRY_MS + 5)
        self.fill(symbol, 'X-' + symbol, 'sell', 0.5, 103.0, exit_fee, exit_asset, 1.4, self.EXIT_MS)

    def apply(self, symbol=None, checked=NOW):
        return self.ledger.apply_costs(symbol, now_ms=NOW, funding_checked_ms=checked, retry_days=3)

    def test_01_complete_is_actual_net_is_gross_minus_fee_plus_funding(self):
        tid = self.trade('FA/USDT')
        self.fills('FA/USDT')
        self.ledger.add_funding_rows([
            {'tran_id': 'f1', 'symbol': 'FA/USDT', 'amount': -0.01, 'asset': 'USDT', 'ts_ms': self.ENTRY_MS + HOUR},
            {'tran_id': 'f2', 'symbol': 'FA/USDT', 'amount': 0.004, 'asset': 'USDT', 'ts_ms': self.EXIT_MS},   # 端点含
            {'tran_id': 'f3', 'symbol': 'FA/USDT', 'amount': -5.0, 'asset': 'USDT', 'ts_ms': self.ENTRY_MS - 1},
            {'tran_id': 'f4', 'symbol': 'ZZ/USDT', 'amount': -7.0, 'asset': 'USDT', 'ts_ms': self.ENTRY_MS + 1}])
        self.assertEqual(self.apply(), 1)
        t = self.rig.trade(tid)
        self.assertEqual((t['pnl_is_estimate'], t['cost_note'], t['fee_asset'], t['exit_price']),
                         (0, 'actual', 'USDT', 103.0))
        self.assertAlmostEqual(t['gross_pnl'], 1.4, places=9)
        self.assertAlmostEqual(t['entry_fill_price'], 100.2, places=9)
        self.assertAlmostEqual(t['entry_fee'], 0.02, places=9)
        self.assertAlmostEqual(t['exit_fee'], 0.0206, places=9)
        self.assertAlmostEqual(t['fee'], 0.0406, places=9)
        self.assertAlmostEqual(t['funding'], -0.006, places=9)
        self.assertAlmostEqual(t['net_pnl'], 1.4 - 0.0406 - 0.006, places=9)
        self.assertEqual((t['est_exit_price'], t['est_gross_pnl']), (103.0, 1.5))     # 记账时的估算原值不被覆盖
        self.assertEqual((t['amount'], t['entry_price']), (0.5, 100.0))
        self.assertEqual(self.apply(), 0)                                             # 没有再要改的

    def test_02_claimed_position_is_missing_entry_order(self):
        tid = self.trade('FB/USDT', entry_order_id=None, origin='claimed')
        self.fills('FB/USDT')
        self.assertEqual(self.apply('FB/USDT'), 1)
        t = self.rig.trade(tid)
        self.assertEqual((t['pnl_is_estimate'], t['cost_note'], t['fee'], t['entry_fee'], t['entry_fill_price'],
                          t['fee_asset']), (1, 'missing:entry_order', None, None, None, 'USDT'))
        self.assertAlmostEqual(t['net_pnl'], 1.4, places=9)                            # 净 = 毛（未扣费的估算口径）
        self.assertAlmostEqual(t['exit_fee'], 0.0206, places=9)                        # 已知的列照写
        self.assertEqual((t['exit_price'], t['funding']), (103.0, 0.0))

    def test_03_bnb_fees_and_mixed_fees(self):
        bnb = self.trade('FC/USDT')
        self.fills('FC/USDT', entry_asset='BNB', exit_asset='BNB', entry_fee=(0.00006, 0.00004), exit_fee=0.0002)
        mixed = self.trade('FD/USDT')
        self.fills('FD/USDT', entry_asset='USDT', exit_asset='BNB')
        zero_bnb = self.trade('FE/USDT')            # 手续费为 0 的那一份不算币种
        self.fills('FE/USDT', entry_asset='BNB', entry_fee=(0.0, 0.0))
        self.assertEqual(self.apply(), 3)
        t = self.rig.trade(bnb)
        self.assertEqual((t['fee_asset'], t['cost_note'], t['pnl_is_estimate'], t['fee']),
                         ('BNB', 'fee_not_usdt', 1, None))
        self.assertAlmostEqual(t['entry_fee'], 0.0001, places=12)
        self.assertAlmostEqual(t['exit_fee'], 0.0002, places=12)
        t = self.rig.trade(mixed)
        self.assertEqual((t['fee_asset'], t['entry_fee'], t['exit_fee'], t['cost_note'], t['pnl_is_estimate']),
                         ('MIXED', None, None, 'fee_not_usdt', 1))
        t = self.rig.trade(zero_bnb)
        self.assertEqual((t['fee_asset'], t['entry_fee'], t['cost_note'], t['pnl_is_estimate']),
                         ('USDT', 0.0, 'actual', 0))

    def test_04_funding_not_read_far_enough(self):
        tid = self.trade('FF/USDT')
        self.fills('FF/USDT')
        no_entry = self.trade('FG/USDT', entry_ms=None)
        self.fills('FG/USDT')
        self.assertEqual(self.apply(checked=None), 2)
        t = self.rig.trade(tid)
        self.assertEqual((t['cost_note'], t['pnl_is_estimate'], t['funding']), ('missing:funding', 1, None))
        self.assertEqual(self.apply(checked=self.EXIT_MS + MIN - 1), 0)                # 还差 1 毫秒
        self.assertEqual(self.rig.trade(tid)['cost_note'], 'missing:funding')
        self.assertEqual(self.apply(checked=self.EXIT_MS + MIN), 1)                     # 读到平仓之后 60 秒：齐了
        t = self.rig.trade(tid)
        self.assertEqual((t['cost_note'], t['pnl_is_estimate'], t['funding']), ('actual', 0, 0.0))
        self.assertEqual(self.rig.trade(no_entry)['cost_note'], 'missing:funding')      # 开仓时刻不知道

    def test_05_overlapping_holdings_or_non_usdt_funding_are_ambiguous(self):
        first = self.trade('FH/USDT')
        self.fills('FH/USDT')
        other = self.trade('FH/USDT', side='short', entry_ms=self.EXIT_MS - MIN, exit_ms=self.EXIT_MS + MIN,
                           exit_order_id='XO', entry_order_id='EO')                   # 另一方向、时间重叠
        earlier = self.trade('FH/USDT', entry_ms=self.ENTRY_MS - 5 * HOUR, exit_ms=self.ENTRY_MS - 4 * HOUR,
                             exit_order_id='XE', entry_order_id='EE')                 # 不重叠
        pos_overlap = self.trade('FI/USDT')
        self.fills('FI/USDT')
        self.ledger.upsert_position({'symbol': 'FI/USDT', 'side': 'short', 'program': 'short', 'amount': 1.0,
                                     'entry_ms': self.EXIT_MS - 30 * MIN})            # 本程序当前持仓与本笔重叠
        pos_after = self.trade('FJ/USDT')
        self.fills('FJ/USDT')
        self.ledger.upsert_position({'symbol': 'FJ/USDT', 'side': 'long', 'program': 'short', 'amount': 1.0,
                                     'entry_ms': self.EXIT_MS + 5 * MIN})             # 平仓之后才开的：不重叠
        bnb_funding = self.trade('FK/USDT')
        self.fills('FK/USDT')
        self.ledger.add_funding_rows([{'tran_id': 'b1', 'symbol': 'FK/USDT', 'amount': -0.001, 'asset': 'BNB',
                                       'ts_ms': self.ENTRY_MS + HOUR}])
        self.apply()
        for trade_id in (first, other, pos_overlap, bnb_funding):
            t = self.rig.trade(trade_id)
            self.assertIn('funding_ambiguous', t['cost_note'].split(','), t)
            self.assertEqual((t['pnl_is_estimate'], t['funding'], t['fee']), (1, None, None), t)
        self.assertNotIn('funding_ambiguous', self.rig.trade(earlier)['cost_note'].split(','))
        t = self.rig.trade(pos_after)
        self.assertEqual((t['cost_note'], t['pnl_is_estimate']), ('actual', 0))
        self.assertEqual(self.rig.trade(first)['cost_note'], 'funding_ambiguous')

    def test_06_older_than_retry_days_is_marked_stale_once(self):
        old = self.trade('FL/USDT', exit_ms=NOW - 3 * DAY - 1, entry_ms=NOW - 4 * DAY)
        legacy_old = self.trade('FM/USDT', exit_ms=NOW - 5 * DAY, entry_ms=NOW - 6 * DAY, cost_note=None,
                                est_exit_price=None, est_gross_pnl=None)
        dry_old = self.trade('FN/USDT', exit_ms=NOW - 5 * DAY, mode='dry', cost_note='dry_estimate')
        edge = self.trade('FO/USDT', exit_ms=NOW - 3 * DAY)                            # 恰在截止时刻：还在补算范围内
        self.assertEqual(self.apply('FL/USDT'), 0)                                     # 按币的那一遍不标 stale
        self.assertEqual(self.rig.trade(old)['cost_note'], 'estimate')
        self.assertEqual(self.apply(), 3)                                              # 两笔标 stale + 截止时刻那一笔补算
        self.assertEqual(self.rig.trade(old)['cost_note'], 'estimate,stale')
        self.assertEqual(self.rig.trade(legacy_old)['cost_note'], 'stale')
        self.assertEqual(self.rig.trade(dry_old)['cost_note'], 'dry_estimate')         # 演练行不碰
        self.assertNotIn('stale', self.rig.trade(edge)['cost_note'].split(','))
        self.assertEqual(self.apply(), 0)                                              # 不重复加
        self.assertEqual(self.rig.trade(old)['pnl_is_estimate'], 1)

    def test_07_legacy_row_gets_est_first_and_missing_fills(self):
        legacy = self.trade('FP/USDT', est_exit_price=None, est_gross_pnl=None, cost_note=None)
        self.fill('FP/USDT', 'X-FP/USDT', 'sell', 0.5, 104.0, 0.02, 'USDT', 1.9)
        no_exit = self.trade('FQ/USDT')                                                # 平仓订单查不到成交
        pnl_unknown = self.trade('FR/USDT')
        self.fill('FR/USDT', 'X-FR/USDT', 'sell', 0.5, 104.0, 0.02, 'USDT', None)      # 有成交但已实现盈亏为空
        no_exit_id = self.trade('FS/USDT', exit_order_id=None)
        no_entry_fill = self.trade('FT/USDT')                                          # 开仓订单查不到成交
        self.fill('FT/USDT', 'X-FT/USDT', 'sell', 0.5, 104.0, 0.02, 'USDT', 1.9)
        dry = self.trade('FU/USDT', mode='dry', cost_note='dry_estimate')
        self.fill('FU/USDT', 'X-FU/USDT', 'sell', 0.5, 104.0, 0.02, 'USDT', 1.9)
        self.apply()
        t = self.rig.trade(legacy)
        self.assertEqual((t['est_exit_price'], t['est_gross_pnl'], t['exit_price']), (103.0, 1.5, 104.0))
        self.assertAlmostEqual(t['gross_pnl'], 1.9, places=9)
        self.assertEqual(t['cost_note'], 'missing:entry_fill')
        for trade_id in (no_exit, pnl_unknown, no_exit_id):
            t = self.rig.trade(trade_id)
            self.assertTrue(t['cost_note'].startswith('missing:exit_fill'), t)
            self.assertEqual((t['exit_price'], t['gross_pnl'], t['net_pnl'], t['exit_fee']), (103.0, 1.5, 1.5, None))
        self.assertEqual(self.rig.trade(no_exit)['cost_note'], 'missing:exit_fill,missing:entry_fill')
        self.assertIsNone(self.rig.trade(no_exit)['fee_asset'])                        # 两边都不知道：不写币种
        t = self.rig.trade(no_entry_fill)
        self.assertEqual((t['cost_note'], t['entry_fill_price'], t['entry_fee'], t['fee_asset']),
                         ('missing:entry_fill', None, None, 'USDT'))
        t = self.rig.trade(dry)
        self.assertEqual((t['exit_price'], t['cost_note'], t['pnl_is_estimate']), (103.0, 'dry_estimate', 1))

    def test_08_markers_not_derived_from_fills_are_kept(self):
        """exit_kind_unknown（外部平仓订单类型没查到）、unrecorded（崩溃窗口补记）在重算后保留（实施解读，见报告）。"""
        unrecorded = self.trade('FV/USDT', exit_reason='unrecorded', cost_note='unrecorded')
        self.fills('FV/USDT')
        unknown = self.trade('FW/USDT', exit_reason='external', entry_order_id=None,
                             cost_note='estimate,exit_kind_unknown')
        self.fills('FW/USDT')
        self.apply()
        t = self.rig.trade(unrecorded)
        self.assertEqual((t['cost_note'], t['pnl_is_estimate']), ('actual,unrecorded', 0))
        self.assertEqual(self.rig.trade(unknown)['cost_note'], 'missing:entry_order,exit_kind_unknown')
        self.assertEqual(self.apply(), 0)


# ====================================================================================================== S2-T-55
class S2R55ExternalExit(unittest.TestCase):
    """外部平仓：成交回补之后配平仓成交、查订单类型（约定 §3 E3-3 _backfill、classify_external_exit）。"""
    maxDiff = None
    ENTRY_MS, EXIT_MS = NOW - 3 * HOUR, NOW - 10 * MIN

    def setUp(self):
        self.rig = Rig('s2r55_%s' % self._testMethodName, mode='live')

    def tearDown(self):
        self.rig.close()

    def external(self, symbol, **kw):
        row = {'symbol': symbol, 'side': 'long', 'program': 'short', 'model': 'm1', 'origin': 'strategy',
               'amount': 0.5, 'entry_price': 100.0, 'entry_ms': self.ENTRY_MS, 'exit_price': 96.0,
               'exit_ms': self.EXIT_MS, 'exit_reason': 'external', 'exit_order_id': None, 'gross_pnl': -2.0,
               'net_pnl': -2.0, 'pnl_is_estimate': 1, 'mode': 'live', 'entry_order_id': 'E-' + symbol,
               'est_exit_price': 96.0, 'est_gross_pnl': -2.0, 'cost_note': 'estimate'}
        row.update(kw)
        return self.rig.ledger.add_trade(row)

    def exchange_trades(self, symbol, stop_order='S1'):
        """交易所成交：开仓、止损单两笔成交、窗口外 / 方向不对 / 已属于别的逐笔的成交（成交号按币种加前缀，全表唯一）。"""
        market, tag = symbol + ':USDT', symbol.split('/')[0]
        self.rig.client.trades[market] = [
            ccxt_trade(tag + '-t1', 'E-' + symbol, 'buy', 'LONG', 0.5, 100.0, 0.02, 'USDT', 0.0, self.ENTRY_MS),
            ccxt_trade(tag + '-t2', stop_order, 'sell', 'LONG', 0.3, 96.2, 0.012, 'USDT', -1.14, self.EXIT_MS - 2 * MIN),
            ccxt_trade(tag + '-t3', stop_order, 'sell', 'LONG', 0.2, 95.9, 0.008, 'USDT', -0.82, self.EXIT_MS - MIN),
            ccxt_trade(tag + '-t4', 'OTHER-LATE', 'sell', 'LONG', 0.1, 95.0, 0.0, 'USDT', 0.0, self.EXIT_MS + 2 * MIN),
            ccxt_trade(tag + '-t5', 'WRONG-SIDE', 'buy', 'LONG', 0.1, 95.0, 0.0, 'USDT', 0.0, self.EXIT_MS - 3 * MIN),
            ccxt_trade(tag + '-t6', 'WRONG-PS', 'sell', 'SHORT', 0.1, 95.0, 0.0, 'USDT', 0.0, self.EXIT_MS - 3 * MIN),
            ccxt_trade(tag + '-t7', 'S0-' + tag, 'sell', 'LONG', 0.1, 95.0, 0.0, 'USDT', 0.0, self.EXIT_MS)]
        # S0：最晚的那一组，但已是别的逐笔的平仓单号
        self.rig.ledger.add_trade({'symbol': symbol, 'side': 'long', 'program': 'short', 'exit_order_id': 'S0-' + tag,
                                   'exit_reason': 'stop', 'exit_ms': self.ENTRY_MS - HOUR, 'pnl_is_estimate': 0,
                                   'mode': 'live'})

    def test_01_stop_market_matched_and_costed(self):
        rig = self.rig
        tid = self.external('XA/USDT')
        self.exchange_trades('XA/USDT')
        rig.client.orders['S1'] = {'orderId': 1, 'origType': 'STOP_MARKET', 'type': 'MARKET', 'clientOrderId': 'x'}
        rig.disp.note_orders('XA/USDT', self.ENTRY_MS - MIN)
        rig.disp._backfill(rig.client, 'XA/USDT')
        self.assertEqual([c for c in rig.client.calls if c[0] == 'read_order'], [('read_order', 'XA/USDT', 'S1')])
        t = rig.trade(tid)
        self.assertEqual((t['exit_reason'], t['exit_order_id']), ('external_stop', 'S1'))
        self.assertAlmostEqual(t['exit_price'], (0.3 * 96.2 + 0.2 * 95.9) / 0.5, places=9)
        self.assertAlmostEqual(t['gross_pnl'], -1.96, places=9)
        self.assertAlmostEqual(t['exit_fee'], 0.02, places=9)
        self.assertAlmostEqual(t['entry_fee'], 0.02, places=9)
        self.assertEqual((t['cost_note'], t['pnl_is_estimate'], t['est_exit_price']), ('missing:funding', 1, 96.0))
        self.assertNotIn('XA/USDT', rig.marks())                                     # 查完了：记号删掉
        self.assertEqual(rig.ledger.external_exit_candidates('XA/USDT'), [])           # 已配上的不再是候选
        self.assertEqual(rig.ledger.errors, 0)

    def test_02_liquidation_adl_other_and_unknown(self):
        rig = self.rig
        cases = {'XB/USDT': ({'type': 'MARKET', 'clientOrderId': 'autoclose-1234'}, 'external_liquidation', False),
                 'XC/USDT': ({'origType': 'LIQUIDATION'}, 'external_liquidation', False),
                 'XD/USDT': ({'type': 'MARKET', 'clientOrderId': 'adl_autoclose-9'}, 'external_adl', False),
                 'XE/USDT': ({'type': 'MARKET', 'clientOrderId': 'web_manual'}, 'external_other', False),
                 'XF/USDT': (ccxt.ExchangeNotAvailable('503'), 'external', True),
                 'XG/USDT': (None, 'external', True)}                                 # 查不到（-2013）
        ids = {}
        for symbol, (answer, _reason, _unknown) in cases.items():
            ids[symbol] = self.external(symbol)
            self.exchange_trades(symbol, stop_order='S-' + symbol)
            if answer is not None:
                rig.client.orders['S-' + symbol] = answer
            rig.disp.note_orders(symbol, self.ENTRY_MS - MIN)
            rig.disp._backfill(rig.client, symbol)
        for symbol, (_answer, reason, unknown) in cases.items():
            t = rig.trade(ids[symbol])
            self.assertEqual((t['exit_reason'], t['exit_order_id']), (reason, 'S-' + symbol), symbol)
            self.assertEqual('exit_kind_unknown' in t['cost_note'].split(','), unknown, (symbol, t['cost_note']))
            self.assertAlmostEqual(t['gross_pnl'], -1.96, places=9)                     # 成本照常补算
        self.assertEqual(rig.marks(), {})
        self.assertEqual(rig.ledger.errors, 0)
        # 模块级的归类函数
        self.assertEqual(D.classify_external_exit({'type': 'STOP_MARKET'}), 'external_stop')
        self.assertEqual(D.classify_external_exit({'origType': 'stop_market', 'type': 'MARKET'}), 'external_stop')
        self.assertEqual(D.classify_external_exit({'origType': 'MARKET', 'clientOrderId': 'autoclose-1'}),
                         'external_liquidation')
        self.assertEqual(D.classify_external_exit({}), 'external_other')
        self.assertEqual(D.classify_external_exit(None), 'external_other')

    def test_03_rate_limited_keeps_the_mark_and_sends_nothing(self):
        rig = self.rig
        tid = self.external('XH/USDT')
        self.exchange_trades('XH/USDT', stop_order='S-XH')
        rig.client.orders['S-XH'] = {'origType': 'STOP_MARKET'}
        rig.disp.note_orders('XH/USDT', self.ENTRY_MS - MIN)
        rig.rate.note_limit(rig.clock(), 60)
        rig.disp._backfill(rig.client, 'XH/USDT')
        self.assertEqual(rig.client.count('read_order'), 0)
        self.assertEqual((rig.trade(tid)['exit_reason'], rig.trade(tid)['exit_order_id']), ('external', None))
        self.assertIn('XH/USDT', rig.marks())                                        # 留到下次
        # 查询那一次碰上限频：同样不算查不到
        rig.rate.until_ms = 0

        def read_and_limit(symbol, client_order_id=None, order_id=None):
            rig.rate.note_limit(rig.clock(), 60)
            raise ccxt.DDoSProtection('429')
        with mock.patch.object(rig.client, 'read_order', side_effect=read_and_limit):
            rig.disp._backfill(rig.client, 'XH/USDT')
        self.assertEqual((rig.trade(tid)['exit_reason'], rig.trade(tid)['exit_order_id']), ('external', None))
        self.assertNotIn('exit_kind_unknown', rig.trade(tid)['cost_note'].split(','))
        self.assertIn('XH/USDT', rig.marks())
        # 冷却结束：照常查、配上
        rig.rate.until_ms = 0
        rig.disp._backfill(rig.client, 'XH/USDT')
        self.assertEqual((rig.trade(tid)['exit_reason'], rig.trade(tid)['exit_order_id']), ('external_stop', 'S-XH'))
        self.assertNotIn('XH/USDT', rig.marks())

    def test_04_candidates_rules(self):
        rig = self.rig
        ledger = rig.ledger
        a = self.external('XI/USDT')
        b = self.external('XI/USDT', entry_ms=None)                  # 开仓时刻不知道：往回 7 天
        short = self.external('XI/USDT', side='short')
        dry = self.external('XI/USDT', mode='dry')
        has_exit = self.external('XI/USDT', exit_order_id='ALREADY')
        for n, order_id, side, ps, ts in ((1, 'S-A', 'sell', 'LONG', self.EXIT_MS - MIN),
                                          (2, 'S-B', 'sell', 'LONG', self.EXIT_MS - 30 * MIN),
                                          (3, 'S-SH', 'buy', 'SHORT', self.EXIT_MS - MIN)):
            ledger.add_fill({'exchange_trade_id': 'c%d' % n, 'exchange_order_id': order_id, 'symbol': 'XI/USDT',
                             'side': side, 'position_side': ps, 'amount': 0.5, 'price': 96.0, 'realized_pnl': -2.0,
                             'ts_ms': ts})
        found = ledger.external_exit_candidates('XI/USDT:USDT')
        # a 配最晚的 S-A；b 不能再配 S-A（同一次调用里已配给 a），配 S-B；空头配 buy/SHORT；演练行、已有平仓单号的不配
        self.assertEqual(found, [{'trade_id': a, 'order_id': 'S-A'}, {'trade_id': b, 'order_id': 'S-B'},
                                 {'trade_id': short, 'order_id': 'S-SH'}])
        self.assertNotIn(dry, [f['trade_id'] for f in found])
        self.assertNotIn(has_exit, [f['trade_id'] for f in found])
        # set_trade_exit：并进 cost_note，不重复
        ledger.set_trade_exit(a, 'S-A', 'external', note='exit_kind_unknown')
        ledger.set_trade_exit(a, 'S-A', 'external', note='exit_kind_unknown')
        self.assertEqual((rig.trade(a)['exit_order_id'], rig.trade(a)['cost_note']),
                         ('S-A', 'estimate,exit_kind_unknown'))
        self.assertEqual(ledger.errors, 0)


# ====================================================================================================== S2-T-56
class S2R56Funding(unittest.TestCase):
    """资金费流水（约定 §3 E3-3 _fetch_funding、_finish_cycle）。"""
    maxDiff = None

    @staticmethod
    def income(tran_id, time_ms, symbol='FAUSDT', amount='-0.001', asset='USDT'):
        return {'symbol': symbol, 'incomeType': 'FUNDING_FEE', 'income': amount, 'asset': asset, 'info': 'FUNDING_FEE',
                'time': time_ms, 'tranId': tran_id, 'tradeId': ''}

    def test_01_pages_dedupe_and_checked_only_when_complete(self):
        rig = Rig('s2r56_pages', mode='live')
        try:
            start = NOW - 7 * DAY
            base = start + 1000
            page1 = [self.income(1000 + i, base + min(i, 997) * 1000) for i in range(1000)]   # 最后 3 行同一毫秒
            same_ms = base + 997 * 1000
            page2 = page1[997:] + [self.income('bad1', same_ms, symbol='BTC_USDT'),
                                   self.income('bad2', same_ms, symbol='ETHBUSD')] + \
                [self.income(5000 + j, same_ms + (j + 1) * 1000, symbol='FBUSDT', amount='0.002') for j in range(495)]
            self.assertEqual(len(page2), 500)
            rig.client.pages = [page1, page2]
            rig.disp._fetch_funding(rig.client, 9)
            self.assertEqual([c[1:] for c in rig.client.calls if c[0] == 'read_income'],
                             [('FUNDING_FEE', start, 1000), ('FUNDING_FEE', same_ms, 1000)])
            rows = ro_rows(rig.db, 'SELECT tran_id, symbol, amount, asset, ts_ms, mode FROM funding ORDER BY id')
            self.assertEqual(len(rows), 1495)                                         # 重复的 3 行、换算不了的 2 行不入库
            self.assertEqual(rows[0], {'tran_id': '1000', 'symbol': 'FA/USDT', 'amount': -0.001, 'asset': 'USDT',
                                       'ts_ms': base, 'mode': 'live'})
            self.assertEqual(rows[-1]['symbol'], 'FB/USDT')
            self.assertEqual(rig.ledger.funding_checked_ms(), NOW)                     # 这一次读取发出前的时刻
            self.assertEqual(rig.events(), [])
            # 下一次从已入库的最大时刻 + 1 起
            rig.clock.advance(MIN)
            rig.disp._fetch_funding(rig.client, 10)
            self.assertEqual(rig.client.calls[-1][1:], ('FUNDING_FEE', same_ms + 495 * 1000 + 1, 1000))
            self.assertEqual(rig.ledger.funding_checked_ms(), NOW + MIN)
            self.assertEqual(rig.ledger.errors, 0)
        finally:
            rig.close()

    def test_02_incomplete_reads_do_not_write_checked(self):
        rig = Rig('s2r56_incomplete', mode='live')
        try:
            start = NOW - 7 * DAY
            rig.client.pages = [[self.income('p%d-%d' % (p, i), start + p * 10_000_000 + i + 1) for i in range(1000)]
                                for p in range(multi_cfg.FUNDING_MAX_CALLS + 1)]
            rig.disp._fetch_funding(rig.client, 1)
            self.assertEqual(rig.client.count('read_income'), multi_cfg.FUNDING_MAX_CALLS)   # 一轮最多这么多页
            self.assertIsNone(rig.ledger.funding_checked_ms())
            self.assertEqual(rig.events(), [])
        finally:
            rig.close()
        stuck = Rig('s2r56_stuck', mode='live')                      # 同一毫秒里超过一页：不再往下取，也不算读完
        try:
            at = NOW - 7 * DAY
            stuck.client.pages = [[self.income('s%d' % i, at) for i in range(1000)]]
            stuck.disp._fetch_funding(stuck.client, 1)
            self.assertEqual(stuck.client.count('read_income'), 1)
            self.assertIsNone(stuck.ledger.funding_checked_ms())
        finally:
            stuck.close()

    def test_03_failure_event_once_and_rate_limit(self):
        rig = Rig('s2r56_fail', mode='live')
        try:
            rig.client.pages = [ccxt.ExchangeNotAvailable('503'), ccxt.NetworkError('down'), [],
                                ccxt.RequestTimeout('t')]
            rig.disp._fetch_funding(rig.client, 1)
            rig.disp._fetch_funding(rig.client, 2)
            self.assertEqual([(e['reason'], e['symbol'], e['detail'], e['cycle_id']) for e in rig.events()],
                             [('funding_read_failed', None, 'ExchangeNotAvailable', 1)])     # 第二次失败不再写
            self.assertIsNone(rig.ledger.funding_checked_ms())
            rig.clock.advance(MIN)
            rig.disp._fetch_funding(rig.client, 3)                                    # 成功（空页）
            self.assertEqual(rig.ledger.funding_checked_ms(), NOW + MIN)
            rig.clock.advance(MIN)
            rig.disp._fetch_funding(rig.client, 4)                                    # 成功之后第一次失败：写
            self.assertEqual([e['detail'] for e in rig.events('funding_read_failed')],
                             ['ExchangeNotAvailable', 'RequestTimeout'])
            self.assertEqual(rig.ledger.funding_checked_ms(), NOW + MIN)              # 失败的这一轮不写
            calls = rig.client.count('read_income')
            rig.rate.note_limit(rig.clock(), 60)
            rig.disp._fetch_funding(rig.client, 5)                                    # 限频冷却期内不读
            self.assertEqual(rig.client.count('read_income'), calls)
        finally:
            rig.close()

    def test_04_dry_never_reads(self):
        rig = Rig('s2r56_dry', mode='dry')
        try:
            rig.client.pages = [[self.income(1, NOW - HOUR)]]
            rig.disp._fetch_funding(rig.client, 1)
            self.assertEqual(rig.client.count('read_income'), 0)
            self.assertIsNone(rig.ledger.funding_checked_ms())
        finally:
            rig.close()

    def test_05_finish_cycle_reads_funding_then_costs_only_live_with_positions_read(self):
        def finish(rig, account):
            ctx = rig.ctx()
            summary = {'started_ms': rig.clock(), 'note': None}
            rig.disp._finish_cycle(ctx, SimpleNamespace(ok=False), account, {'untracked': [], 'anomalies': []}, [],
                                   summary)

        account = {'positions': [], 'equity': 100.0, 'available': 100.0, 'gross': 0.0}
        rig = Rig('s2r56_finish', mode='live')
        try:
            tid = rig.ledger.add_trade({'symbol': 'FC/USDT', 'side': 'long', 'program': 'short', 'amount': 0.5,
                                        'entry_price': 100.0, 'entry_ms': NOW - 3 * HOUR, 'exit_ms': NOW - 2 * HOUR,
                                        'exit_price': 101.0, 'exit_order_id': 'X1', 'entry_order_id': 'E1',
                                        'gross_pnl': 0.5, 'net_pnl': 0.5, 'pnl_is_estimate': 1, 'mode': 'live',
                                        'cost_note': 'estimate'})
            for oid, side, price, realized in (('E1', 'buy', 100.0, 0.0), ('X1', 'sell', 101.0, 0.5)):
                rig.ledger.add_fill({'exchange_trade_id': oid, 'exchange_order_id': oid, 'symbol': 'FC/USDT',
                                     'side': side, 'position_side': 'LONG', 'amount': 0.5, 'price': price,
                                     'fee': 0.01, 'fee_asset': 'USDT', 'realized_pnl': realized})
            rig.client.pages = [[self.income(77, NOW - 150 * MIN, symbol='FCUSDT', amount='-0.003')]]
            finish(rig, dict(account, positions=None))                                # 轮前持仓没读到：不做
            self.assertEqual(rig.client.count('read_income'), 0)
            self.assertEqual(rig.trade(tid)['cost_note'], 'estimate')
            finish(rig, account)
            self.assertEqual(rig.client.count('read_income'), 1)
            t = rig.trade(tid)
            self.assertEqual((t['cost_note'], t['pnl_is_estimate']), ('actual', 0))
            self.assertAlmostEqual(t['funding'], -0.003, places=9)
            self.assertAlmostEqual(t['net_pnl'], 0.5 - 0.02 - 0.003, places=9)
        finally:
            rig.close()
        dry = Rig('s2r56_finish_dry', mode='dry')
        try:
            dry.client.pages = [[]]
            finish(dry, account)
            self.assertEqual(dry.client.count('read_income'), 0)
        finally:
            dry.close()
        # 扩展不可用的账本：两步都不做（不发请求）
        path = os.path.join(EV, 'unit', 's2r56_finish_noext.sqlite')
        with connection_factory(FailingAlter):
            broken = EngineLedger(path, 'live', Clock())
        self.assertFalse(broken.ext_ready)
        noext = Rig('s2r56_finish_noext', mode='live', ledger=broken)
        try:
            noext.client.pages = [[]]
            finish(noext, account)
            self.assertEqual(noext.client.count('read_income'), 0)
        finally:
            noext.close()

    def test_06_live_engine_cycle_reads_income_from_the_simulator(self):
        bases = ('LA', 'LB')
        sim = sim_multi.MultiSim(bases)
        now = B.now_ms()
        sim.income = [self.income(9001, now - HOUR, symbol='LAUSDT', amount='-0.0123'),
                      self.income(9002, now - 30 * MIN, symbol='LBUSDT', amount='0.0045'),
                      dict(self.income(9003, now - 20 * MIN, symbol='LAUSDT'), incomeType='COMMISSION')]
        eng = REngine('s2r56_live', bases, mode='live', sim=sim)
        eng.start()
        try:
            before = len(sim.requests)
            summary = eng.cycle('stopped')
            self.assertEqual((summary['errors'], summary['note']), (0, None), summary)
            paths = [(r['method'], r['path']) for r in sim.requests[before:]]
            self.assertIn(('GET', '/fapi/v1/income'), paths)
            self.assertEqual({m for m, _p in paths}, {'GET'})
            self.assertEqual(sim.writes, [])
            rows = eng.rows('SELECT tran_id, symbol, amount, asset, mode FROM funding ORDER BY tran_id')
            self.assertEqual(rows, [{'tran_id': '9001', 'symbol': 'LA/USDT', 'amount': -0.0123, 'asset': 'USDT',
                                     'mode': 'live'},
                                    {'tran_id': '9002', 'symbol': 'LB/USDT', 'amount': 0.0045, 'asset': 'USDT',
                                     'mode': 'live'}])
            checked = int(eng.state('funding_checked_ms'))
            self.assertTrue(summary['started_ms'] <= checked <= B.now_ms())
            # 下一轮：从已入库的最大时刻 + 1 起，没有新行
            again = eng.cycle('stopped')
            self.assertEqual(again['errors'], 0, again)
            self.assertEqual(eng.count('funding'), 2)
            self.assertGreaterEqual(int(eng.state('funding_checked_ms')), checked)
        finally:
            eng.close()

    def test_07_bad_answers_bad_rows_and_rate_limit_between_pages(self):
        """E3-V-4（R-25 ② / R-26 ① 补做）：① 回答不是列表 → 按读取失败处理（不写 funding_checked_ms、
        成功之后第一次失败写 funding_read_failed）；② 币能换算但 tranId / income / time 解析不了的行（以及不是字典的行）
        → 不入库、这一轮不写 funding_checked_ms（币种换算不了的行照旧只跳过）；③ 每页发出前复查限频冷却期，
        冷却中就返回（不写 funding_checked_ms、不算失败）。"""
        # ① 回答不是列表
        rig = Rig('s2r56_not_list', mode='live')
        try:
            rig.client.pages = [{'rows': []}, None, []]
            rig.disp._fetch_funding(rig.client, 1)
            self.assertIsNone(rig.ledger.funding_checked_ms())
            self.assertEqual([(e['reason'], e['detail'], e['cycle_id']) for e in rig.events()],
                             [('funding_read_failed', 'TypeError', 1)])
            rig.disp._fetch_funding(rig.client, 2)                                    # None 同样是失败，连续失败不再写
            self.assertIsNone(rig.ledger.funding_checked_ms())
            self.assertEqual(len(rig.events('funding_read_failed')), 1)
            rig.clock.advance(MIN)
            rig.disp._fetch_funding(rig.client, 3)                                    # 列表（空页）= 读完
            self.assertEqual(rig.ledger.funding_checked_ms(), NOW + MIN)
            self.assertEqual(rig.client.count('read_income'), 3)
            self.assertEqual(rig.ledger.errors, 0)
        finally:
            rig.close()
        # ② 坏行
        rig = Rig('s2r56_bad_rows', mode='live')
        try:
            at = NOW - HOUR
            no_tran = self.income('x', at + 3)
            del no_tran['tranId']
            page = [self.income('g1', at + 1),
                    self.income('b1', at + 2, amount='abc'),                         # income 解析不了
                    no_tran,                                                          # 没有 tranId
                    dict(self.income('b3', at + 4), time=None),                       # time 解析不了
                    dict(self.income('b4', at + 5), tranId=''),                       # tranId 为空
                    'not-a-row',                                                      # 不是字典
                    self.income('u1', at + 6, symbol='BTC_USDT')]                     # 币种换算不了：只跳过
            rig.client.pages = [page]
            rig.disp._fetch_funding(rig.client, 1)
            rows = ro_rows(rig.db, 'SELECT tran_id, symbol FROM funding ORDER BY id')
            self.assertEqual(rows, [{'tran_id': 'g1', 'symbol': 'FA/USDT'}])
            self.assertIsNone(rig.ledger.funding_checked_ms())                        # 有坏行：这一轮不算读完
            self.assertEqual(rig.events(), [])                                        # 不是读取失败
            # 只有换算不了的行：照旧判读完
            rig.clock.advance(MIN)
            rig.client.pages = [[self.income('u2', at + 7, symbol='ETHBUSD')]]
            rig.disp._fetch_funding(rig.client, 2)
            self.assertEqual(rig.ledger.funding_checked_ms(), NOW + MIN)
            self.assertEqual(rig.ledger.errors, 0)
        finally:
            rig.close()
        # ③ 页与页之间碰上限频（例如指令线程碰上 429）
        rig = Rig('s2r56_rate_between', mode='live')
        try:
            start = NOW - 7 * DAY
            rig.client.pages = [[self.income('r%d' % i, start + 1 + i) for i in range(1000)], []]
            plain = rig.client.read_income

            def limited(*args, **kwargs):
                page = plain(*args, **kwargs)
                rig.rate.note_limit(rig.clock(), 60)                                  # 这一页之后冷却期开始
                return page
            rig.client.read_income = limited
            rig.disp._fetch_funding(rig.client, 1)
            self.assertEqual(rig.client.count('read_income'), 1)                      # 第 2 页没有在冷却期内发出
            self.assertEqual(len(ro_rows(rig.db, 'SELECT id FROM funding')), 1000)       # 第 1 页照常入库
            self.assertIsNone(rig.ledger.funding_checked_ms())
            self.assertEqual(rig.events(), [])
            rig.client.read_income = plain
            rig.rate.until_ms = 0                                                     # 冷却期过了：下一轮接着读
            rig.disp._fetch_funding(rig.client, 2)
            self.assertEqual(rig.client.calls[-1][1:], ('FUNDING_FEE', start + 1000 + 1, 1000))
            self.assertEqual(rig.ledger.funding_checked_ms(), NOW)
            self.assertEqual(rig.ledger.errors, 0)
        finally:
            rig.close()


# ====================================================================================================== S2-T-57
class S2R57Compat(unittest.TestCase):
    maxDiff = None

    def test_01_apply_fills_to_trades_forwards_to_apply_costs(self):
        rig = Rig('s2r57_forward', mode='live')
        try:
            ledger = rig.ledger
            tid = ledger.add_trade({'symbol': 'GA/USDT', 'side': 'long', 'program': 'short', 'amount': 1.0,
                                    'entry_price': 10.0, 'entry_ms': NOW - 2 * HOUR, 'exit_ms': NOW - HOUR,
                                    'exit_price': 10.0, 'exit_order_id': 'X1', 'entry_order_id': 'E1',
                                    'gross_pnl': 0.0, 'net_pnl': 0.0, 'pnl_is_estimate': 1, 'mode': 'live'})
            for oid, side, price, realized in (('E1', 'buy', 10.0, 0.0), ('X1', 'sell', 11.0, 1.0)):
                ledger.add_fill({'exchange_trade_id': oid, 'exchange_order_id': oid, 'symbol': 'GA/USDT',
                                 'side': side, 'position_side': 'LONG', 'amount': 1.0, 'price': price,
                                 'fee': 0.01, 'fee_asset': 'USDT', 'realized_pnl': realized})
            with mock.patch.object(ledger, 'apply_costs', wraps=ledger.apply_costs) as costs:
                self.assertEqual(ledger.apply_fills_to_trades('GA/USDT'), 1)          # 资金费还没读：仍是估算
            costs.assert_called_once_with('GA/USDT', now_ms=NOW, funding_checked_ms=None)
            t = rig.trade(tid)
            self.assertEqual((t['pnl_is_estimate'], t['cost_note'], t['exit_price']), (1, 'missing:funding', 11.0))
            ledger.set_state('funding_checked_ms', NOW)                               # 转调时取 engine_state 里的值
            self.assertEqual(ledger.apply_fills_to_trades('GA/USDT'), 1)
            t = rig.trade(tid)
            self.assertEqual((t['pnl_is_estimate'], t['cost_note'], t['funding']), (0, 'actual', 0.0))
            self.assertAlmostEqual(t['net_pnl'], 0.98, places=9)
            self.assertEqual(ledger.apply_fills_to_trades('GA/USDT'), 0)
            self.assertEqual(ledger.errors, 0)
        finally:
            rig.close()

    def test_02_ledger_without_extension(self):
        path = os.path.join(EV, 'unit', 's2r57_noext.sqlite')
        with connection_factory(FailingAlter):
            ledger = EngineLedger(path, 'live', Clock())
        rig = Rig('s2r57_noext', mode='live', ledger=ledger)
        try:
            self.assertFalse(ledger.ext_ready)
            errors = ledger.errors
            self.assertEqual(errors, 1)                                               # 迁移那一次
            tid = ledger.add_trade({'symbol': 'GB/USDT', 'side': 'long', 'program': 'short', 'amount': 1.0,
                                    'entry_price': 10.0, 'entry_ms': NOW - 2 * HOUR, 'exit_ms': NOW - HOUR,
                                    'exit_price': 10.0, 'exit_reason': 'external', 'gross_pnl': 0.0,
                                    'net_pnl': 0.0, 'pnl_is_estimate': 1, 'mode': 'live'})
            ledger.add_fill({'exchange_trade_id': 'f1', 'exchange_order_id': 'S1', 'symbol': 'GB/USDT', 'side': 'sell',
                             'position_side': 'LONG', 'amount': 1.0, 'price': 9.0, 'fee': 0.01, 'fee_asset': 'USDT',
                             'realized_pnl': -1.0, 'ts_ms': NOW - HOUR - MIN})
            self.assertEqual(ledger.apply_costs('GB/USDT', now_ms=NOW, funding_checked_ms=NOW), 0)
            self.assertEqual(ledger.external_exit_candidates('GB/USDT'), [])
            ledger.set_trade_exit(tid, 'S1', 'external_stop')
            self.assertEqual((rig.trade(tid)['exit_reason'], rig.trade(tid)['exit_order_id']), ('external', None))
            self.assertEqual(ledger.errors, errors)                                   # 都不加账本错误次数
            # apply_fills_to_trades 走 _apply_fills_v1：平仓成交对上即 pnl_is_estimate=0
            vid = ledger.add_trade({'symbol': 'GB/USDT', 'side': 'long', 'program': 'short', 'amount': 1.0,
                                    'entry_price': 10.0, 'exit_ms': NOW - HOUR, 'exit_price': 10.0,
                                    'exit_order_id': 'S1', 'gross_pnl': 0.0, 'net_pnl': 0.0, 'pnl_is_estimate': 1,
                                    'mode': 'live'})
            with mock.patch.object(ledger, '_apply_fills_v1', wraps=ledger._apply_fills_v1) as v1:
                self.assertEqual(ledger.apply_fills_to_trades('GB/USDT'), 1)
            v1.assert_called_once_with('GB/USDT')
            t = rig.trade(vid)
            self.assertEqual((t['pnl_is_estimate'], t['exit_price'], t['gross_pnl'], t['fee']), (0, 9.0, -1.0, 0.01))
            # 调度器的成交回补在扩展不可用时同样走 v1（不查订单类型、不调 apply_costs）
            wid = ledger.add_trade({'symbol': 'GC/USDT', 'side': 'long', 'program': 'short', 'amount': 1.0,
                                    'entry_price': 10.0, 'exit_ms': NOW - HOUR, 'exit_price': 10.0,
                                    'exit_order_id': 'S2', 'gross_pnl': 0.0, 'net_pnl': 0.0, 'pnl_is_estimate': 1,
                                    'mode': 'live'})
            rig.client.trades['GC/USDT:USDT'] = [ccxt_trade('g1', 'S2', 'sell', 'LONG', 1.0, 12.0, 0.01, 'USDT', 2.0,
                                                            NOW - HOUR)]
            rig.disp.note_orders('GC/USDT', NOW - 2 * HOUR)
            with mock.patch.object(ledger, 'apply_costs', wraps=ledger.apply_costs) as costs:
                rig.disp._backfill(rig.client, 'GC/USDT')
            costs.assert_not_called()
            self.assertEqual(rig.client.count('read_order'), 0)
            t = rig.trade(wid)
            self.assertEqual((t['pnl_is_estimate'], t['exit_price'], t['gross_pnl']), (0, 12.0, 2.0))
            self.assertNotIn('GC/USDT', rig.marks())
            self.assertEqual(ledger.errors, errors)
        finally:
            rig.close()


if __name__ == '__main__':
    H.main(__file__)
