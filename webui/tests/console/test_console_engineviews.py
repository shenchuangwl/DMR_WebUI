"""引擎模式的页面数据整理（dmr_console/engineviews.py，P4 接口约定 §6.1–§6.6、§9.1 C1）。纯逻辑，不起任何服务。"""
from __future__ import annotations

import re
from datetime import timezone
from decimal import Decimal
from pathlib import Path

import pytest

from console_kit import START_MS, make_engine_state, make_position, make_state, make_trade, make_trades, make_watchlist
from dmr_console import engineviews as EV
from dmr_console.configview import parse_input
from dmr_console.fmt import DASH
from dmr_console.i18n import EN_US, locale_scope
from dmr_console.link import LinkStatus

UTC = timezone.utc
OK_LINK = LinkStatus(last_ok_ms=START_MS - 1_000)
LOST_LINK = LinkStatus(lost=True, reason="无法连接内核", kind="connect", lost_since_ms=START_MS - 30_000, failures=2)
WEBUI = Path(__file__).resolve().parents[2]


def bar(state=None, link=OK_LINK, **kw):
    return EV.build_engine_status_bar(make_engine_state(**kw) if state is None else state, link, now_ms=START_MS,
                                      fetched_ms=START_MS - 500, tz=UTC, env_hint="engine")


def with_engine(**engine) -> dict:
    return make_engine_state(engine=engine)


# ------------------------------------------------------------------ 模式判断

def test_is_engine_reads_state_env_first_and_falls_back_to_the_login_hint():
    assert EV.is_engine(make_engine_state()) is True
    assert EV.is_engine(make_state()) is False  # env = standin
    assert EV.is_engine(make_state(), "engine") is False  # /state 说了算
    assert EV.is_engine(None, "engine") is True  # 还没有状态：看登录页探测到的环境
    assert EV.is_engine(None, "standin") is False
    assert EV.is_engine(None) is False
    no_env = {k: v for k, v in make_state().items() if k != "env"}
    assert EV.is_engine(no_env, "engine") is True and EV.is_engine(no_env, None) is False
    assert EV.is_engine({"env": ""}, "engine") is True  # 空串当作没有
    assert EV.is_engine("engine") is False and EV.is_engine(["engine"], None) is False


# ------------------------------------------------------------------ 横幅（五种）

@pytest.mark.parametrize("engine,expected", [
    ({"mode": "dry"}, [("engine_dry", "演练：不发真实订单", "warn")]),
    ({"mode": "live"}, [("engine_live", "真实交易", "danger")]),
    ({"mode": None}, [("engine_unknown", "引擎模式未知：还没有连上引擎", "warn")]),
])
def test_environment_banners_follow_engine_mode_not_env(engine, expected):
    banners = EV.engine_banners(with_engine(**engine), START_MS, tz=UTC)
    assert [(b.key, b.text, b.tone) for b in banners] == expected


def test_lost_banner_names_the_last_heartbeat_and_its_age():
    state = with_engine(link="lost", heartbeat_ms=START_MS - 75_000)
    banners = EV.engine_banners(state, START_MS, tz=UTC)
    assert [(b.key, b.tone) for b in banners] == [("engine_dry", "warn"), ("engine_lost", "danger")]
    assert banners[1].text == "引擎失联"
    assert banners[1].detail == "最后心跳 2025-10-09 08:52:05（75 秒前）"


def test_missing_banner_carries_the_reason_code():
    state = with_engine(link="missing", reason="pointer_missing", mode=None)
    banners = EV.engine_banners(state, START_MS)
    assert [(b.key, b.text, b.tone, b.detail) for b in banners] == [
        ("engine_unknown", "引擎模式未知：还没有连上引擎", "warn", ""),
        ("engine_missing", "读不到引擎账本：持仓、订单、逐笔暂时显示不出来", "danger", "pointer_missing")]


def test_link_notice_for_the_page_body():
    assert EV.engine_link_notice(make_engine_state()) is None
    assert EV.engine_link_bad(make_engine_state()) is False
    lost = with_engine(link="lost", heartbeat_ms=START_MS - 75_000)
    assert EV.engine_link_notice(lost, tz=UTC) == "引擎失联，以下是最后一次记录（最后心跳 2025-10-09 08:52:05）"
    assert EV.engine_link_bad(lost) is True
    missing = with_engine(link="missing", reason="db_busy")
    assert EV.engine_link_notice(missing) == "读不到引擎账本，以下各表可能是空的" and EV.engine_link_bad(missing) is True
    assert EV.engine_link_notice(None) is None and EV.engine_link_bad(None) is False


# ------------------------------------------------------------------ 状态条（16 项）

def test_status_bar_has_the_sixteen_engine_fields_in_order():
    sb = bar()
    assert [c.key for c in sb.chips] == list(EV.ENGINE_STATUS_BAR_FIELDS)
    assert len(EV.ENGINE_STATUS_BAR_FIELDS) == 16
    assert set(EV.ENGINE_CHIP_GROUP_OF) == set(EV.ENGINE_STATUS_BAR_FIELDS)
    assert set(EV.ENGINE_CHIP_GROUP_OF.values()) == {"run", "risk", "data", "account"}
    assert EV.ENGINE_PRIMARY_CHIPS == {"gate", "engine_mode", "engine_link", "slots", "leverage", "account", "seat"}
    assert [c.label for c in sb.chips] == ["生效模型", "开仓闸", "操作锁", "引擎模式", "引擎心跳", "最近一轮", "选币名单", "内核心跳",
                                           "已用名额", "总杠杆", "引擎自检", "账户有、引擎没记录", "权益 / 可用保证金", "持仓模式",
                                           "操作席位", "当前账号"]


def test_status_bar_texts_and_tones_when_link_is_ok():
    sb = bar()
    got = {c.key: (c.text, c.tone, c.detail) for c in sb.chips}
    assert got["model"] == ("模型 1 · 完全自动化量化交易", "info", "")
    assert got["gate"] == ("已停止开仓", "info", "")
    assert got["op_locks"] == ("无", "ok", "")
    assert got["engine_mode"] == ("演练", "warn", "")
    assert got["engine_link"] == ("5 秒前", "ok", "")
    assert got["engine_cycle"] == ("08:51:32 · 耗时 12.3 秒 · 12 个币 · 出错 0", "ok", "轮次 41 · 周期 30m")
    assert got["list"][1] == "ok" and got["list"][0].startswith("有效（成员 12 个")
    assert got["heartbeat"] == ("5 秒前", "ok", "内核版本 0.1.0")
    assert got["slots"] == ("2 / 30", "ok", "")
    assert got["leverage"] == ("0.85 / 10.00 倍", "ok", "")
    assert got["engine_selfcheck"] == ("通过", "ok", "")
    assert got["untracked"] == ("1", "warn", "一键全平不会动它，请在 Binance 页面上处理")
    assert got["account"] == ("1,000.00 / 900.00 USDT", "ok", "2 秒前")
    assert got["position_mode"] == ("双向持仓（对冲）", "ok", "")
    assert got["seat"] == ("无人持有", "info", "")
    assert got["me"] == ("dev1 · 项目总开发师", "info", "")
    assert [(b.key, b.text) for b in sb.banners] == [("engine_dry", "演练：不发真实订单")]
    assert sb.has_data is True and sb.stale is False and sb.updated_text == "更新于 08:53:19"


def test_status_bar_when_engine_is_lost():
    state = make_engine_state(engine={"link": "lost", "heartbeat_ms": START_MS - 125_000, "heartbeat_age_ms": 120_000},
                              account={"stale": True}, limits={"stale": True})
    sb = bar(state)
    got = {c.key: (c.text, c.tone, c.detail) for c in sb.chips}
    assert got["engine_link"] == ("失联 2 分 5 秒", "danger", "")
    assert got["account"] == ("1,000.00 / 900.00 USDT", "warn", "这是最后一次记录（2 秒前）")
    assert got["slots"] == ("2 / 30", "warn", "这是最后一次记录，可能不是当前的")
    assert got["leverage"] == ("0.85 / 10.00 倍", "warn", "这是最后一次记录，可能不是当前的")
    assert [b.key for b in sb.banners] == ["engine_dry", "engine_lost"]


def test_status_bar_when_engine_ledger_is_missing():
    state = make_engine_state(
        engine={"link": "missing", "reason": "pointer_missing", "mode": None, "heartbeat_ms": None, "heartbeat_age_ms": None,
                "last_cycle": None, "selfcheck": {"ok": None, "failed": ["hedge_mode"], "items": {"hedge_mode": {"ok": False}},
                                                  "updated_ms": None}, "leverage_blocked": None},
        account={"known": False, "equity": None, "available": None, "at_ms": None, "stale": True,
                 "reason": "引擎还没有写过账户快照"},
        limits={"used": 0, "leverage": None}, counts={"external": 0})
    got = {c.key: (c.text, c.tone, c.detail) for c in bar(state).chips}
    assert got["engine_link"] == ("读不到引擎账本", "danger", "pointer_missing")
    assert got["engine_mode"] == ("未知", "unknown", "")
    assert got["engine_cycle"] == ("未知", "unknown", "还没有跑过一轮")
    assert got["engine_selfcheck"] == ("未知", "unknown", "引擎刚启动，自检还没做完")  # 不列 failed（可能是旧进程的）
    assert "hedge_mode" not in "".join(got["engine_selfcheck"])
    assert got["account"] == ("未知", "unknown", "引擎还没有写过账户快照")
    assert got["leverage"] == ("未知", "unknown", "引擎还没有算过")
    assert got["untracked"] == ("0", "ok", "")


def test_status_bar_warning_and_danger_rules():
    state = make_engine_state(
        model={"gate": "running"}, engine={"model_agrees": False, "model": "m2", "gate_armed": False, "leverage_blocked": True,
                                           "selfcheck": {"ok": False, "failed": ["hedge_mode", "api_keys"]},
                                           "last_cycle": {"errors": 3}, "mode": "live"},
        limits={"used": 30, "cap": 30}, list={"valid": True, "reason": "接口超时"})
    got = {c.key: (c.text, c.tone, c.detail) for c in bar(state).chips}
    assert got["model"] == ("模型 1 · 完全自动化量化交易", "warn", "引擎的模型是 模型 2 · 接管手动订单，和内核不一致")
    assert got["gate"] == ("运行中", "warn", "引擎还没有解锁")
    assert got["engine_mode"] == ("真实", "danger", "")
    assert got["slots"] == ("30 / 30", "danger", "名额已用满：不再新开仓")
    assert got["leverage"] == ("0.85 / 10.00 倍", "danger", "正在拦截新开仓")
    assert got["engine_selfcheck"] == ("2 项没过", "danger", "没过的项：hedge_mode、api_keys")
    assert got["engine_cycle"][1] == "warn" and got["engine_cycle"][0].endswith("出错 3")
    assert got["list"][1] == "warn" and got["list"][2] == "名单仍有效，最近一次没拉到（接口超时）"


def test_gate_is_danger_when_settings_are_not_ok_and_ok_when_armed_and_running():
    bad = make_engine_state(engine={"bridge": {"settings_ok": False, "settings_problem": "trade_notional_usdt 越界"}})
    assert bar(bad).chip("gate").tone == "danger" and bar(bad).chip("gate").detail == "trade_notional_usdt 越界"
    good = make_engine_state(model={"gate": "running"})
    assert (bar(good).chip("gate").text, bar(good).chip("gate").tone) == ("运行中", "ok")


def test_status_bar_without_any_state_is_all_unknown_and_says_no_data():
    sb = EV.build_engine_status_bar(None, OK_LINK, now_ms=START_MS, fetched_ms=None, tz=UTC, env_hint="engine")
    assert [c.key for c in sb.chips] == list(EV.ENGINE_STATUS_BAR_FIELDS)
    assert {c.tone for c in sb.chips} == {"unknown"}
    assert sb.has_data is False and sb.updated_text == "尚无数据"
    assert [b.key for b in sb.banners] == ["engine_unknown"]


def test_kernel_lost_banner_comes_first_and_data_is_marked_stale():
    sb = bar(link=LOST_LINK)
    assert [b.key for b in sb.banners] == ["lost", "engine_dry"]
    assert sb.banners[0].detail == "无法连接内核；已失联 30 秒"
    assert sb.stale is True and sb.updated_text == "失联前的数据（更新于 08:53:19）"


def test_status_bar_bad_shapes_do_not_raise():
    for junk in ({"env": "engine", "engine": "x"}, {"env": "engine", "engine": {"selfcheck": [], "last_cycle": 5, "bridge": 1}},
                 {"env": "engine", "limits": {"used": "2", "cap": None, "leverage": "abc"}, "me": {"operator": 3}}):
        sb = EV.build_engine_status_bar(junk, OK_LINK, now_ms=START_MS, fetched_ms=None)
        assert len(sb.chips) == 16


def test_status_bar_in_english():
    with locale_scope(EN_US):
        sb = bar()
    got = {c.key: (c.label, c.text) for c in sb.chips}
    assert got["engine_mode"] == ("Engine mode", "Dry run")
    assert got["leverage"] == ("Total leverage", "0.85 / 10.00x")
    assert sb.banners[0].text == "Dry run: no real orders are sent"


# ------------------------------------------------------------------ 风险中心、总览

def test_risk_blocks():
    blocks = EV.risk_blocks(make_engine_state(), tz=UTC)
    assert [b.key for b in blocks] == ["account", "leverage", "slots", "selfcheck", "margin", "holds", "exchange", "account_config"]
    assert [(r.label, r.text) for r in blocks[0].rows] == [("权益", "1,000.00 USDT"), ("可用保证金", "900.00 USDT"),
                                                          ("快照时间", "2025-10-09 08:53:18")]
    assert [(r.label, r.text, r.tone) for r in blocks[1].rows] == [
        ("现值 / 上限", "0.85 / 10.00 倍", "info"), ("持仓总市值", "845.60 USDT", "info"), ("总资金口径", "1,000.00 USDT", "info"),
        ("是否在拦截", "否", "ok")]
    assert [(r.label, r.text) for r in blocks[2].rows] == [("已用 / 上限", "2 / 30"), ("当日开仓", "3"), ("当日拦截", "2")]
    assert [(r.label, r.text) for r in blocks[3].rows] == [("自检", "通过"), ("hedge_mode", "通过：双向持仓"), ("api_keys", "通过")]
    assert EV.RISK_FOOTER == ("日亏损、回撤、连续亏损限额：未启用（原策略 KB-01）。账户级的限制是总杠杆和名额；"
                              "系统保护只拦新开仓，不平仓、不撤单")


def test_risk_blocks_unknowns():
    state = make_engine_state(engine={"leverage_blocked": None, "selfcheck": {"ok": None, "items": {"old": {"ok": False}}},
                                      "opens_today": None, "gross_notional": None})
    blocks = {b.key: b for b in EV.risk_blocks(state)}
    assert [(r.label, r.text, r.tone) for r in blocks["leverage"].rows][3] == ("是否在拦截", "未知", "unknown")  # 不显示「否」
    assert blocks["leverage"].rows[1].text == DASH
    assert [(r.text, r.tone) for r in blocks["selfcheck"].rows] == [("引擎刚启动，自检还没做完", "unknown")]  # 不逐项列
    assert blocks["slots"].rows[1].text == DASH


def test_overview_cards():
    cards = {c.key: c for c in EV.overview_cards(make_engine_state(), now_ms=START_MS, tz=UTC)}
    assert list(cards) == ["opens_today", "leverage", "slots", "engine", "cycle"]
    assert (cards["opens_today"].value, cards["opens_today"].sub) == ("3", "当日拦截 2 次")
    assert (cards["leverage"].value, cards["leverage"].sub) == ("0.85", "上限 10.00 倍")
    assert (cards["slots"].value, cards["slots"].tone) == ("2 / 30", "info")
    assert (cards["engine"].value, cards["engine"].sub, cards["engine"].tone) == ("演练", "心跳 5 秒前", "ok")
    assert cards["cycle"].value == "08:51:32"
    empty = {c.key: c for c in EV.overview_cards({"env": "engine"}, now_ms=START_MS)}
    assert (empty["opens_today"].value, empty["opens_today"].sub) == (DASH, "引擎还没有记录")
    assert (empty["leverage"].value, empty["leverage"].sub) == (DASH, "引擎还没有算过")
    assert (empty["cycle"].value, empty["cycle"].sub) == (DASH, "还没有跑过一轮")


# ------------------------------------------------------------------ K 线

def test_period_table_and_lookup():
    assert EV.ENGINE_PERIOD_MS == {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
                                   "1h": 3_600_000, "2h": 7_200_000, "4h": 14_400_000}
    assert EV.period_ms("2h") == 7_200_000
    with pytest.raises(KeyError):
        EV.period_ms("1d")


def test_kline_timeframes_come_from_effective_settings():
    assert EV.kline_timeframes(make_engine_state()) == (("30m", "短周期 30m"), ("2h", "长周期 2h"))
    assert EV.default_kline_tf(make_engine_state()) == "30m"
    unwritten = make_engine_state(engine={"bridge": {"effective": None}})
    assert EV.kline_timeframes(unwritten) == () and EV.default_kline_tf(unwritten) is None
    assert EV.dmr_all_null({"dmr": [[1, None], [2, None]]}) is True
    assert EV.dmr_all_null({"dmr": [[1, None], [2, 0.12]]}) is False
    assert EV.dmr_all_null({}) is True


# ------------------------------------------------------------------ 原因码、名单页

@pytest.mark.parametrize("code,text", [
    ("gate_closed", "开仓闸已停止"), ("settings_stale", "设置文件过期或不合格"), ("settings_invalid", "设置文件过期或不合格"),
    ("self_check_failed", "引擎自检没通过"), ("live_not_confirmed", "真实模式没有确认"), ("list_invalid", "名单无效或已过期"),
    ("not_in_list", "不在当日名单里"), ("rate_limited", "交易所限频中"), ("no_slot", "没有空余名额"),
    ("slot_wait_timeout", "没有空余名额"), ("leverage_cap", "总杠杆到上限"), ("leverage_unknown", "算不出总杠杆"),
    ("timeframe_changed", "周期改过，这笔仓平掉之前不新开"), ("no_market", "交易所没有这个合约"),
    ("fetch_failed", "这一轮没取到 K 线"), ("strategy_internal", "原策略内部出错（看引擎日志）"),
])
def test_avoid_codes_have_chinese_text(code, text):
    assert EV.avoid_text(code) == text


def test_unknown_avoid_codes_show_as_is_and_are_clipped():
    assert len(EV.AVOID_LABELS) == 24
    assert EV.avoid_text("brand_new_code") == "brand_new_code"
    assert EV.avoid_text("x" * 100) == "x" * 80 + "…"
    assert EV.avoid_text(None) == "" and EV.avoid_text("") == ""


def test_watchlist_rows_translate_codes_and_hide_held_when_ledger_missing():
    data = make_watchlist(members=[
        {"symbol": "BTCUSDT", "direction": "LONG", "score": "8.5", "first_selected_ms": START_MS - 7_200_000, "held": True,
         "avoid_reason": None},
        {"symbol": "ETHUSDT", "direction": "SHORT", "score": "7", "first_selected_ms": START_MS - 3_600_000, "held": False,
         "avoid_reason": "no_slot"},
        {"symbol": "XUSDT", "direction": "LONG", "score": "6", "first_selected_ms": START_MS, "held": False,
         "avoid_reason": "odd_code"}])
    rows = EV.watchlist_rows(data, make_engine_state(), tz=UTC)
    assert [r["symbol"] for r in rows] == ["BTCUSDT", "ETHUSDT", "XUSDT"]  # 内核给的顺序
    assert [r["avoid"] for r in rows] == ["无", "没有空余名额", "odd_code"]
    assert [r["held"] for r in rows] == ["已持仓", "否", "否"]
    assert [r["row_class"] for r in rows] == ["", "dmr-row-warn", "dmr-row-warn"]
    missing = EV.watchlist_rows(data, with_engine(link="missing"), tz=UTC)
    assert [r["held"] for r in missing] == [DASH, DASH, DASH]


# ------------------------------------------------------------------ 逐笔页

def test_trade_rows_mark_estimates_and_show_engine_exit_reason():
    data = make_trades(make_trade(id=1, pnl_is_estimate=True, net_pnl="9.4"),
                       make_trade(id=2, pnl_is_estimate=False, net_pnl="-2", exit_reason="unknown", engine_exit_reason="timeout_exit"),
                       make_trade(id=3, pnl_is_estimate=None, net_pnl="1"),
                       make_trade(id=4, pnl_is_estimate=True, exit_reason="unknown", engine_exit_reason=None))
    rows = EV.trade_rows(data, tz=UTC)
    assert [r["net"] for r in rows] == ["+9.40（估）", "-2.00", "+1.00（估）", "+9.40（估）"]
    assert [r["estimated"] for r in rows] == [True, False, True, True]
    assert [r["exit_reason"] for r in rows] == ["止损", "timeout_exit", "止损", "未知"]
    assert EV.TRADES_ESTIMATE_NOTE.startswith("带（估）的盈亏是按平仓时的参考价估算的")
    with locale_scope(EN_US):
        assert EV.trade_rows(data, tz=UTC)[0]["net"] == "+9.40 (est.)"


# ------------------------------------------------------------------ 持仓页

def test_position_groups_are_three_with_engine_titles_and_untracked_rows_last():
    registered = [make_position(id=101, ownership="strategy", origin_note="引擎 short 程序 · 周期 30m/2h"),
                  make_position(id=102, symbol="ETHUSDT", ownership="takeover", protection_state="none", stop_price=None)]
    external = [make_position(id=201, symbol="DOGEUSDT", status="pending", ownership=None),
                make_position(id=202, symbol="LTCUSDT", status="ignored", ownership=None)]
    groups = EV.engine_position_groups(registered, external, tz=UTC)
    assert [(g.key, g.title, g.hint) for g in groups] == [
        ("strategy", "策略开仓", "模型一按 DMR 信号开的仓，由引擎管理和止损"),
        ("takeover", "接管", "账户里手动开的仓，已由引擎接管并挂止损"),
        ("untracked", "账户里有、引擎没有记录", "一键全平不会动它，请在 Binance 页面上处理")]
    assert [r["id"] for r in groups[0].rows] == [101] and [r["id"] for r in groups[1].rows] == [102]
    assert [r["id"] for r in groups[2].rows] == [201, 202]  # 待确认的行也归第三组
    assert groups[0].actions == ("partial_close", "close_one") and groups[2].actions == ()
    assert groups[0].rows[0]["protection"] == "止损单已挂" and groups[0].rows[0]["note"] == "引擎 short 程序 · 周期 30m/2h"
    assert groups[1].rows[0]["protection"] == "未挂" and groups[1].rows[0]["stop"] == "未挂（开仓满 6 根 K 线后才挂）"
    assert groups[1].rows[0]["danger"] is True  # 没有保护照现有规则标危险


def test_registered_positions_in_unexpected_groups_are_never_hidden():
    registered = [make_position(id=7, ownership="weird"), make_position(id=8, is_mixed=True)]
    groups = EV.engine_position_groups(registered, [], tz=UTC)
    assert [g.key for g in groups] == ["strategy", "takeover", "untracked", "other"]
    assert sorted(r["id"] for r in groups[3].rows) == [7, 8] and groups[3].actions == ("partial_close", "close_one")
    assert [g.key for g in EV.engine_position_groups(None, None)] == ["strategy", "takeover", "untracked"]


def test_engine_position_columns_add_the_origin_note():
    fields = [c["field"] for c in EV.engine_position_columns("strategy")]
    assert fields[-1] == "note" and fields.count("note") == 1
    assert [c["field"] for c in EV.engine_position_columns("untracked")].count("note") == 1
    assert "protection" not in [c["field"] for c in EV.engine_position_columns("untracked")]


def test_engine_position_kpis():
    registered = [make_position(id=1), make_position(id=2, stop_price=None, protection_state="none")]
    kpis = {c.key: (c.value, c.tone) for c in EV.engine_position_kpis(registered, [make_position(id=3, status="pending")])}
    assert kpis == {"engine_positions": ("2", "info"), "untracked": ("1", "warn"), "no_stop": ("1", "danger")}


# ------------------------------------------------------------------ 策略页

@pytest.mark.parametrize("long_tf,short_tf,text", [
    ("4h", "1h", "0.0005"), ("1h", "15m", "0.0005"), ("2h", "30m", "0.0005"), ("15m", "5m", "0.0003"), ("5m", "1m", "0.0001"),
])
def test_correction_thresholds_for_the_five_pairs(long_tf, short_tf, text):
    assert EV.correction_threshold_text(long_tf, short_tf) == text


def test_strategy_params_and_pairs_outside_the_table():
    assert EV.correction_threshold_text("4h", "30m") == ("这一组周期不在原策略的纠错序列表里，阈值由原策略按最接近的序列折算"
                                                        "（基准 0.0005），具体数值以 bit/config/bit_config.py 为准")
    rows = {r.key: (r.label, r.text) for r in EV.engine_strategy_params(make_engine_state())}
    assert rows["timeframe_short"] == ("短周期", "30m") and rows["timeframe_long"] == ("长周期", "2h")
    assert rows["trade_notional_usdt"] == ("单笔金额", "10.0 USDT")
    assert rows["dmr_periods"] == ("DMR 周期", "长周期用 DMR 6（判断趋势），短周期用 DMR 12（出信号）")
    assert rows["correction_threshold"] == ("纠错阈值", "0.0005")
    assert rows["note"][1] == "DMR 周期、纠错阈值、止损参数在 bit/config/bit_config.py 里定档，网页上不能改"
    unwritten = {r.key: r.text for r in EV.engine_strategy_params(make_engine_state(engine={"bridge": {"effective": None}}))}
    assert unwritten["timeframe_short"] == unwritten["trade_notional_usdt"] == unwritten["correction_threshold"] == "设置还没有写给引擎"
    assert EV.ENGINE_MODEL_DESCRIPTIONS["m1"] == "对名单里的币按原策略的 DMR 信号自动开仓、止损、平仓"
    assert EV.ENGINE_MODEL_DESCRIPTIONS["m2"] == "不自动开仓，接管账户里手动开的仓并挂止损"
    assert EV.ENGINE_MODEL_DESCRIPTIONS["m3"] == "引擎模式不支持"


def bit_config_checks(path: Path) -> None:
    """按文本读原策略的 bit_config.py（不导入），核对两个 DMR 周期常量和五组纠错阈值。"""
    text = path.read_text(encoding="utf-8")
    assert re.search(r"^FIRST_DMR_6_PERIOD\s*=\s*6\b", text, re.M)
    assert re.search(r"^FIRST_DMR_12_PERIOD\s*=\s*12\b", text, re.M)
    assert re.search(r"^DMR_LONG_PERIOD\s*=\s*FIRST_DMR_6_PERIOD\b", text, re.M)  # 6 给长周期
    assert re.search(r"^DMR_SHORT_PERIOD\s*=\s*FIRST_DMR_12_PERIOD\b", text, re.M)  # 12 给短周期
    assert EV.ENGINE_DMR_PERIODS == (6, 12)
    pattern = re.compile(r"'long_timeframe':\s*'([^']+)',\s*'short_timeframe':\s*'([^']+)',\s*'correction_threshold':\s*([0-9.]+)")
    table = {(m.group(1), m.group(2)): Decimal(m.group(3)) for m in pattern.finditer(text)}
    assert len(table) >= 16
    selectable = {pair: value for pair, value in table.items() if pair[0] in EV.ENGINE_PERIOD_MS and pair[1] in EV.ENGINE_PERIOD_MS}
    assert selectable == {pair: Decimal(value) for pair, value in EV.ENGINE_CORRECTION_THRESHOLDS.items()}


def test_dmr_constants_match_the_original_strategy_source_text():
    path = WEBUI.parent / "bit" / "config" / "bit_config.py"
    if not path.is_file():
        pytest.skip(f"找不到 {path}（开发副本的上一级没有 bit/）：这一条只在 webui 放在仓库里时核对")
    if re.search(r"^BIT_CONFIG_IS_TEMPLATE\s*=\s*True\b", path.read_text(encoding="utf-8"), re.M):
        pytest.skip(f"{path} 由示例模板 bit_config.example.py 复制（BIT_CONFIG_IS_TEMPLATE），没有原策略的 DMR 周期和纠错序列表，不核对")
    bit_config_checks(path)


# ------------------------------------------------------------------ 设置页

def config_item(key, value, *, group="交易", engine_used=True, editable_by=("developer",), effective=None, nullable=False, **kw):
    item = {"key": key, "label": key, "group": group, "value": value, "default": value, "min": None, "max": None, "unit": "",
            "apply": "引擎下一轮起生效", "affects_existing": False, "choices": None, "note": "", "required_for_live": False,
            "engine_used": engine_used, "editable_by": list(editable_by), "nullable": nullable, "engine_only": False,
            "effective": effective}
    item.update(kw)
    return item


ITEMS = [
    config_item("trade_notional_usdt", "10", editable_by=("developer", "investor"), effective="10"),
    config_item("leverage", 5, engine_used=False),
    config_item("timeframe_short", "30m", choices=["15m", "30m", "1h"], effective="15m"),
    config_item("heartbeat_s", 10, group="运行"),
    config_item("engine_capital_usdt", None, group="引擎", editable_by=("developer", "investor"), nullable=True),
    config_item("engine_live_confirm", False, group="引擎", effective=False),
]


def test_settings_groups_for_the_developer():
    groups = EV.engine_config_groups(ITEMS, role="developer")
    assert [g.name for g in groups] == ["引擎", "交易", "运行"]  # 「引擎」一组排最前，其余按内核给的顺序
    rows = {r.key: r for g in groups for r in g.rows}
    assert "leverage" not in rows  # engine_used 为假的项不显示
    assert all(r.editable for r in rows.values()) and all(r.readonly_note == "" for r in rows.values())
    assert (rows["trade_notional_usdt"].effective_text, rows["trade_notional_usdt"].differs) == ("10", False)
    assert (rows["timeframe_short"].effective_text, rows["timeframe_short"].differs) == ("15m", True)
    assert (rows["heartbeat_s"].effective_text, rows["heartbeat_s"].differs) == (DASH, False)  # 不写给引擎：不标黄
    assert rows["engine_capital_usdt"].nullable is True and rows["engine_capital_usdt"].editable_by == ("developer", "investor")
    assert rows["engine_live_confirm"].differs is False and rows["engine_live_confirm"].engine_used is True


def test_settings_groups_for_the_investor():
    rows = {r.key: r for g in EV.engine_config_groups(ITEMS, role="investor") for r in g.rows}
    assert {k for k, r in rows.items() if r.editable} == {"trade_notional_usdt", "engine_capital_usdt"}
    assert rows["timeframe_short"].readonly_note == "只有项目总开发师能改"
    assert rows["trade_notional_usdt"].readonly_note == ""
    no_roles = [config_item("max_symbols", 30, editable_by=())]
    fallback = EV.engine_config_groups(no_roles, role="investor")[0].rows[0]
    assert (fallback.editable_by, fallback.editable) == (("developer",), False)  # 没给 editable_by：按缺省只有项目总开发师


def test_effective_role_from_state():
    assert EV.effective_role(make_engine_state()) == "developer"
    assert EV.effective_role(make_engine_state(me={"role": "investor"})) == "investor"
    assert EV.effective_role(make_engine_state(me={"role": "admin"})) == "investor"
    assert EV.effective_role(None) == "investor"


def test_nullable_rows_accept_empty_text_others_do_not():
    rows = {r.key: r for g in EV.engine_config_groups(ITEMS, role="developer") for r in g.rows}
    assert parse_input(rows["engine_capital_usdt"], "  ") == (None, "")
    assert parse_input(rows["engine_capital_usdt"], "500") == ("500", "")
    assert parse_input(rows["trade_notional_usdt"], "") == (None, "不能为空")


def test_live_confirm_needs_reauth_only_from_no_to_yes():
    rows = {r.key: r for g in EV.engine_config_groups(ITEMS, role="developer") for r in g.rows}
    assert EV.live_confirm_needs_reauth(rows["engine_live_confirm"], True) is True
    assert EV.live_confirm_needs_reauth(rows["engine_live_confirm"], False) is False
    assert EV.live_confirm_needs_reauth(rows["timeframe_short"], True) is False
    assert EV.LIVE_CONFIRM_WARNING == "不要把它当暂停开关：要暂停新开仓请按『停止』"


@pytest.mark.parametrize("value,effective,same", [
    ("10", 10.0, True), ("10", "10", True), (None, None, True), (None, "10", False), ("10", None, False),
    ("10.5", 10.0, False), ("30m", "30m", True), ("30m", "15m", False), (True, True, True), (False, True, False),
    (True, 1, False), (30, 30.0, True),
])
def test_same_value(value, effective, same):
    assert EV.same_value(value, effective) is same


# ------------------------------------------------------------------ 多币种任务页

def symbol_item(symbol="BTCUSDT", *, in_list=True, held=False, position=None, **last):
    base_last = {"cycle_id": 41, "program": "short", "timeframe": "30m", "timeframe_long": "2h", "group_no": 0,
                 "started_ms": START_MS - 120_000, "fetch_delay_ms": 1_250, "duration_ms": 340, "prev_dmr": -0.00012,
                 "dmr": 0.000345678, "long_dmr": 0.0021, "long_trend": "BULLISH", "cross_signal": None, "final_signal": "LONG",
                 "signal": "LONG", "source": "cross", "action": "open", "permit": "granted", "permit_reason": None, "error": None}
    base_last.update(last)
    return {"symbol": symbol, "in_list": in_list, "first_selected_ms": START_MS - 7_200_000, "direction": "LONG", "score": "8",
            "held": held, "position": position, "last": base_last}


@pytest.mark.parametrize("code,text", [("LONG", "做多"), ("SHORT", "做空"), ("CLOSE_LONG", "平多"), ("CLOSE_SHORT", "平空"),
                                       (None, "无"), ("WEIRD", "WEIRD")])
def test_signal_codes(code, text):
    assert EV.signal_text({"signal": code, "source": None}) == text


@pytest.mark.parametrize("code,text", [("cross", "做多 · 过零"), ("correction", "做多 · 纠错"), (None, "做多"), ("", "做多"),
                                       ("other", "做多 · other")])
def test_source_codes(code, text):
    assert EV.signal_text({"signal": "LONG", "source": code}) == text


@pytest.mark.parametrize("code,text", [("BULLISH", "0.0021 · 偏多"), ("BEARISH", "0.0021 · 偏空"), ("NEUTRAL", "0.0021 · 中性"),
                                       ("SIDEWAYS", "0.0021 · SIDEWAYS"), (None, "0.0021")])
def test_trend_codes(code, text):
    rows = EV.task_rows({"items": [symbol_item(long_trend=code)], "cycle": {"cycle_id": 41}})
    assert rows[0]["long_dmr"] == text


@pytest.mark.parametrize("code,text", [("open", "开仓"), ("close", "平仓"), ("reverse", "反手"), ("stop_close", "止损平仓"),
                                       ("claim", "接管"), ("none", "无"), ("error", "出错"), ("skipped", "本轮跳过"), ("dance", "dance")])
def test_action_codes(code, text):
    assert EV.action_text({"action": code}) == text


def test_action_text_adds_denial_and_error_reasons():
    assert EV.action_text({"action": "none", "permit": "denied", "permit_reason": "no_slot"}) == "无：没有空余名额"
    assert EV.action_text({"action": "error", "error": "fetch_failed"}) == "出错：这一轮没取到 K 线"
    assert EV.action_text({"action": "skipped", "error": "some engine text " * 10}) == "本轮跳过：" + ("some engine text " * 10)[:80] + "…"


def test_task_rows_columns_status_rank_and_cycle_marker():
    position = {"position_id": 1, "side": "LONG", "qty": "0.01", "avg_price": "60000", "stop_price": "58000",
                "stop_on_exchange": True, "stop_cycle": 7, "ownership": "strategy", "timeframe_short": "30m",
                "timeframe_long": "2h", "version": 3, "updated_ms": START_MS}
    data = {"cycle": {"cycle_id": 41}, "items": [
        symbol_item("BTCUSDT", held=True, position=position),
        symbol_item("ETHUSDT", action="error", error="fetch_failed"),
        symbol_item("SOLUSDT", in_list=False, held=True, position={**position, "side": "SHORT", "stop_on_exchange": False,
                                                                       "stop_cycle": None}),
        symbol_item("XRPUSDT", cycle_id=39),
        {"symbol": "ADAUSDT", "in_list": True, "first_selected_ms": None, "held": False, "position": None, "last": None},
        {"symbol": "OUTUSDT", "in_list": False, "held": True, "position": None, "last": None},
    ]}
    rows = EV.task_rows(data, tz=UTC)
    assert [r["symbol"] for r in rows] == ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "ADAUSDT", "OUTUSDT"]
    assert [r["rank"] for r in rows] == ["1", "2", DASH, "3", "4", DASH]
    assert [r["status"] for r in rows] == ["持仓中（多）", "本轮出错", "持仓中（空）", "等待信号", "还没有处理过", "已出名单仍持仓"]
    first = rows[0]
    assert first["short_dmr"] == "-0.0001 → 0.0003"
    assert (first["signal"], first["action"]) == ("做多 · 过零", "开仓")
    assert (first["stop_price"], first["stop_order"], first["stop_cycle"]) == ("58000", "已挂", "7")
    assert (first["fetch_delay"], first["duration"]) == ("1.3 秒", "0.3 秒")
    assert rows[2]["stop_order"] == "未挂" and rows[2]["stop_cycle"] == DASH
    assert (rows[1]["stop_price"], rows[1]["stop_order"]) == (DASH, DASH)
    assert rows[1]["action"] == "出错：这一轮没取到 K 线" and rows[1]["error"] is True
    assert [r["cycle_note"] for r in rows] == ["", "", "", "第 39 轮的记录", "", ""]
    assert rows[4]["short_dmr"] == DASH and rows[4]["signal"] == DASH and rows[4]["first_selected"] == DASH


def test_task_summary_and_detail():
    data = {"cycle": {"cycle_id": 41, "timeframe": "30m", "finished_ms": START_MS - 108_000, "duration_ms": 12_000, "symbols": 12,
                      "ok": 11, "errors": 1, "skipped": 0, "opens": 1, "closes": 2, "settings_version": 7}, "items": []}
    assert EV.task_summary(data, tz=UTC) == ("最近一轮 2025-10-09 08:51:32 · 周期 30m · 耗时 12.0 秒 · 12 个币（正常 11 / 出错 1 / 跳过 0）"
                                             " · 开仓 1 · 平仓 2 · 设置版本 7")
    assert EV.task_summary({"items": [], "cycle": None}) == "还没有跑过一轮"
    detail = EV.task_detail({"symbol": "BTCUSDT", "cycles": [{"cycle_id": 41, "started_ms": START_MS, "signal": "SHORT",
                                                            "source": "correction", "action": "none", "permit": "denied",
                                                            "permit_reason": "gate_closed"}],
                             "orders": [{"kind": "open", "symbol": "BTCUSDT", "position_side": "LONG", "state": "FILLED",
                                         "raw_status": "dry", "sent_ms": START_MS}],
                             "gate_events": [{"id": 1, "ts_ms": START_MS, "cycle_id": 41, "reason": "leverage_cap", "symbol": "BTCUSDT",
                                              "detail": "总杠杆 10.2 / 10"}]}, tz=UTC)
    assert detail.symbol == "BTCUSDT"
    assert (detail.cycles[0]["signal"], detail.cycles[0]["action"]) == ("做空 · 纠错", "无：开仓闸已停止")
    assert (detail.orders[0]["kind"], detail.orders[0]["mode"]) == ("开仓", "演练")
    assert detail.gate_events[0] == {"time": "2025-10-09 08:53:20", "reason": "总杠杆到上限", "detail": "总杠杆 10.2 / 10"}


# ------------------------------------------------------------------ 订单成交页

def test_order_rows_handle_null_side_qty_symbol_of_stop_cancel_records():
    data = {"system": [
        {"client_order_id": "c-1", "purpose": "open", "symbol": "BTCUSDT", "side": "BUY", "position_side": "LONG", "kind": "open",
         "order_type": "MARKET", "qty": "0.010", "filled_qty": "0.010", "avg_price": "60000", "trigger_price": None,
         "state": "FILLED", "raw_status": "ok", "sent_ms": START_MS, "updated_ms": START_MS},
        {"client_order_id": None, "purpose": "stop", "symbol": None, "side": None, "position_side": None, "kind": "stop_cancel",
         "order_type": "STOP_MARKET", "qty": None, "filled_qty": None, "avg_price": None, "trigger_price": None,
         "state": "CANCELLED", "raw_status": "dry", "sent_ms": START_MS - 1_000, "updated_ms": None},
        {"client_order_id": "c-3", "kind": "stop_place", "symbol": "ETHUSDT", "position_side": "SHORT", "qty": "1",
         "trigger_price": "2500", "state": "REJECTED", "raw_status": "dry: -2021 Order would immediately trigger",
         "sent_ms": START_MS - 2_000},
    ], "exchange_algo": [{"algo_id": 9988, "symbol": "BTCUSDT", "position_side": "LONG", "trigger_price": "58000", "qty": "0.010",
                          "updated_ms": START_MS}], "snapshot_ms": START_MS}
    rows = EV.order_rows(data, tz=UTC)
    assert [(r["symbol"], r["side"], r["kind"], r["qty"], r["price"], r["result"], r["order_id"], r["mode"], r["reason"]) for r in rows] == [
        ("BTCUSDT", "多 LONG", "开仓", "0.010", "60000", "已执行", "c-1", "真实", DASH),
        (DASH, DASH, "撤止损", DASH, DASH, "已撤", DASH, "演练", DASH),
        ("ETHUSDT", "空 SHORT", "挂止损", "1", "2500", "失败", "c-3", "演练", "-2021 Order would immediately trigger"),
    ]
    assert rows[2]["failed"] is True and rows[0]["time"] == "2025-10-09 08:53:20"
    assert EV.algo_rows(data, tz=UTC) == [{"symbol": "BTCUSDT", "side": "多 LONG", "trigger_price": "58000", "qty": "0.010",
                                           "algo_id": "9988", "updated": "2025-10-09 08:53:20"}]
    assert EV.order_rows({"system": None}) == [] and EV.order_rows(None) == []


def test_fill_rows():
    data = {"items": [{"id": 1, "exchange_trade_id": 555, "exchange_order_id": "o-9", "symbol": "BTCUSDT", "side": "SELL",
                       "position_side": "LONG", "qty": "0.010", "price": "61000", "fee": "0.0244", "fee_asset": "USDT",
                       "realized_pnl": "10", "ts_ms": START_MS}]}
    assert EV.fill_rows(data, tz=UTC) == [{"time": "2025-10-09 08:53:20", "symbol": "BTCUSDT", "side": "卖出", "position_side": "多 LONG",
                                           "qty": "0.010", "price": "61000", "fee": "0.0244 USDT", "realized_pnl": "10",
                                           "order_id": "o-9", "trade_id": "555"}]
    assert EV.fill_rows({"items": []}) == []
    assert EV.FILLS_DRY_NOTE == "演练模式不查成交；真实模式下引擎在下单后的下一轮补记"


# ------------------------------------------------------------------ 操作结果（§6.6）

@pytest.mark.parametrize("op,status,result,text,tone", [
    ("partial_close", "running", {}, "指令已交给引擎，进行中……", "info"),
    ("partial_close", "succeeded", {"position_closed": False, "remaining_amount": 0.005, "outcome": "closed"},
     "已部分平仓，剩余 0.005", "ok"),
    ("partial_close", "succeeded", {"position_closed": True, "outcome": "closed"}, "已全部平掉", "ok"),
    ("close_one", "succeeded", {"position_closed": True, "outcome": "closed"}, "已平仓", "ok"),
    ("close_one", "succeeded", {"position_closed": True, "outcome": "closed_externally"}, "这笔仓已经不在了", "ok"),
    ("close_one", "succeeded", {"position_closed": None, "outcome": "closed"}, "已执行，请到持仓页核对", "ok"),
    ("partial_close", "succeeded", {"position_closed": None}, "已执行，请到持仓页核对", "ok"),
    ("close_one", "failed", {"message": "引擎拒绝：没有这笔仓"}, "引擎拒绝：没有这笔仓", "danger"),
    ("partial_close", "partial", {"message": "只平了一部分"}, "只平了一部分", "danger"),
    ("close_one", "rejected", {"message": "被拒绝"}, "被拒绝", "danger"),
    ("close_one", "unknown", {"message": "没有收到引擎回执"}, "结果未知：请到持仓页和 Binance 页面核对（没有收到引擎回执）", "unknown"),
    ("partial_close", "aborted", {"reason": "interrupted"}, "结果未知：请到持仓页和 Binance 页面核对（interrupted）", "unknown"),
])
def test_close_results(op, status, result, text, tone):
    ending = EV.close_result(op, status, result)
    assert (ending.text, ending.tone) == (text, tone)
    assert ending.done is (status not in ("running", "accepted"))


def test_close_results_list_warnings_and_timeout_text():
    ending = EV.close_result("close_one", "succeeded", {"position_closed": True, "warnings": ["stop_cancel_failed", None]})
    assert (ending.text, ending.tone, ending.warnings) == ("已平仓", "warn", ("stop_cancel_failed",))
    assert EV.close_still_running().text == "还在等引擎处理，请稍后到操作日志看结果"
    assert EV.ENGINE_POLL_LIMIT_S == 90.0 and EV.ENGINE_RUNNING_STATUSES == {"accepted", "running"}


def test_close_all_rows_and_warnings():
    items = [{"position_id": 1, "symbol": "BTCUSDT", "side": "LONG", "result": "closed", "detail": "", "remaining_amount": 0},
             {"position_id": None, "symbol": "ETHUSDT", "side": "SHORT", "result": "closed", "detail": "", "remaining_amount": 0.4},
             {"position_id": None, "symbol": "DOGEUSDT", "side": None, "result": "skipped", "detail": "no_engine_record",
              "remaining_amount": None},
             {"position_id": 4, "symbol": "SOLUSDT", "side": "LONG", "result": "failed", "detail": "close_order_not_submitted",
              "remaining_amount": None}]
    rows = EV.close_all_rows(items)
    assert [(r["symbol"], r["side"], r["result"], r["detail"]) for r in rows] == [
        ("BTCUSDT", "多 LONG", "已平", ""),
        ("ETHUSDT", "空 SHORT", "已平", "交易所上还剩 0.4"),
        ("DOGEUSDT", "", "已跳过", "账户里有、引擎没有记录：没有动它，请在 Binance 页面处理"),
        ("SOLUSDT", "多 LONG", "失败", "close_order_not_submitted"),
    ]
    ending = EV.close_all_ending("succeeded", {"warnings": ["account_positions_unreadable", "EULUSDT: exchange_remainder_untracked 12.5",
                                                            "something else"]})
    assert ending.text == "引擎已执行，但带有警告，请到持仓页和 Binance 页面核对" and ending.tone == "warn"
    assert ending.warnings == ("平完之后没能读到账户持仓：账户里有没有引擎没记录的仓，不知道", "EULUSDT 下了平仓单，交易所上还剩 12.5",
                               "something else")
    assert EV.close_all_ending("succeeded", {"warnings": []}) is None
    assert EV.close_all_ending("failed", {"warnings": ["x"]}) is None
    assert EV.warning_text("exchange_remainder_untracked") == "exchange_remainder_untracked"  # 认不出币种：原样


def test_switch_unknown_and_targets():
    assert EV.ENGINE_SWITCH_TARGETS == ("m1", "m2")
    ending = EV.switch_unknown({"status": "unknown", "reason": "没有收到引擎回执"})
    assert (ending.text, ending.tone) == ("切换结果未知：引擎的模型可能已经变了，请看状态条的『生效模型』一格和操作日志（没有收到引擎回执）",
                                          "unknown")
    assert EV.switch_unknown({"status": "succeeded"}) is None and EV.switch_unknown({"status": "failed"}) is None
    assert EV.SWITCH_RUNNING_TEXT == "切换进行中：等引擎回执"
