"""v3 W2-G1：``riskviews`` 末尾追加的整理函数（总览与风险中心页用）。只整理与格式化内核给的数，Decimal，不抛异常。

- 持仓计数与其语气（与状态条同一规则）、日亏损余量与限额；
- 持仓快照：按 |未实现盈亏| 取前 N 个（登记持仓与待确认、外部持仓，同一编号只计一次）；
- 风险相关告警（只留警告与严重）、敞口按合约的表格行；
- 「口径说明」条目：与模块说明一致，阈值取自常量，英文没有汉字。
"""
from __future__ import annotations

import re
from decimal import Decimal

from console_kit import make_alert, make_position, make_state
from dmr_console import riskviews as R
from dmr_console.fmt import DASH
from dmr_console.i18n import EN_US, locale_scope

CJK = re.compile(r"[　-〿㐀-䶿一-鿿＀-￯]")


# ------------------------------------------------------------------ 持仓计数与日亏损余量

def test_position_counts_take_integers_only_and_their_tone_follows_the_status_bar():
    state = make_state(counts={"managed": 3, "unprotected": 0, "taking_over": 1, "closing": 0, "pending": 2, "external": 1})
    counts = R.position_counts(state)
    assert counts == {"managed": 3, "unprotected": 0, "taking_over": 1, "closing": 0, "pending": 2, "external": 1}
    assert R.counts_tone(counts) == "warn"  # 有待确认：与状态条「外部 / 待确认」同为警示
    assert R.counts_tone({**counts, "unprotected": 2}) == "danger"  # 有无保护持仓：危险优先
    assert R.counts_tone({**counts, "pending": 0}) == "neutral"
    bad = R.position_counts({"counts": {"managed": True, "unprotected": "1", "pending": 2.0, "external": None}})
    assert bad == {"managed": None, "unprotected": None, "taking_over": None, "closing": None, "pending": None, "external": None}
    assert R.counts_tone(bad) == "unknown"
    assert R.position_counts(None)["managed"] is None and R.position_counts({"counts": "x"})["pending"] is None


def test_daily_loss_headroom_reads_the_kernel_numbers_as_decimals():
    state = make_state(risk={"daily_loss_remaining": "56.331806797", "daily_loss_limit": "50"})
    assert R.daily_loss_headroom(state) == (Decimal("56.331806797"), Decimal("50"))
    assert R.daily_loss_headroom(make_state(risk={"daily_loss_remaining": None, "daily_loss_limit": "x"})) == (None, None)
    assert R.daily_loss_headroom(None) == (None, None) and R.daily_loss_headroom({"risk": []}) == (None, None)


# ------------------------------------------------------------------ 持仓快照

def test_protection_tone_is_danger_only_for_registered_positions_without_protection():
    assert R.protection_tone(make_position(protection_state="system")) == "ok"
    assert R.protection_tone(make_position(protection_state="rebuilding")) == "warn"
    assert R.protection_tone(make_position(protection_state="external")) == "info"
    assert R.protection_tone(make_position(protection_state="none")) == "danger"  # 托管中却无保护
    assert R.protection_tone(make_position(protection_state="none", status="pending")) == "neutral"  # 待确认仓本来就不受保护
    assert R.protection_tone(make_position(protection_state="weird")) == "neutral"
    assert R.protection_tone(make_position(protection_state=None)) == "neutral"


def test_pnl_leaders_sort_by_absolute_unrealized_pnl_dedupe_and_cap():
    registered = [
        make_position(id=1, symbol="BTCUSDT", unrealized_pnl="15.2838"),
        make_position(id=2, symbol="BNBUSDT", side="SHORT", unrealized_pnl="-0.6795"),
        make_position(id=3, symbol="XRPUSDT", unrealized_pnl="2.25128"),
        make_position(id=4, symbol="ETHUSDT", unrealized_pnl="-40", protection_state="none"),
        make_position(id=5, symbol="SOLUSDT", unrealized_pnl="9", status="closed"),  # 已平不计
        make_position(id=6, symbol="ADAUSDT", unrealized_pnl=None),  # 没有盈亏的排最后
        "junk",
    ]
    external = [make_position(id=22, symbol="1000PEPEUSDT", side="SHORT", status="pending", ownership="none",
                              protection_state="none", unrealized_pnl="-0.3300224"),
                make_position(id=1, symbol="BTCUSDT", unrealized_pnl="999")]  # 重复编号只计一次（取第一次出现的）
    rows, total = R.pnl_leaders(registered, external, None, limit=5)
    assert total == 6
    assert [r["symbol"] for r in rows] == ["ETHUSDT", "BTCUSDT", "XRPUSDT", "BNBUSDT", "1000PEPEUSDT"]
    eth, btc, _, bnb, pepe = rows
    assert (eth["pnl"], eth["pnl_sign"], eth["protection"], eth["protection_tone"]) == ("-40.00", -1, "无保护", "danger")
    assert (btc["pnl"], btc["pnl_sign"], btc["side"], btc["side_code"]) == ("+15.28", 1, "多 LONG", "LONG")
    assert (btc["status"], btc["status_code"], btc["protection"], btc["protection_tone"]) == ("托管中", "managed", "系统保护", "ok")
    assert (bnb["side"], bnb["side_code"], bnb["pnl"]) == ("空 SHORT", "SHORT", "-0.68")
    assert (pepe["status"], pepe["protection_tone"]) == ("待确认", "neutral")
    all_rows, _ = R.pnl_leaders(registered, external, limit=10)
    assert all_rows[-1]["symbol"] == "ADAUSDT" and all_rows[-1]["pnl"] == DASH and all_rows[-1]["pnl_sign"] == 0
    assert R.pnl_leaders([], None) == ([], 0) and R.pnl_leaders("bad", limit=3) == ([], 0)


def test_pnl_leaders_ties_keep_a_stable_order_by_symbol():
    rows, _ = R.pnl_leaders([make_position(id=2, symbol="B", unrealized_pnl="-5"), make_position(id=1, symbol="A", unrealized_pnl="5")])
    assert [r["symbol"] for r in rows] == ["A", "B"]


# ------------------------------------------------------------------ 风险相关告警与敞口表

def test_risk_alerts_keep_only_warnings_and_critical_ones_in_kernel_order():
    alerts = [make_alert(id=4, level="info"), make_alert(id=3, level="critical"), make_alert(id=2, level="warning"),
              make_alert(id=1, level="debug"), "junk", {"id": 0}]
    assert [a["id"] for a in R.risk_alerts(alerts)] == [3, 2]
    assert R.risk_alerts(None) == [] and R.risk_alerts({"items": []}) == []


def test_exposure_rows_format_each_symbol_like_the_tables_do():
    exp = R.exposure([make_position(id=1, symbol="BTCUSDT", side="LONG", qty="0.014", mark_price="83903.4"),
                      make_position(id=2, symbol="BNBUSDT", side="SHORT", qty="0.15", mark_price="759.21"),
                      make_position(id=3, symbol="BNBUSDT", side="LONG", qty="0.05", mark_price="759.21")])
    rows = R.exposure_rows(exp)
    assert rows == [
        {"symbol": "BTCUSDT", "long": "1,174.65", "short": "0.00", "net": "+1,174.65", "net_sign": 1, "gross": "1,174.65"},
        {"symbol": "BNBUSDT", "long": "37.96", "short": "113.88", "net": "-75.92", "net_sign": -1, "gross": "151.84"},
    ]
    assert R.exposure_rows(R.exposure([])) == []


# ------------------------------------------------------------------ 口径说明

def test_method_notes_follow_the_module_docstring_and_the_distance_thresholds():
    notes = dict(R.method_notes())
    assert list(notes) == list(R.NOTE_KEYS)
    doc = R.__doc__ or ""
    assert "名义金额 = |数量| × 标记价；没有有效标记价时改用开仓均价。" in notes["notional"] and "名义金额 = |数量| × 标记价" in doc
    assert "已用保证金 = 权益 − 可用保证金；资金利用率 = 已用保证金 ÷ 权益。权益缺失或 ≤ 0 时不计算。" in notes["margin"]
    assert "已用保证金 = 权益 − 可用保证金；资金利用率 = 已用保证金 ÷ 权益。权益缺失或 ≤ 0 时不计算。" in doc
    assert "多头为 (标记价 − 强平价) ÷ 标记价，空头为 (强平价 − 标记价) ÷ 标记价" in notes["distance"]
    assert "仅提示" in notes["tone"] and "≤ 5% 为危险，≤ 15% 为警示" in notes["tone"] and "≤ 5% 为危险，≤ 15% 为警示" in doc
    assert "同名状态卡" in notes["headroom"] and "同名状态卡" in doc
    assert [k for k, _ in R.method_notes("margin", "leaders")] == ["margin", "leaders"]
    assert R.method_notes("nope") == []


def test_method_notes_and_leader_rows_are_english_without_chinese():
    with locale_scope(EN_US):
        notes = R.method_notes()
        rows, _ = R.pnl_leaders([make_position(protection_state="none", stop_note="")])
    for key, text in notes:
        assert text and not CJK.search(text), (key, text)
    assert "5%" in dict(notes)["tone"] and "15%" in dict(notes)["tone"]
    for key in ("side", "status", "protection", "pnl"):
        assert not CJK.search(rows[0][key]), (key, rows[0][key])
