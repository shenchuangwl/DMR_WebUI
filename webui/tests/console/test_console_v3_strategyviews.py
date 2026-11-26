"""v3 W2-G4 纯逻辑 ``dmr_console.strategyviews``：策略页（当前策略、模型卡片、按模型绩效、关键参数、名单概况）与 K 线页摘要栏
（行情摘要、本合约持仓、近期成交、当前止损，以及 P-18d 未平仓持仓的止损线）。

只用 Decimal 做加减乘除；坏数据一律不抛异常；中文输出取内核原文或既有标签，英文输出没有汉字（内核原文除外）。
"""
from __future__ import annotations

import re
from datetime import timedelta, timezone
from decimal import Decimal

import pytest

from console_kit import START_MS, make_candles, make_position, make_stat_block, make_state
from dmr_console import labels as L
from dmr_console import strategyviews as S
from dmr_console import tradeviews as T
from dmr_console.i18n import locale_scope, tr
from dmr_console.link import LinkStatus
from dmr_console.state import build_status_bar

UTC7 = timezone(timedelta(hours=7))
CJK = re.compile(r"[　-〿㐀-䶿一-鿿＀-￯]")


def cfg(key: str, value, *, label: str = "", unit: str = "", group: str = "策略", **extra) -> dict:
    return {"key": key, "group": group, "label": label or key, "value": value, "default": value, "unit": unit, "choices": [],
            **extra}


CONFIG = [
    cfg("trade_notional_usdt", "10", label="单笔名义金额", unit="USDT", group="资金"),
    cfg("leverage", 2, label="杠杆", unit="倍", group="资金"),
    cfg("margin_mode", "isolated", label="保证金模式", group="资金", choices=["isolated", "cross"]),
    cfg("max_symbols", 30, label="持仓合约数上限", unit="个", group="资金"),
    cfg("timeframe_short", "15m", label="短周期（入场）"),
    cfg("timeframe_long", "1h", label="长周期（定方向）"),
    cfg("require_direction_match", True, label="名单方向与信号方向一致才开", group="名单"),
    cfg("daily_trade_limit", 50, label="日交易次数上限（模型级，只停模型 1 新开仓）", unit="次", group="风控"),
    cfg("takeover_symbols", [], label="接管清单", group="接管"),
    cfg("takeover_min_notional", "5", label="自动接管的名义金额下限", unit="USDT", group="接管"),
    cfg("takeover_max_notional", "200", label="自动接管的名义金额上限", unit="USDT", group="接管"),
    cfg("takeover_signal_exit", False, label="接管仓是否启用反向信号平仓", group="接管"),
    cfg("pending_remind_min", 30, label="待确认仓多久没处理就重复推送", unit="分钟", group="接管"),
    cfg("m3_form", "strategy_exec_ai_veto", label="模型 3 的形态", group="模型3"),
    cfg("m3_ai_tier", "off", label="AI 档", group="模型3"),
    cfg("m3_exec_tier", "paper", label="执行档", group="模型3"),
    cfg("m3_master_switch", False, label="模型 3 总闸", group="模型3"),
    cfg("m3_max_notional_usdt", "0", label="模型 3 资金上限", unit="USDT", group="模型3"),
    cfg("m3_max_symbols", 0, label="模型 3 持仓上限", unit="个", group="模型3"),
]


def by_model(*groups: tuple[str | None, dict]) -> dict:
    return {"overall": make_stat_block(count=6, net_pnl="12.345", win_rate="0.5"), "mixed": make_stat_block(count=0),
            "groups": [{"key": key, "stats": block} for key, block in groups]}


def bar_for(state) -> object:
    return build_status_bar(state, LinkStatus(), now_ms=START_MS, fetched_ms=START_MS, tz=UTC7)


def no_cjk(texts) -> list[str]:
    return [t for t in texts if isinstance(t, str) and CJK.search(t)]


# ------------------------------------------------------------------ 模型的名称、说明与状态

def test_model_names_and_taglines_come_from_labels_in_both_languages():
    for locale in ("zh-CN", "en-US"):
        with locale_scope(locale):
            for key in S.MODEL_KEYS:
                card = S.model_cards(make_state(), None, None)[S.MODEL_KEYS.index(key)]
                assert card.name == tr(L.TRADE_MODEL_LABELS[key])
                assert card.title == tr(L.MODEL_LABELS[key])
                assert card.title == f"{card.name} · {card.tagline}"  # 一句话说明正好是 labels 里「· 」后面那半句
                assert card.description and card.description != card.tagline
    with locale_scope("en-US"):
        cards = S.model_cards(make_state(), None, None)
        assert no_cjk(t for c in cards for t in (c.name, c.tagline, c.title, c.description, c.status_text)) == []


def test_the_status_badge_is_active_inactive_or_reserved():
    assert S.model_status("m1", "m1")[:2] == ("active", "生效中")
    assert S.model_status("m2", "m1")[:2] == ("inactive", "未生效")
    assert S.model_status("m3", "m1")[:2] == ("reserved", "预留")
    assert S.model_status("m3", "m3")[0] == "active"  # 预留的模型若真被设为生效，如实显示「生效中」
    assert S.model_status("m1", None)[0] == "inactive"
    tones = {S.model_status(k, "m1")[2] for k in S.MODEL_KEYS}
    assert len(tones) == 3  # 三种状态三种语气（颜色之外还有不同的文字）
    with locale_scope("en-US"):
        assert [S.model_status(k, "m2")[1] for k in S.MODEL_KEYS] == ["Inactive", "Active", "Reserved"]


def test_cards_follow_the_active_model_in_the_state():
    cards = S.model_cards(make_state(model={"active": "m2"}), None, None)
    assert [c.key for c in cards] == ["m1", "m2", "m3"]
    assert [c.status for c in cards] == ["inactive", "active", "reserved"]
    assert [c.status for c in S.model_cards(None, None, None)] == ["inactive", "inactive", "reserved"]  # 还没有状态


# ------------------------------------------------------------------ 按模型绩效

def test_performance_by_model_uses_the_stats_page_formatting():
    stats = by_model(("m1", make_stat_block(count=4, net_pnl="7.5", win_rate="0.5")),
                     ("m2", make_stat_block(count=2, net_pnl="-3.456", win_rate="0")), ("op", make_stat_block(count=9)))
    cards = {c.key: c for c in S.model_cards(make_state(), stats, None)}
    m1, m2, m3 = cards["m1"].perf, cards["m2"].perf, cards["m3"].perf
    assert (m1.count, m1.net, m1.win_rate, m1.net_tone, m1.has_trades) == ("4", "+7.50", "50.00%", "up", True)
    assert (m2.count, m2.net, m2.win_rate, m2.net_tone) == ("2", "-3.46", "0.00%", "down")
    assert m3.loaded and not m3.has_trades and m3.count == "0" and m3.net == "—"  # 没有这个模型的分组：0 笔
    expected = T.stats_group_rows([{"key": "m1", "stats": make_stat_block(count=4, net_pnl="7.5", win_rate="0.5")}], "model")[0]
    assert (m1.count, m1.net, m1.win_rate) == (expected["count"], expected["net_pnl"], expected["win_rate"])
    total = S.overall_perf(stats)
    assert (total.count, total.net, total.win_rate, total.net_tone) == ("6", "+12.35", "50.00%", "up")  # 合计取 overall（含手动）
    overall = T.stats_group_rows([{"key": None, "stats": stats["overall"]}], "model")[0]
    assert total.profit_loss_ratio == overall["profit_loss_ratio"]
    assert (total.wins, total.losses) == ("—", "—")  # 内核没给盈亏笔数：破折号
    counted = S.overall_perf({"overall": make_stat_block(wins=3, losses=1)})
    assert (counted.wins, counted.losses) == ("3", "1")


def test_controller_stats_are_reshaped_to_the_by_model_form():
    """控制器按统计页的四种分组各要一次，存成 {"overall", "mixed", "groups": {分组方式: [...]}}；策略页只取按模型那组。"""
    raw = by_model(("m1", make_stat_block(count=4, net_pnl="7.5", win_rate="0.5")))
    stored = {"overall": raw["overall"], "mixed": raw["mixed"], "groups": {"model": raw["groups"], "side": [{"key": "LONG"}]}}
    assert S.model_group_stats(stored) == {"overall": raw["overall"], "groups": raw["groups"]}
    assert S.model_group_stats(raw) == {"overall": raw["overall"], "groups": raw["groups"]}  # 内核原样的形状也认
    cards = S.model_cards(make_state(), S.model_group_stats(stored), None)
    assert cards[0].perf.count == "4" and cards[1].perf.count == "0"
    assert S.model_group_stats(None) is None and S.model_group_stats("x") is None
    assert S.model_group_stats({"groups": {"side": []}}) == {"overall": None, "groups": []}


def test_the_stats_scope_names_the_range_shared_with_the_stats_page():
    assert S.stats_scope({}, tz=UTC7) == S.stats_scope(None, tz=UTC7) == "全部成交"
    assert S.stats_scope({"since_ms": START_MS}, tz=UTC7) == "统计页所选范围：2025-10-09 15:53 – —"
    with locale_scope("en-US"):
        assert S.stats_scope({}, tz=UTC7) == "All trades"
        assert S.stats_scope({"since_ms": START_MS, "until_ms": START_MS}, tz=UTC7) == (
            "Range chosen on the Performance page: 2025-10-09 15:53 – 2025-10-09 15:53")


def test_performance_is_unknown_before_the_stats_arrive_and_survives_bad_data():
    perf = S.model_cards(make_state(), None, None)[0].perf
    assert not perf.loaded and perf.count == perf.net == perf.win_rate == "—" and perf.net_tone == "neutral"
    for bad in ({}, {"groups": "x"}, {"groups": [None, 3, {"key": "m1"}, {"key": "m1", "stats": "x"}]}, [], "x"):
        cards = S.model_cards(make_state(), bad, None)
        assert all(c.perf.loaded for c in cards) and cards[0].perf.net == "—"
    assert S.overall_perf(None).count == "—" and not S.overall_perf(None).loaded
    zero = S.model_cards(make_state(), by_model(("m1", make_stat_block(count=1, net_pnl="0.004"))), None)[0].perf
    assert zero.net == "+0.00" and zero.net_tone == "flat"  # 舍入成 0.00 用中性色（文字与统计页相同）


# ------------------------------------------------------------------ 关键参数

def test_key_parameters_are_the_model_related_config_items_in_kernel_order():
    cards = {c.key: c for c in S.model_cards(make_state(), None, CONFIG)}
    assert [p.key for p in cards["m1"].params] == ["trade_notional_usdt", "leverage", "margin_mode", "timeframe_short",
                                                   "timeframe_long", "require_direction_match", "daily_trade_limit"]
    assert [p.key for p in cards["m2"].params] == ["takeover_symbols", "takeover_min_notional", "takeover_max_notional",
                                                   "takeover_signal_exit", "pending_remind_min"]
    assert [p.key for p in cards["m3"].params] == ["m3_form", "m3_ai_tier", "m3_exec_tier", "m3_master_switch",
                                                   "m3_max_notional_usdt", "m3_max_symbols"]
    assert "max_symbols" not in {p.key for c in cards.values() for p in c.params}  # 全账户的项不进模型卡
    m1 = {p.key: p for p in cards["m1"].params}
    assert [(m1[k].label, m1[k].value) for k in ("trade_notional_usdt", "leverage", "margin_mode", "require_direction_match",
                                                  "daily_trade_limit")] == [
        ("单笔名义金额", "10 USDT"), ("杠杆", "2 倍"), ("保证金模式", "逐仓"), ("名单方向与信号方向一致才开", "是"),
        ("日交易次数上限（模型级，只停模型 1 新开仓）", "50 次")]
    assert m1["timeframe_short"].value == "15m" and all(p.kernel_label for p in cards["m1"].params)  # 中文：名称就是内核原文
    m2 = {p.key: p for p in cards["m2"].params}
    assert m2["takeover_symbols"].value == "（空）" and m2["takeover_signal_exit"].value == "否"
    assert m2["pending_remind_min"].value == "30 分钟"
    m3 = {p.key: p for p in cards["m3"].params}
    assert (m3["m3_ai_tier"].value, m3["m3_exec_tier"].value, m3["m3_form"].value) == ("关闭", "模拟盘", "strategy_exec_ai_veto")
    assert m3["m3_max_symbols"].value == "0 个"


def test_key_parameters_in_english_use_the_local_names_and_units():
    with locale_scope("en-US"):
        cards = {c.key: c for c in S.model_cards(make_state(), None, CONFIG)}
        m1 = {p.key: p for p in cards["m1"].params}
        assert (m1["leverage"].label, m1["leverage"].value, m1["leverage"].kernel_label) == ("Leverage", "2x", False)
        assert m1["margin_mode"].value == "Isolated" and m1["require_direction_match"].value == "Yes"
        assert m1["trade_notional_usdt"].value == "10 USDT" and m1["daily_trade_limit"].value == "50"
        assert {p.key: p.value for p in cards["m2"].params}["pending_remind_min"] == "30 min"
        texts = [t for c in cards.values() for p in c.params for t in (p.label, p.value)]
        assert no_cjk(texts) == []


def test_unknown_units_and_labels_fall_back_to_the_kernel_text():
    items = [cfg("leverage", 3, label="杠杆倍数（新）", unit="档"), {"key": "margin_mode"}, "junk", {"label": "无键"}]
    with locale_scope("en-US"):
        (lev, mode) = S.model_cards(make_state(), None, items)[0].params
    assert (lev.label, lev.kernel_label) == ("Leverage", False)  # 英文：已知的键用本地译名
    assert (lev.value, lev.kernel_value) == ("3 档", True)  # 内核新给的单位：原样透传并标为内核原文
    assert mode.value == "Not set"
    (lev_zh, _) = S.model_cards(make_state(), None, items)[0].params
    assert lev_zh.label == "杠杆倍数（新）" and lev_zh.kernel_label  # 中文：照旧优先内核原文
    assert [c.params for c in S.model_cards(make_state(), None, None)] == [(), (), ()]
    assert [c.params for c in S.model_cards(make_state(), None, {"items": 3})] == [(), (), ()]


# ------------------------------------------------------------------ 当前策略

def test_current_strategy_reads_the_active_model_gate_run_mode_suppressions_and_version():
    state = make_state(model={"active": "m1", "gate": "running", "version": 12,
                              "suppressions": [{"code": "reconcile_unknown", "label": "对账未知"},
                                               {"code": "clock_skew", "label": "时钟偏差"}],
                              "op_locks": [{"code": "switching", "label": "切换中", "owner": "admin"}],
                              "run_mode": {"code": "polling_degraded", "label": "仅轮询降级"}},
                       counts={"managed": 3})
    cur = S.current_strategy(state, bar_for(state))
    assert (cur.key, cur.name, cur.title) == ("m1", "模型 1", "模型 1 · 完全自动化量化交易")
    assert (cur.gate, cur.gate_tone, cur.gate_sub) == ("运行中", "ok", "托管中 3 个")
    assert (cur.run_mode, cur.run_mode_tone) == ("仅轮询降级", "warn")
    assert (cur.suppressions, cur.suppression_count, cur.suppressions_tone) == ("2 项", 2, "warn")
    assert cur.suppression_names == "对账未知、时钟偏差"
    assert (cur.op_locks, cur.op_locks_tone) == ("切换中", "warn") and cur.version == "12"
    with locale_scope("en-US"):
        en = S.current_strategy(state, bar_for(state))
        assert (en.gate, en.run_mode, en.suppressions, en.gate_sub) == ("Running", "Degraded (polling only)", "2 items", "Managed 3")
        assert no_cjk([en.name, en.title, en.tagline, en.description, en.gate, en.run_mode, en.suppressions, en.op_locks,
                       en.suppression_names, en.gate_sub]) == []


def test_current_strategy_with_a_quiet_state_and_without_any_state():
    state = make_state()
    cur = S.current_strategy(state, bar_for(state))
    assert (cur.gate, cur.gate_tone, cur.suppressions, cur.suppressions_tone, cur.suppression_count) == (
        "已停止开仓", "info", "无", "ok", 0)
    assert (cur.run_mode, cur.run_mode_tone, cur.op_locks, cur.version, cur.gate_sub) == ("正常", "ok", "无", "12", "托管中 0 个")
    empty = S.current_strategy(None, bar_for(None))
    assert empty.key is None and empty.name == "—" and empty.title == "—" and empty.description == ""
    assert (empty.gate, empty.gate_tone, empty.run_mode, empty.version, empty.suppression_count) == ("未知", "unknown", "未知", "—", None)
    odd = make_state(model={"active": "m9", "version": "x"})
    cur = S.current_strategy(odd, bar_for(odd))
    assert cur.key == "m9" and cur.name == "m9" and cur.title == "m9" and cur.version == "—"  # 新代码原样显示，不吞掉


# ------------------------------------------------------------------ 名单概况

def test_list_overview_shows_members_and_validity():
    state = make_state(list={"known": True, "valid": True, "reason": "", "member_count": 12, "valid_until_ms": START_MS + 3_600_000})
    view = S.list_overview(state, now_ms=START_MS, tz=UTC7)
    assert (view.status, view.tone, view.members, view.reason) == ("有效", "ok", "12", "")
    assert view.valid_until == "2025-10-09 16:53:20" and view.left == "1 小时"
    bad = S.list_overview(make_state(list={"known": True, "valid": False, "reason": "名单接口超时", "member_count": 0}), now_ms=START_MS,
                          tz=UTC7)
    assert (bad.status, bad.tone, bad.members, bad.reason, bad.valid_until) == ("无效", "warn", "0", "名单接口超时", "—")
    off = S.list_overview(make_state(), now_ms=START_MS, tz=UTC7)  # 样例：known=False
    assert (off.status, off.tone, off.reason) == ("未接入", "unknown", "名单同步在 M4 接入")
    assert S.list_overview(None, now_ms=START_MS, tz=UTC7).status == "未知"
    assert S.list_overview(make_state(list={"known": True, "valid": "?"}), now_ms=START_MS, tz=UTC7).tone == "unknown"
    with locale_scope("en-US"):
        assert S.list_overview(state, now_ms=START_MS, tz=UTC7).status == "Valid"


# ------------------------------------------------------------------ K 线：行情摘要

def test_market_summary_from_the_fetched_candles_uses_decimal():
    summary = S.market_summary(make_candles(), tz=UTC7)  # 6 根：开 100..105、高 105..110、低 95..100、收 102..107
    assert summary.count == 6 and summary.loaded
    assert (summary.last_close, summary.high, summary.low) == ("107", "110", "95")
    assert (summary.change, summary.change_tone) == ("+7.00%", "up")  # (107 − 100) ÷ 100
    assert summary.first_time == "2025-10-09 14:23" and summary.last_time == "2025-10-09 15:38"
    assert summary.first_open == "100"  # 区间涨跌幅的基准：首根开盘价
    down = S.market_summary({"candles": [[1, "0.0041539", "0.0042", "0.0041", "0.0041"], [2, "0.0041", "0.0041", "0.004", "0.0040"]]},
                            tz=UTC7)
    assert (down.last_close, down.high, down.low, down.change, down.change_tone) == ("0.0040", "0.0042", "0.004", "-3.70%", "down")
    flat = S.market_summary({"candles": [[1, 100, 101, 99, "100.001"]]}, tz=UTC7)
    assert (flat.change, flat.change_tone) == ("0.00%", "flat")
    floats = S.market_summary({"candles": [[1, 85474.7, 85703.8, 85180.2, 85474.7], [2, 85474.7, 86000.5, 85000.1, 85900.2]]}, tz=UTC7)
    assert (floats.high, floats.low, floats.last_close) == ("86000.5", "85000.1", "85900.2")  # 内核给浮点数也不失真
    assert Decimal("85900.2") - Decimal("85474.7") == Decimal("425.5") and floats.change == "+0.50%"


def test_market_summary_survives_empty_and_broken_candles():
    for bad in (None, {}, {"candles": "x"}, {"candles": [None, [1], ["a", 1, 2, 3, 4], [True, 1, 2, 3, 4], [5, "x", 1, 1, 1]]}):
        summary = S.market_summary(bad, tz=UTC7)
        assert summary.count == 0 and summary.last_close == summary.change == summary.first_open == "—"
        assert summary.change_tone == "neutral"
    zero_open = S.market_summary({"candles": [[1, "0", "1", "0", "1"]]}, tz=UTC7)
    assert zero_open.count == 1 and zero_open.change == "—"  # 首根开盘价为 0：涨跌幅不计算


# ------------------------------------------------------------------ K 线：本合约持仓

def test_symbol_positions_lists_only_open_positions_of_the_symbol():
    registered = [make_position(id=1, symbol="BTCUSDT", side="LONG", mark_price="60100", stop_price="58000", unrealized_pnl="1.00"),
                  make_position(id=2, symbol="ETHUSDT"),
                  make_position(id=3, symbol="BTCUSDT", side="SHORT", status="closed"),
                  make_position(id=4, symbol="BTCUSDT", side="SHORT", mark_price="60000", stop_price="60600",
                                unrealized_pnl="-2.5", protection_state="none", stop_note="交给系统前的手动止损")]
    external = [make_position(id=1, symbol="BTCUSDT"),  # 同一编号只算一次
                make_position(id=9, symbol="btcusdt", status="pending", ownership="none", stop_price=None, unrealized_pnl="0.001")]
    rows = S.symbol_positions(registered, external, "BTCUSDT")
    assert [r["id"] for r in rows] == [1, 4, 9]
    first, short, pending = rows
    assert (first["side"], first["status"], first["qty"], first["avg_price"], first["mark_price"]) == (
        "多 LONG", "托管中", "0.010", "60000", "60100")
    assert (first["pnl"], first["pnl_tone"], first["stop"], first["stop_distance"], first["stop_tone"]) == (
        "+1.00", "up", "58000", "3.49%", "danger")  # (60100 − 58000) ÷ 60100，≤ 5% 为危险提示
    assert (short["pnl_tone"], short["stop_distance"], short["danger"]) == ("down", "1.00%", True)
    assert short["stop"] == "60600（交给系统前的手动止损）" and short["stop_note"]
    assert (pending["status"], pending["stop"], pending["stop_distance"], pending["pnl_tone"]) == ("待确认", "—", "—", "flat")
    assert S.symbol_positions(None, "x", "BTCUSDT") == [] and S.symbol_positions(registered, None, "") == []


# ------------------------------------------------------------------ K 线：近期成交与当前止损

def test_recent_trades_are_the_candles_trades_newest_first():
    data = make_candles(trades=[
        {"position_id": 1, "side": "LONG", "open_ms": START_MS - 5_000_000, "open_price": "101", "close_ms": START_MS - 4_000_000,
         "close_price": "104", "exit_reason": "stop"},
        {"position_id": 2, "side": "SHORT", "open_ms": START_MS - 3_000_000, "open_price": "103", "close_ms": START_MS - 1_000_000,
         "close_price": "102.5", "exit_reason": "signal"},
        {"position_id": 3, "side": "LONG", "open_ms": START_MS - 2_000_000, "open_price": "102", "close_ms": None,
         "close_price": None, "exit_reason": None},
        None, "x"])
    rows, total = S.recent_trades(data, tz=UTC7, limit=2)
    assert total == 3 and [r["id"] for r in rows] == [2, 3]  # 按平仓（没有就开仓）时间从新到旧
    assert (rows[0]["side"], rows[0]["open_price"], rows[0]["close_price"], rows[0]["exit_reason"]) == ("空 SHORT", "103", "102.5", "反向信号")
    assert rows[0]["closed"] == "2025-10-09 15:36"
    assert (rows[1]["closed"], rows[1]["close_price"], rows[1]["exit_reason"]) == ("—", "—", "—")
    assert S.recent_trades(None, tz=UTC7) == ([], 0)
    with locale_scope("en-US"):
        rows, _ = S.recent_trades(data, tz=UTC7)
        assert no_cjk(t for r in rows for t in r.values()) == []


def test_open_stop_segments_are_drawn_to_the_latest_candle():
    """P-18d：未平仓持仓的当前止损段（to_ms 为空）以前被跳过；现在画到最新一根 K 线，已平仓的段不变，入参不被改。"""
    stops = [{"position_id": 1, "price": "98", "from_ms": START_MS - 5 * 900_000 + 60_000, "to_ms": START_MS - 3 * 900_000},
             {"position_id": 2, "price": "99.5", "from_ms": START_MS - 2 * 900_000, "to_ms": None}]
    data = make_candles(stops=stops)
    before = T.kline_option(data, tz=UTC7)
    assert [s["name"] for s in before["series"] if s["type"] == "line" and s["name"] != "DMR"] == ["止损 1"]  # 旧行为：漏画
    drawn = S.chart_data(data)
    assert data["stops"][1]["to_ms"] is None and drawn is not data  # 不改原数据
    option = T.kline_option(drawn, tz=UTC7)
    labels = option["xAxis"][0]["data"]
    series = {s["name"]: s for s in option["series"]}
    assert series["止损 1"]["data"] == before["series"][4]["data"]
    assert series["止损 2"]["data"] == [[labels[4], 99.5], [labels[-1], 99.5]]  # 从设定那根画到最新一根
    assert T.kline_summary(drawn) == T.kline_summary(data)  # 摘要文字不变（段数照旧按内核给的计）
    assert S.chart_data(make_candles()) == make_candles()  # 没有未平仓的段：原样
    for bad in (None, {}, {"stops": [{"to_ms": None}]}, make_candles(0, candles=[], stops=[{"price": "1", "from_ms": 1, "to_ms": None}])):
        assert S.chart_data(bad) == bad
    current = S.current_stops(data, tz=UTC7)
    assert current == [{"id": 2, "price": "99.5", "since": "2025-10-09 15:23"}]
    assert S.current_stops(make_candles(), tz=UTC7) == [] and S.current_stops(None, tz=UTC7) == []


@pytest.mark.parametrize("locale", ["zh-CN", "en-US"])
def test_the_module_never_raises_on_hostile_input(locale):
    junk = [None, 3, "x", [], {}, {"model": "x", "list": 5, "counts": None}, {"candles": [[1, 2]], "trades": "x", "stops": [None]}]
    with locale_scope(locale):
        for value in junk:
            S.model_cards(value, value, value)
            S.current_strategy(value, bar_for(value))
            S.list_overview(value, now_ms=START_MS, tz=UTC7)
            S.overall_perf(value)
            S.market_summary(value, tz=UTC7)
            S.symbol_positions(value, value, "BTCUSDT")
            S.recent_trades(value, tz=UTC7)
            S.current_stops(value, tz=UTC7)
            S.chart_data(value)
