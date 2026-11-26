"""v3 国际化（W1-A）：纯逻辑模块与表格定义的英文输出。

- 英文（``locale_scope("en-US")``）下，各模块代表性函数产出的界面文字没有汉字；内核给的自由文本原样透传（断言它确实原样）。
- 判断逻辑不依赖显示文字：同一份数据在中英文下的启用状态、语气、行类名、分组完全相同。
- 中文下抽样输出与 v2 逐字节相同；AG Grid 的 ``localeText`` 是中文界面的一处有意可见变化（见 evidence/V3/W1-A/visible-changes.md）。
- 英文目录按区域自成一体：纯逻辑模块用到的源文都在 ``en_US/core.py``，表格用到的都在 ``en_US/grids.py``。
"""
from __future__ import annotations

import ast
import math
import re
from dataclasses import asdict, is_dataclass
from datetime import timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from console_kit import (START_MS, ManualClock, make_alert, make_candles, make_oplog_item, make_position, make_stat_block, make_state,
                         make_trade, make_trades, make_watchlist)
from dmr_console import configview as C
from dmr_console import devtools as D
from dmr_console import fmt as F
from dmr_console import labels as L
from dmr_console import operations as O
from dmr_console import state as S
from dmr_console import tradeviews as T
from dmr_console import views as V
from dmr_console.client import KernelClient, KernelError, KernelUnreachable, LoginResult, _unreachable
from dmr_console.components import grids as G
from dmr_console.i18n import EN_US, ZH_CN, current_locale, locale_scope, tr
from dmr_console.i18n.en_US import core as core_catalog
from dmr_console.i18n.en_US import grids as grids_catalog
from dmr_console.link import LinkStatus
from dmr_console.live import LiveController
from dmr_console.service import ConsoleService
from dmr_console.session import ConsoleSession, SessionStore

WEBUI = Path(__file__).resolve().parents[2]
CJK = re.compile(r"[　-〿㐀-䶿一-鿿＀-￯]")
UTC7 = timezone(timedelta(hours=7))
N = START_MS
OK = LinkStatus(last_ok_ms=N)

CORE_MODULES = ("labels", "state", "views", "tradeviews", "operations", "fmt", "configview", "client", "live", "service", "devtools")
GRID_MODULES = ("components/grids", "components/gridslot")


def strings(value: Any) -> list[str]:
    """把结果里所有的字符串摊平（数据类、字典的键与值、列表、元组）。"""
    if isinstance(value, str):
        return [value]
    if is_dataclass(value) and not isinstance(value, type):
        return strings(asdict(value))
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in strings(k) + strings(v)]
    if isinstance(value, (list, tuple, set, frozenset)):
        return [s for item in value for s in strings(item)]
    return []


def assert_no_cjk(value: Any, *, kernel: tuple[str, ...] = ()) -> None:
    """``value`` 里的文字去掉内核原文（``kernel``）后不含汉字与全角标点。"""
    leaks = []
    for text in strings(value):
        rest = text
        for piece in kernel:
            rest = rest.replace(piece, "")
        if CJK.search(rest):
            leaks.append(text)
    assert leaks == [], "英文输出里有汉字：\n" + "\n".join(leaks)


def en(fn, *args, **kwargs):
    with locale_scope(EN_US):
        return fn(*args, **kwargs)


def ascii_state(**over: Any) -> dict:
    """内核自由文本全换成 ASCII 的 /state 样例：英文下整份状态条应当一个汉字都没有。"""
    base = make_state(**over)
    for entry in base["allowed"].values():
        if entry.get("reason"):
            entry["reason"] = "kernel says no"
    base["button_meanings"] = {key: f"kernel meaning of {key}" for key in base["button_meanings"]}
    base["list"]["reason"] = "list feed arrives in M4"
    return base


# ------------------------------------------------------------------ fmt


def test_time_units_translate_but_numbers_and_timestamps_do_not():
    cases = {0: "Just now", 3_000: "3s ago", 90_000: "1m ago", 7_200_000: "2h ago", 3 * 86_400_000: "3d ago"}
    for delta, text in cases.items():
        assert en(F.fmt_age, delta) == text
    assert en(F.fmt_span, 45_000) == "45s" and en(F.fmt_span, 120_000) == "2m" and en(F.fmt_span, 125_000) == "2m 5s"
    assert en(F.fmt_span, 3_600_000) == "1h" and en(F.fmt_span, 7_265_000) == "2h 1m"
    assert en(F.fmt_remaining, 0) == "Expired" and en(F.fmt_remaining, 61_000) == "1m 1s"
    # 数字与时间格式两种语言一致
    for fn, arg in ((F.fmt_money, "1234567.005"), (F.fmt_signed_money, "3"), (F.fmt_pct, "12.5"), (F.fmt_number, "0.00010")):
        assert en(fn, arg) == fn(arg)
    assert en(F.fmt_time, N, UTC7) == F.fmt_time(N, UTC7) == "2025-10-09 15:53:20"
    assert en(F.fmt_age, None) == F.DASH == "—"
    # 中文逐字节不变
    assert (F.fmt_age(0), F.fmt_age(3_000), F.fmt_span(125_000), F.fmt_span(7_265_000), F.fmt_remaining(0)) == \
        ("刚刚", "3 秒前", "2 分 5 秒", "2 小时 1 分", "已到期")


# ------------------------------------------------------------------ labels


def test_every_label_table_translates_and_unknown_codes_pass_through():
    tables = {name: table for name, table in vars(L).items() if name.endswith("_LABELS") and isinstance(table, dict)}
    assert len(tables) >= 20
    with locale_scope(EN_US):
        for name, table in tables.items():
            for code in table:
                text = L.label_of(table, code)
                assert text and not CJK.search(text), (name, code, text)
        assert L.label_of(L.SIDE_LABELS, "LONG") == "Long" and L.label_of(L.OPERATION_LABELS, "close_all") == "Close all positions"
        assert L.label_of(L.OWNERSHIP_LABELS, "takeover") == "Takeover" and L.label_of(L.ALERT_LEVEL_LABELS, "info") == "Info"
        assert L.label_of(L.SIDE_LABELS, "brand_new") == "brand_new" and L.label_of(L.SIDE_LABELS, None) == ""
        assert L.label_of(L.SIDE_LABELS, 7) == "7"
        # 模块常量仍是源文：页面直接用常量时自己 tr()（W2）
        assert L.SIDE_LABELS["LONG"] == "多 LONG" and L.TITLE == "DMR 控制台" and tr(L.TITLE) == "DMR Console"
    assert L.label_of(L.SIDE_LABELS, "LONG") == "多 LONG"


# ------------------------------------------------------------------ state


def test_status_bar_in_english_has_no_chinese_at_all_when_the_kernel_text_is_ascii():
    lost = LinkStatus(lost=True, reason=en(lambda: _unreachable("connect", "ConnectError").reason), kind="connect",
                      lost_since_ms=N - 75_000, failures=2)
    states = {
        "default": ascii_state(),
        "busy": ascii_state(model={"gate": "running", "suppressions": [{"code": "recovering", "label": "恢复中"}, {"code": "clock_skew"}],
                                   "op_locks": [{"code": "switching", "label": "切换中", "owner": "admin", "expires_ms": N + 125_000}],
                                   "run_mode": {"code": "polling_degraded", "label": "仅轮询降级"}},
                            counts={"managed": 2, "taking_over": 1, "closing": 1, "unprotected": 1, "pending": 2, "external": 3},
                            list={"known": True, "valid": True, "member_count": 1, "valid_until_ms": N + 7_265_000},
                            stream={"state": "reconnecting"}, position_mode={"dual_side": False}, restrictions={"restricted": True},
                            limits={"used": 28, "reserved": 1, "cap": 30, "stale": True},
                            risk={"daily_loss_tripped": True, "reasons": ["daily loss"], "trades_remaining": 1},
                            seat={"mine": True, "lease_until_ms": N + 45_000}, heartbeat_ms=N - 100_000, env="mainnet_live", standin=False),
        "other": ascii_state(seat={"holder_operator": "bob", "lease_until_ms": N - 1}, list={"known": True, "valid": False, "reason": ""},
                             risk={"limits_missing": ["daily_loss_limit"], "daily_loss_limit": None, "max_drawdown_pct": None},
                             reconcile={"positions": {"last_ms": None, "status": "never"},
                                        "orders": {"last_ms": N - 9_000, "status": "mismatch"}}),
        "stale": ascii_state(risk={"stale": True}, account={"at_ms": N - 120_000}),
    }
    for name, state in states.items():
        for link in (OK, lost):
            for fetched in (None, N - 3_000):
                bar = en(S.build_status_bar, state, link, now_ms=N, fetched_ms=fetched, tz=UTC7)
                assert_no_cjk(bar)
                assert len(bar.chips) == len(S.STATUS_BAR_FIELDS)
    assert_no_cjk(en(S.build_status_bar, None, OK, now_ms=N, fetched_ms=None))
    bar = en(S.build_status_bar, states["busy"], lost, now_ms=N, fetched_ms=N - 3_000, tz=UTC7)
    assert bar.chip("model").label == "Active model" and bar.chip("seat").text == "Held by this session (time left: 45s)"
    assert bar.chip("run_mode").text == "Degraded (polling only)"  # 已知代码：内核给的 label 不再盖过译文
    assert bar.chip("suppressions").text == "Recovering, Clock skew"
    assert bar.chip("op_locks").detail == "Switching, held by admin, time left: 2m 5s"
    assert bar.chip("list").text == "Valid (1 member, time left: 2h 1m)"
    assert bar.chip("margin_symbols").text == "1 left (used 28 + reserved 1 / cap 30)"
    assert bar.chip("margin_trades").text == "1 entry left"
    assert bar.chip("risk").text == "Tripped: daily loss"
    assert bar.banner("lost").text == "Lost connection to the kernel: use the command-line emergency tool, or act directly on Binance"
    assert bar.banner("lost").detail == "Cannot connect to the kernel (ConnectError); disconnected for 1m 15s"
    assert bar.banner("live") is not None and bar.updated_text == "Data from before the connection was lost (updated 15:53:17)"


def test_kernel_free_text_in_the_status_bar_passes_through_unchanged():
    kernel = ("名单同步在 M4 接入", "日亏损触发", "账户快照尚未取得", "内核给的新抑制原因")
    state = make_state(risk={"daily_loss_tripped": True, "reasons": [kernel[1]]},
                       model={"suppressions": [{"code": "brand_new", "label": kernel[3]}]})
    bar = en(S.build_status_bar, state, OK, now_ms=N, fetched_ms=N, tz=UTC7)
    assert bar.chip("list").text == f"Not connected: {kernel[0]}"
    assert bar.chip("risk").text == f"Tripped: {kernel[1]}"
    assert bar.chip("suppressions").text == kernel[3]  # 本地表里没有的新代码：内核原文兜底
    unknown = en(S.build_status_bar, make_state(account={"known": False, "reason": kernel[2]}), OK, now_ms=N, fetched_ms=N)
    assert unknown.chip("account").text == "Unknown" and unknown.chip("account").detail == kernel[2]
    assert_no_cjk(bar, kernel=kernel)


def test_known_codes_keep_the_kernel_label_in_chinese_but_use_the_translation_in_english():
    state = make_state(model={"run_mode": {"code": "normal", "label": "内核措辞的正常"},
                              "suppressions": [{"code": "recovering", "label": "内核措辞的恢复中"}]})
    zh = S.build_status_bar(state, OK, now_ms=N, fetched_ms=N)
    assert zh.chip("run_mode").text == "内核措辞的正常" and zh.chip("suppressions").text == "内核措辞的恢复中"  # 与 v2 相同
    english = en(S.build_status_bar, state, OK, now_ms=N, fetched_ms=N)
    assert english.chip("run_mode").text == "Normal" and english.chip("suppressions").text == "Recovering"


def test_buttons_reasons_and_the_allowed_table_in_english():
    lost = LinkStatus(lost=True, reason="x", kind="connect")
    states = en(S.button_states, ascii_state(), lost, operations_enabled=True)
    assert {s.reason for s in states.values()} == {tr(S.LOST_MESSAGE, EN_US)}
    assert [s.label for s in states.values()] == ["Start", "Stop", "Partial close", "Close all positions", "Switch model"]
    assert_no_cjk(states)
    assert en(S.button_states, None, OK, operations_enabled=True)["start"].reason == "Kernel state not received yet"
    assert en(S.button_states, ascii_state(), OK)["start"].reason == \
        "Read-only in this version: operation buttons will be enabled in a later version"
    refused = make_state(seat={"mine": True}, allowed={"stop": {"allowed": False, "reason": "开仓闸已关闭"}})
    states = en(S.button_states, refused, OK, operations_enabled=True)
    assert states["stop"].reason == "开仓闸已关闭" == states["stop"].kernel_reason  # 内核原因原样
    assert states["start"].meaning == "打开开仓闸，按信号自动开仓"  # 内核给的含义原样
    assert states["switch"].meaning == "Switch the active model: preview first, then confirm"
    no_reason = make_state(seat={"mine": True}, allowed={"stop": {"allowed": False, "reason": ""}})
    assert en(S.button_states, no_reason, OK, operations_enabled=True)["stop"].reason == \
        "The kernel does not allow this operation right now"
    kernel_ok = make_state(allowed={"partial_close": {"allowed": True}, "close_one": {"allowed": True}})
    seatless = en(S.row_action_states, kernel_ok, OK, operations_enabled=True)
    assert {s.reason for s in seatless.values()} == {"Acquire the operator seat first"}
    rows = en(S.allowed_rows, make_state(allowed={"dev_test_open": {"allowed": True, "note": "只在替身"}}))
    by_key = {row["key"]: row for row in rows}
    assert by_key["start"]["text"] == "Allowed" and by_key["stop"]["text"] == "Not allowed" and by_key["stop"]["reason"] == "开仓闸已关闭"
    assert by_key["dev_test_open"]["label"] == "dev_test_open" and by_key["dev_test_open"]["note"] == "只在替身"
    assert_no_cjk(rows, kernel=("开仓闸已关闭", "没有托管持仓", "没有待确认的切换", "没有进行中的批量操作", "只在替身"))


def test_takeover_buttons_follow_display_rules_by_code_not_by_comparing_texts():
    """原先按 ``base.reason == NO_ANSWER_REASON`` 判断（英文下译文与源文不等会走错分支）；现在按代码判断，中英文结果一致。"""
    mine_m1 = make_state(seat={"mine": True})
    english = en(S.position_action_states, mine_m1, OK, operations_enabled=True)
    assert english["takeover"].reason == "Takeover is only available while Model 2 is active (switch to Model 2 first)"
    assert [k for k, s in english.items() if s.enabled] == ["ignore", "restore", "cancel_takeover", "hand_stop_to_system"]
    m2 = make_state(seat={"mine": True}, model={"active": "m2"})
    assert all(s.enabled for s in en(S.position_action_states, m2, OK, operations_enabled=True).values())
    kernel_says = make_state(seat={"mine": True}, model={"active": "m2"}, allowed={"takeover": {"allowed": False, "reason": "内核：不在清单"}})
    assert en(S.position_action_states, kernel_says, OK, operations_enabled=True)["takeover"].reason == "内核：不在清单"


LINKS = (OK, LinkStatus(lost=True, reason="x", kind="timeout", lost_since_ms=N - 1_000))
LOGIC_STATES = (None, make_state(), make_state(seat={"mine": True}), make_state(seat={"mine": True}, model={"active": "m2"}),
                make_state(seat={"mine": True}, model={"active": "m3"}, allowed={"start": {"allowed": False, "reason": "预留"}}),
                make_state(seat={"holder_operator": "bob"}, risk={"daily_loss_tripped": True}, counts={"unprotected": 2}),
                make_state(stream={"state": "stale"}, reconcile={"positions": {"status": "mismatch"}}, limits={"stale": True}),
                {**make_state(), "allowed": {}})


@pytest.mark.parametrize("state", LOGIC_STATES)
def test_enabled_flags_tones_and_row_classes_are_identical_in_both_languages(state):
    def logic():
        out = []
        for link in LINKS:
            for ops in (False, True):
                for fn in (S.button_states, S.row_action_states, S.position_action_states):
                    out.append({k: (s.enabled, s.kernel_allowed) for k, s in fn(state, link, operations_enabled=ops).items()})
            bar = S.build_status_bar(state, link, now_ms=N, fetched_ms=N, tz=UTC7)
            out.append([(c.key, c.tone) for c in bar.chips] + [(b.key, b.tone) for b in bar.banners] + [bar.stale, bar.has_data])
        out.append([(r["key"], r["allowed"]) for r in S.allowed_rows(state)])
        return out

    assert en(logic) == logic()


# ------------------------------------------------------------------ views


def test_position_groups_and_rows_in_english():
    positions = [make_position(),
                 make_position(id=2, symbol="ETHUSDT", side="SHORT", status="taking_over", ownership="takeover", protection_state="none",
                               stop_note="K 线不足以计算 ATR", consistent=False, exchange_qty="0.5", has_unconfirmed_orders=None,
                               open_time_estimated=True, margin_mode="isolated"),
                 make_position(id=3, is_mixed=True, closing=True, has_stop_on_exchange=False)]
    external = [make_position(id=9, status="pending", pending_reason="out_of_scope", pending_flags=["preexisting", "legacy"],
                              origin_note="来源备注")]
    groups = en(V.group_positions, positions, external, tz=UTC7)
    assert [g.title for g in groups] == ["Strategy positions", "Mixed", "Takeover positions", "AI positions", "Other ownership",
                                         "Pending confirmation", "External positions (ignored)"]
    rows = {row["id"]: row for g in groups for row in g.rows}
    assert rows[2]["stop"] == "58000 (K 线不足以计算 ATR)" and rows[9]["note"] == "来源备注"  # 止损说明与来源备注是内核原文
    assert rows[2]["consistent"] == "Mismatched (exchange 0.5)" and rows[2]["unconfirmed"] == "Unknown"
    assert rows[2]["opened"].endswith(" (estimated)") and rows[2]["leverage"] == "5x Isolated" and rows[2]["status"] == "Taking over"
    assert rows[1]["side"] == "Long" and rows[1]["protection"] == "System protection" and rows[1]["exchange_stop"] == "Yes"
    assert rows[3]["closing"] == "Yes" and rows[3]["exchange_stop"] == "None"
    assert rows[9]["pending_reason"] == "Not on the takeover list" and rows[9]["flags"] == "preexisting, legacy"
    assert_no_cjk(groups, kernel=("K 线不足以计算 ATR", "来源备注"))
    # 分组、行与危险/提醒标记与中文完全相同
    zh = V.group_positions(positions, external, tz=UTC7)
    assert [(g.key, [(r["id"], r["danger"], r["warn"]) for r in g.rows]) for g in groups] == \
        [(g.key, [(r["id"], r["danger"], r["warn"]) for r in g.rows]) for g in zh]


def test_watchlist_rows_and_summary_in_english_keep_the_kernel_reasons():
    data = make_watchlist(members=[{"symbol": "BTCUSDT", "direction": "LONG", "score": "8.5", "held": True, "avoid_reason": None},
                                   {"symbol": "ETHUSDT", "direction": "SHORT", "held": False, "avoid_reason": "外部仓：已有手动持仓"},
                                   {"symbol": "XRPUSDT", "direction": "LONG", "held": False, "avoid_reason": "无"}])
    rows = en(V.watchlist_rows, data, tz=UTC7)
    assert [(r["held"], r["avoid"], r["row_class"]) for r in rows] == \
        [("Held", "None", ""), ("No", "外部仓：已有手动持仓", "dmr-row-warn"), ("No", "无", "")]
    # 标黄按内核原文判断，与中文一致（内核恰好写「无」时不标）
    assert [r["row_class"] for r in V.watchlist_rows(data, tz=UTC7)] == [r["row_class"] for r in rows]
    assert en(V.rejected_rows, data) == V.rejected_rows(data)  # 全是内核原文
    summary = en(V.watchlist_summary, data, now_ms=N, tz=UTC7)
    assert summary == {"status": "Valid", "tone": "ok", "count": "3 members", "valid_until": "2025-10-09 16:53:20 (1h)",
                       "date": "2025-10-09", "fetched": "3s ago"}
    invalid = en(V.watchlist_summary, make_watchlist(valid=False, reason="名单接口超时", valid_until_ms=N - 1), now_ms=N, tz=UTC7)
    assert invalid["status"] == "Invalid: 名单接口超时" and invalid["valid_until"] == "2025-10-09 15:53:19 (expired)"
    assert en(V.watchlist_summary, None, now_ms=N)["status"] == "No data yet"


def test_alert_and_oplog_rows_translate_only_the_console_words():
    alerts = [make_alert(), make_alert(id=6, level="critical", delivered=False), make_alert(id=7, level="info", delivered=None)]
    rows = en(V.alert_rows, alerts, tz=UTC7)
    assert [(r["level"], r["delivered"], r["message"], r["kind"]) for r in rows] == \
        [("Warning", "Delivered", "数据流中断 3 秒", "stream_gap"), ("Critical", "Not delivered", "数据流中断 3 秒", "stream_gap"),
         ("Info", "—", "数据流中断 3 秒", "stream_gap")]
    assert [r["tone"] for r in rows] == [r["tone"] for r in V.alert_rows(alerts, tz=UTC7)]
    items = [make_oplog_item(), make_oplog_item(id=11, before={"说明": "内核写的"}, after="x" * 100)]
    assert en(V.oplog_rows, items, tz=UTC7) == V.oplog_rows(items, tz=UTC7)  # 操作日志全是内核原文


# ------------------------------------------------------------------ tradeviews


def test_trade_rows_filters_and_statistics_in_english():
    trades = make_trades(make_trade(), make_trade(id=2, open_time_estimated=True, is_mixed=True, model="op", side="SHORT",
                                                  ownership="takeover", exit_reason="close_all", duration_ms=125_000))
    rows = en(T.trade_rows, trades, tz=UTC7)
    assert rows[0]["entry_reason"] == "名单做多 BTCUSDT（分数 8.5）"  # 入场原因是内核原文
    assert (rows[0]["side"], rows[0]["model"], rows[0]["exit_reason"], rows[0]["duration"]) == ("Long", "Model 1", "Stop-loss", "1h")
    assert (rows[1]["opened"], rows[1]["mixed"], rows[1]["model"], rows[1]["exit_reason"], rows[1]["duration"]) == \
        ("~2025-10-09 13:53:20", "Mixed", "Manual", "Close all", "2m 5s")
    assert_no_cjk(rows, kernel=("名单做多 BTCUSDT（分数 8.5）",))
    problems = [en(T.trade_query, symbol="", ownership=None, model=None, side=None, since=since, until=until, tz=UTC7)[1]
                for since, until in (("昨天", ""), ("", "2025/10/09"), ("2025-10-10", "2025-10-09"))]
    assert problems == ["Start date must be in YYYY-MM-DD format (e.g. 2025-10-09)",
                        "End date must be in YYYY-MM-DD format (e.g. 2025-10-09)", "Start date cannot be later than end date"]
    head = en(T.stats_headline, make_stat_block(profit_loss_ratio=None))
    assert [(h["label"], h["note"]) for h in head] == [("Profit/loss ratio", "No losing trades"), ("Return on notional", ""),
                                                       ("Win rate", "")]
    assert en(T.stats_headline, {})[0]["note"] == "No data yet"
    assert en(T.stats_headline, make_stat_block(count=0))[1]["note"] == "No trades yet"
    details = en(T.stats_details, make_stat_block())
    assert [d["label"] for d in details] == ["Trades", "Total net PnL", "Gross PnL", "Fees", "Funding", "Average holding time",
                                             "Largest win", "Largest loss"]
    assert details[5]["value"] == "1h 30m"
    zh_values = [d["value"] for d in T.stats_details(make_stat_block())]
    assert [d["value"] for d in details if d["key"] != "avg_duration"] == [v for v in zh_values if v != "1 小时 30 分"]  # 数值一致
    groups = [{"key": "m1", "stats": make_stat_block()}, {"key": "takeover", "stats": make_stat_block()}, {"key": "BTCUSDT", "stats": {}}]
    assert [r["key"] for r in en(T.stats_group_rows, groups, "model")] == ["Model 1 · Fully automated quant trading", "takeover", "BTCUSDT"]
    assert [r["key"] for r in en(T.stats_group_rows, groups, "ownership")] == ["m1", "Takeover", "BTCUSDT"]


def test_kline_option_names_follow_the_locale_and_the_legend_still_excludes_stop_lines():
    option = en(T.kline_option, make_candles(8), tz=UTC7)
    names = [s["name"] for s in option["series"]]
    assert names == ["Candles", "DMR", "Open position", "Close position", "Stop-loss 1", "Stop-loss 2"]
    # 页面按「不在图例里的折线 = 止损线」定位样式：英文下这条规则照样成立
    assert option["legend"]["data"] == ["Candles", "DMR", "Open position", "Close position"]
    stop_lines = [s["name"] for s in option["series"] if s["type"] == "line" and s["name"] not in option["legend"]["data"]]
    assert stop_lines == ["Stop-loss 1", "Stop-loss 2"]
    assert en(T.kline_summary, make_candles(6)) == "Candles: 6 · Entry markers: 1 · Exit markers: 1 · Stop-loss lines: 2"
    assert en(T.kline_summary, None) == "No candle data yet"
    zh = T.kline_option(make_candles(8), tz=UTC7)
    assert [s["name"] for s in zh["series"]] == ["K线", "DMR", "开仓", "平仓", "止损 1", "止损 2"]
    rest = lambda o: {k: v for k, v in o.items() if k not in ("series", "legend")}  # noqa: E731
    assert rest(option) == rest(zh)


# ------------------------------------------------------------------ operations


def test_operation_result_texts_in_english_keep_the_kernel_message():
    assert en(O.error_text, "seat_taken", "席位已被 bob 持有") == '席位已被 bob 持有 (You can use "Force takeover" with your password)'
    assert en(O.error_text, "reauth_required", "口令已过期") == "Password re-entry required: 口令已过期"
    assert en(O.error_text, "seat_required", "") == "Acquire the operator seat first"
    assert en(O.error_text, "not_allowed", "内核说不行") == "内核说不行"
    assert en(O.error_text, "weird", "") == "The kernel rejected the request (weird)"
    assert en(O.check_rows, {"checks": [{"ok": True, "name": "数据流", "detail": "已连接"}, {"ok": False, "name": "对账"}]}) == \
        [("Passed", "数据流", "已连接"), ("Failed", "对账", "")]
    view = en(O.close_all_view, {"included": [make_position()], "excluded": [{"position": make_position(side="SHORT"), "reason": "不在范围"}]})
    assert view.included == ["BTCUSDT Long · Qty 0.010"] and view.excluded == ["BTCUSDT Short · Qty 0.010: 不在范围"]
    rows = en(O.per_position_rows, [{"position_id": 1, "symbol": "BTCUSDT", "side": "LONG", "result": r, "detail": "内核细节"}
                                    for r in O.PER_POSITION_LABELS])
    assert [r["result"] for r in rows] == ["Closed", "Closed externally", "Failed", "Unknown", "Skipped", "Aborted", "Timed out"]
    assert {r["detail"] for r in rows} == {"内核细节"}
    switch = en(O.switch_view, {"counts_by_ownership": {"strategy": 2, "takeover": 1, "ai": 0, "none": 3}, "notes": ["内核说明"]}, target="m2")
    assert switch.counts_text == "Strategy 2, Takeover 1, AI 0, Unassigned 3" and switch.notes == ["内核说明"]
    assert en(O.switch_view, {}, target="m1").counts_text == "No positions"
    texts = [en(O.intent_result_text, status, result) for status, result in
             (("succeeded", {"state": "filled"}), ("failed", {"state": "rejected", "reason": "名义金额过小"}), ("unknown", {}),
              ("succeeded", {"submitted": False}), ("", {}))]
    assert texts == ["Completed, Intent state filled", "Rejected or failed, Intent state rejected, Reason: 名义金额过小",
                     "Result unknown (timed out before reaching a final state)", "Intent not submitted", "Kernel returned no status"]
    # 弹窗里直接用的选项表仍是源文（W2 在使用处 tr）；译文都在目录里
    for table in (O.SCOPE_LABELS, O.MODE_LABELS, O.CANCEL_MODE_LABELS, O.SHORT_CROSS_LABELS, O.LONG_TREND_LABELS):
        assert all(CJK.search(v) for v in table.values()) and not any(CJK.search(tr(v, EN_US)) for v in table.values())


# ------------------------------------------------------------------ configview


def test_config_view_in_english_keeps_kernel_names_and_groups():
    items = [
        {"key": "symbols", "label": "合约名单", "value": [], "group": "名单", "apply": "立即", "affects_existing": True},
        {"key": "flag", "label": "开关", "value": True, "default": None},
        {"key": "m3_ai_tier", "label": "AI 档", "value": "off", "choices": ["off", "shadow"], "group": "模型3"},
    ]
    groups = en(C.config_groups, items)
    assert [g.name for g in groups] == ["名单", "Other", "模型3"]  # 内核组名原样；缺省组按当前语言
    rows = {r.key: r for g in groups for r in g.rows}
    assert (rows["symbols"].label, rows["symbols"].value_text, rows["symbols"].apply_text, rows["symbols"].affects_text) == \
        ("合约名单", "(empty)", "立即", "Affects existing positions")
    assert (rows["flag"].value_text, rows["flag"].default_text, rows["flag"].affects_text) == \
        ("Yes", "Not set", "Does not affect existing positions")
    assert rows["m3_ai_tier"].readonly_note == "Changing tiers requires the deployment-level switch" and not rows["m3_ai_tier"].editable
    assert [g.name for g in C.config_groups(items)] == ["名单", "其他", "模型3"]  # 中文不变
    assert en(C.parse_input, rows["m3_ai_tier"], "veto") == (None, "Must be one of off, shadow")
    assert en(C.parse_input, rows["flag"], "yes") == (None, "Choose yes or no")
    number = C.ConfigRow(**{**asdict(rows["flag"]), "kind": "decimal"})
    integer = C.ConfigRow(**{**asdict(rows["flag"]), "kind": "int"})
    assert en(C.parse_input, number, "") == (None, "Cannot be empty") and en(C.parse_input, number, "abc") == (None, "Must be a number")
    assert en(C.parse_input, integer, "1.5") == (None, "Must be an integer")
    assert en(C.format_value, False) == "No" and en(C.format_value, ["A", "B"]) == "A, B"
    # 内核恰好也叫「其他」、又没有用到缺省组时，组名是内核原文
    assert [g.name for g in en(C.config_groups, [{"key": "k", "value": 1, "group": "其他"}])] == ["其他"]


# ------------------------------------------------------------------ client / live / service / devtools


def test_console_written_connection_errors_follow_the_locale():
    assert en(lambda: _unreachable("connect", "ConnectError").reason) == "Cannot connect to the kernel (ConnectError)"
    assert en(lambda: _unreachable("timeout").reason) == "Kernel request timed out"
    assert _unreachable("timeout").reason == "请求内核超时"

    def interpret(status: int, content: bytes):
        try:
            KernelClient._interpret(httpx.Response(status, content=content))
        except KernelUnreachable as exc:
            return exc.reason
        except KernelError as exc:
            return exc.message
        return None

    assert en(interpret, 200, b"oops") == "Cannot parse the kernel response (HTTP 200, body is not JSON)"
    assert en(interpret, 404, b"plain") == "Kernel returned HTTP 404"
    assert en(interpret, 409, '{"code": "stale_version", "message": "版本已变"}'.encode()) == "版本已变"  # 内核信封原样
    with locale_scope(EN_US):
        with pytest.raises(KernelUnreachable) as caught:
            KernelClient._object([], "登录响应")
    assert caught.value.reason == "Cannot parse the kernel response (Login response is not a JSON object)"


async def test_controller_errors_and_service_messages_follow_the_locale():
    session = ConsoleSession(browser_id="b", token="t", operator="admin", session_id="1", idle_timeout_min=30, opened_ms=N, last_seen_ms=N)
    controller = LiveController(None, session, ManualClock())
    with locale_scope(EN_US):
        controller._absorb([("state", RuntimeError("boom"), controller._store),
                            ("oplog", KernelError(503, "busy", "内核忙"), controller._store)])
    assert controller.errors == {"state": "Internal error (RuntimeError)", "oplog": "内核忙"}

    class Api:
        def __init__(self, exc: BaseException | None) -> None:
            self.exc = exc

        async def login(self, username: str, password: str) -> LoginResult:
            if self.exc:
                raise self.exc
            return LoginResult(token="t", operator="admin", session_id="1", idle_timeout_min=30)

        async def logout(self, token: str) -> None:
            if self.exc:
                raise self.exc

    clock = ManualClock()
    cases = {
        KernelUnreachable("x"): "Lost connection to the kernel: use the command-line emergency tool, or act directly on Binance",
        KernelError(401, "bad_credentials", "口令不对"): "Incorrect username or password",
        KernelError(429, "rate_limited", "", {"retry_after_s": 12.2}): "Too many failed sign-in attempts: try again in 13s",
        KernelError(429, "rate_limited", ""): "Too many failed sign-in attempts: try again later",
        KernelError(403, "disabled", "账号已停用"): "账号已停用",
        KernelError(403, "disabled", ""): "Sign-in rejected by the kernel (disabled)",
        RuntimeError("boom"): "Internal error during sign-in: check the console log",
    }
    with locale_scope(EN_US):
        for exc, message in cases.items():
            outcome = await ConsoleService(api=Api(exc), clock=clock, sessions=SessionStore(clock)).login("b-1", "admin", "pw")
            assert outcome.message == message, exc
        service = ConsoleService(api=Api(None), clock=clock, sessions=SessionStore(clock))
        assert (await service.login("", "admin", "pw")).message == "Invalid browser session: refresh the page and try again"
        assert (await service.login("b-2", " ", "pw")).message == "Enter your username and password"
        assert (await service.login("b-2", "admin", "pw")).ok
        service.api = Api(KernelUnreachable("x"))
        assert (await service.logout("b-2")).message == \
            "Signed out. The kernel has not confirmed yet; the session will expire automatically after a period of inactivity."
    assert (await ConsoleService(api=Api(KernelError(401, "bad_credentials", "")), clock=clock,
                                 sessions=SessionStore(clock)).login("b-3", "admin", "pw")).message == "用户名或口令错误"


async def test_dev_tool_errors_follow_the_locale_and_keep_the_stand_in_message(tmp_path):
    token = tmp_path / "manual.token"
    with locale_scope(EN_US):
        dev = D.StandinDev("http://127.0.0.1:18220", token, transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
        with pytest.raises(D.StandinError, match="^Cannot read the manual token file manual.token: "):
            await dev.faults()
        token.write_text("")
        with pytest.raises(D.StandinError, match="^The manual token file manual.token is empty$"):
            await dev.faults()
        token.write_text("secret")
        with pytest.raises(ValueError, match="^Unknown fault switch: 'bogus'$"):
            await dev.set_fault("bogus", True)
        with pytest.raises(ValueError, match="^Price override needs one of price, pct or clear$"):
            await dev.price_override("X")
        await dev.aclose()
        rejected = D.StandinDev("http://127.0.0.1:18220", token,
                                transport=httpx.MockTransport(lambda r: httpx.Response(400, json={"msg": "unknown symbol 某币"})))
        with pytest.raises(D.StandinError) as caught:
            await rejected.faults()
        await rejected.aclose()
        assert str(caught.value) == "The stand-in exchange rejected the request (HTTP 400): unknown symbol 某币"
        with pytest.raises(ValueError, match="^Side must be LONG or SHORT: 'UP'$"):
            D.manual_order_body("open", "X", "UP", "1")
        with pytest.raises(ValueError, match="^Action must be open, add or reduce: 'bogus'$"):
            D.manual_order_body("bogus", "X", "LONG", "1")
        labels = [tr(v) for table in (D.ORDER_ACTIONS, D.ALGO_KINDS, D.DIRECTIONS, D.FAULT_LABELS) for v in table.values()]
    assert_no_cjk(labels)
    assert D.ORDER_ACTIONS["open"] == "开仓"  # 常量仍是源文（开发页在使用处 tr，归 W2）


# ------------------------------------------------------------------ grids


ALL_GRIDS = (lambda: G.position_grid_options("strategy", []), lambda: G.position_grid_options("pending", []),
             lambda: G.position_grid_options("external", []), lambda: G.oplog_grid_options([]), lambda: G.alert_grid_options([]),
             lambda: G.watchlist_grid_options([]), lambda: G.rejected_grid_options([]), lambda: G.trade_grid_options([]),
             lambda: G.stats_group_grid_options("模型", []))
# v3（W2-G3，登记于 evidence/V3/W2-G3/test-changes.md）：英文界面下放宽的列（与 ALL_GRIDS 一一对应；空 = 不放宽）
EN_WIDENED = (G.EN_WIDTHS_REGISTERED, G.EN_WIDTHS_PENDING, G.EN_WIDTHS_PENDING, {}, G.EN_WIDTHS_ALERTS, {}, {}, {}, {})


def test_grid_headers_and_ag_grid_texts_follow_the_locale():
    for build, widened in zip(ALL_GRIDS, EN_WIDENED, strict=True):
        english, chinese = en(build), build()
        headers = [c["headerName"] for c in english["columnDefs"]]
        assert headers and not any(CJK.search(h) for h in headers), headers
        assert english["localeText"] == {"noRowsToShow": "No rows to show", "loadingOoo": "Loading…",
                                         "ariaSortableColumn": "Press Enter to sort", "ariaLabelTooltip": "Tooltip"}
        fitted = build in ALL_GRIDS[-2:]  # v3 W2-G2：逐笔与统计分组表
        # 除列头与 localeText 外，两种语言的选项完全相同（字段、JS、窄屏隐藏）。宽度只有两类例外，其余列三个宽度键逐一相同：
        # - W2-G3：widened 列出的列在英文下取 max(英文宽度, 中文宽度)，并去掉窄屏收窄（:width）；minWidth 不变
        # - W2-G2：逐笔与统计分组表里英文表头比现宽长的列放宽到放得下（width 与 minWidth 一起）
        sizes = ("width", "minWidth", ":width")
        strip = lambda o: {**o, "columnDefs": [{k: v for k, v in c.items() if k != "headerName" and k not in sizes}
                                               for c in o["columnDefs"]], "localeText": None}
        assert strip(english) == strip(chinese)
        for en_col, zh_col in zip(english["columnDefs"], chinese["columnDefs"], strict=True):
            if en_col["field"] in widened:
                assert en_col["width"] == max(widened[en_col["field"]], zh_col["width"]) and ":width" not in en_col, en_col
                assert en_col.get("minWidth") == zh_col.get("minWidth"), en_col
                continue
            assert en_col.get(":width") == zh_col.get(":width"), en_col
            for size in ("width", "minWidth"):
                assert (size in en_col) == (size in zh_col), (en_col, size)
                if size in zh_col and en_col[size] != zh_col[size]:
                    need = G.HEADER_PAD_PX + max(G.text_px(w) for w in (en_col["headerName"].split() if en_col.get("wrapHeaderText")
                                                                       else [en_col["headerName"]]))
                    assert fitted and zh_col[size] < en_col[size] == math.ceil(need - G.HEADER_PAD_PX) + G.HEADER_PAD_PX, (en_col, zh_col)
        assert not widened or set(widened) & {c["field"] for c in english["columnDefs"]}  # 放宽表确实作用在这张表的列上
    assert [c["headerName"] for c in en(G.trade_grid_options, [])["columnDefs"]] == [
        "Open time", "Close time", "Symbol", "Side", "Ownership", "Mixed", "Model", "Qty", "Avg entry price", "Avg exit price", "Gross PnL",
        "Fees", "Funding", "Net PnL", "Return", "Holding time", "Entry reason", "Exit reason"]
    assert en(G.stats_group_grid_options, "模型", [])["columnDefs"][0]["headerName"] == "Model"  # 页面传进来的源文列头也翻译
    assert en(G.stats_group_grid_options, "By model", [])["columnDefs"][0]["headerName"] == "By model"  # 已翻译的原样
    assert [c["headerName"] for c in en(G.position_columns, "pending")][:4] == ["Symbol", "Side", "Status", "Qty"]
    # 模块常量保持源文，不被建选项改动
    assert [c["headerName"] for c in G.REGISTERED_COLUMNS][:3] == ["合约", "方向", "状态"]


def test_chinese_grids_get_chinese_ag_grid_texts_and_unchanged_headers():
    options = G.trade_grid_options([])
    assert options["localeText"] == {"noRowsToShow": "暂无数据", "loadingOoo": "加载中…", "ariaSortableColumn": "按回车键排序",
                                     "ariaLabelTooltip": "提示框"}
    assert [c["headerName"] for c in G.oplog_grid_options([])["columnDefs"]] == \
        ["编号", "时间", "操作人", "操作", "对象", "结果", "请求编号", "操作前", "操作后"]
    assert G.grid_locale_text() is not G.grid_locale_text()  # 每次新建，调用方改了也不影响别处
    assert set(G.GRID_LOCALE_TEXT) == {"noRowsToShow", "loadingOoo", "ariaSortableColumn", "ariaLabelTooltip"}


# ------------------------------------------------------------------ 中文逐字节不变（抽样）


def test_chinese_samples_are_byte_identical_to_v2():
    assert current_locale() == ZH_CN
    bar = S.build_status_bar(make_state(seat={"mine": True, "lease_until_ms": N + 45_000},
                                        model={"op_locks": [{"code": "switching", "owner": "admin", "expires_ms": N + 125_000}]},
                                        list={"known": True, "valid": True, "member_count": 7, "valid_until_ms": N + 7_265_000}),
                             LinkStatus(lost=True, reason="无法连接内核（ConnectError）", lost_since_ms=N - 75_000), now_ms=N,
                             fetched_ms=N - 3_000, tz=UTC7)
    assert bar.chip("gate").text == "已停止开仓 · 托管中 0 个" and bar.chip("gate").detail == "模型状态版本 12 · 接管中 0 · 平仓中 0"
    assert bar.chip("op_locks").detail == "切换中，持有者 admin，2 分 5 秒后到期"
    assert bar.chip("list").text == "有效（成员 7 个，剩余 2 小时 1 分）"
    assert bar.chip("reconcile").text == "持仓 4 秒前（一致）· 挂单 4 秒前（一致）"
    assert bar.chip("margin_symbols").text == "余 30 个（已占 0 + 预占 0 / 上限 30）"
    assert bar.chip("margin_daily_loss").text == "余 50.00 USDT（限额 50.00）" and bar.chip("margin_drawdown").text == "余 10.00%（上限 10.00%）"
    assert bar.chip("seat").text == "本会话持有（剩余 45 秒）" and bar.chip("account").detail == "钱包余额 1,000.00 USDT · 2 秒前"
    assert bar.banner("lost").detail == "无法连接内核（ConnectError）；已失联 1 分 15 秒"
    assert bar.updated_text == "失联前的数据（更新于 15:53:17）"
    assert O.error_text("seat_taken", "席位已被占用") == "席位已被占用（可用「强制接管」（需口令））"
    assert T.kline_summary(make_candles(6)) == "K 线 6 根 · 开仓标记 1 个 · 平仓标记 1 个 · 止损线 2 段"
    assert V.watchlist_summary(make_watchlist(), now_ms=N, tz=UTC7)["valid_until"] == "2025-10-09 16:53:20（1 小时）"
    assert O.intent_result_text("failed", {"state": "rejected", "reason": "名义金额过小"}) == "被拒绝或失败，意图状态 rejected，原因：名义金额过小"


# ------------------------------------------------------------------ 目录的组织


def _msgids(relative: str) -> set[str]:
    tree = ast.parse((WEBUI / "dmr_console" / f"{relative}.py").read_text(encoding="utf-8"))
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) in {"tr", "trn", "N_"} and node.args \
                and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
            found.add(node.args[0].value)
    return found


def test_each_fragment_covers_its_own_area_and_shared_entries_agree():
    core_ids = set().union(*(_msgids(m) for m in CORE_MODULES))
    grid_ids = set().union(*(_msgids(m) for m in GRID_MODULES))
    assert core_ids - set(core_catalog.MESSAGES) == set()
    assert grid_ids - set(grids_catalog.MESSAGES) == set()
    assert set(core_catalog.MESSAGES) - core_ids == set() and set(grids_catalog.MESSAGES) - grid_ids == set()
    shared = set(core_catalog.MESSAGES) & set(grids_catalog.MESSAGES)
    assert shared and all(core_catalog.MESSAGES[m] == grids_catalog.MESSAGES[m] for m in shared)


def test_the_catalog_fragments_are_plain_data():
    for name in ("core", "grids"):
        tree = ast.parse((WEBUI / "dmr_console" / "i18n" / "en_US" / f"{name}.py").read_text(encoding="utf-8"))
        imports = [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
        assert all(isinstance(n, ast.ImportFrom) and n.module == "__future__" for n in imports), name
        assert not any(isinstance(n, (ast.FunctionDef, ast.ClassDef, ast.Call)) for n in ast.walk(tree)), name
