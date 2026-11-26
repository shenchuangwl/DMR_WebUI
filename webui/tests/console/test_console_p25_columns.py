"""P-25 表格列优先级（纯函数）：视口宽 <1280px 时隐藏低优先级列；风险相关列永不隐藏；≥1280px 时列集合与原来完全相同；不调列序。

隐藏只靠两处常量 JS：列定义里的 ``:hide``（建表时按视口宽求值）与表格级 ``:onGridSizeChanged``（视口宽跨过 1280 时切换）。
浏览器里的实际效果（1440/1400/1280 全部列可见，1024/768 只少低优先级列）由演练栈探针核对，见 evidence/S7/visual/P-25。
"""
from __future__ import annotations

import json
import re
from datetime import timedelta, timezone

import pytest

from console_kit import make_alert, make_oplog_item, make_position, make_trade, make_trades
from dmr_console.components import grids
from dmr_console.components.grids import (NEVER_HIDDEN_FIELDS, alert_grid_options, oplog_grid_options, position_columns,
                                          position_grid_options, rejected_grid_options, stats_group_grid_options,
                                          trade_grid_options, watchlist_grid_options)
from dmr_console.tradeviews import trade_rows
from dmr_console.views import POSITION_GROUP_KEYS, alert_rows, group_positions, oplog_rows

UTC7 = timezone(timedelta(hours=7))
HIDE_JS = "window.innerWidth < 1280"
TOGGLE = re.compile(r"^params => params\.api\.setColumnsVisible\((\[.*\]), !\(window\.innerWidth < 1280\)\)$")

# 实施前的列字段与先后（ui-v2 b6a3043），P-25 不改
REGISTERED_ORDER = ["symbol", "side", "status", "ownership", "qty", "avg_price", "mark_price", "pnl", "liquidation", "protection",
                    "stop", "exit", "consistent", "unconfirmed", "closing", "opened", "leverage"]
PENDING_ORDER = ["symbol", "side", "status", "qty", "avg_price", "mark_price", "pnl", "liquidation", "pending_reason",
                 "exchange_stop", "note", "flags", "consistent", "unconfirmed", "opened", "leverage"]
EXTERNAL_ORDER = [f for f in PENDING_ORDER if f != "pending_reason"]
TRADE_ORDER = ["opened", "closed", "symbol", "side", "ownership", "mixed", "model", "qty", "open_avg", "close_avg", "gross", "fees",
               "funding", "net", "return_pct", "duration", "entry_reason", "exit_reason"]
TRADE_HEADERS = ["开仓时间", "平仓时间", "合约", "方向", "归属", "混合仓", "模型", "数量", "开仓均价", "平仓均价", "毛盈亏", "手续费",
                 "资金费", "净盈亏", "收益率", "持仓时长", "入场原因", "出场原因"]
LOW = {
    "strategy": ["exit", "opened", "leverage"],
    "pending": ["note", "opened", "leverage"],
    "external": ["note", "opened", "leverage"],
    "trades": ["opened", "mixed", "model", "open_avg", "close_avg", "duration"],
}
# 任务与 REQ-DENS-09、K-47、K-36 点名的风险与必看列
RISK_REGISTERED = {"symbol", "side", "qty", "pnl", "protection", "stop", "consistent", "unconfirmed", "closing", "liquidation"}
RISK_TRADES = {"symbol", "side", "qty", "net", "entry_reason", "exit_reason", "gross", "fees", "funding"}


def _registered_rows():
    return list(group_positions([make_position(id=1)], [], tz=UTC7)[0].rows)


def _trade_rows():
    return trade_rows(make_trades(make_trade(), make_trade(id=2, symbol="ETHUSDT", side="SHORT")), tz=UTC7)


def _table(name: str) -> dict:
    if name == "trades":
        return trade_grid_options(_trade_rows())
    return position_grid_options(name, _registered_rows())


def _toggle_fields(options: dict) -> list[str]:
    match = TOGGLE.match(options[":onGridSizeChanged"])
    assert match, options[":onGridSizeChanged"]
    return json.loads(match.group(1))


@pytest.mark.parametrize("group,order", [("strategy", REGISTERED_ORDER), ("pending", PENDING_ORDER), ("external", EXTERNAL_ORDER),
                                         ("whatever", REGISTERED_ORDER)])
def test_position_columns_keep_their_set_and_order(group, order):
    assert [c["field"] for c in position_columns(group)] == order


def test_trade_columns_keep_their_set_order_and_headers():
    columns = _table("trades")["columnDefs"]
    assert [c["field"] for c in columns] == TRADE_ORDER
    assert [c["headerName"] for c in columns] == TRADE_HEADERS


@pytest.mark.parametrize("name", ["strategy", "pending", "external", "trades"])
def test_only_the_low_priority_columns_hide_and_only_below_1280(name):
    columns = _table(name)["columnDefs"]
    hidden = [c["field"] for c in columns if ":hide" in c]
    assert hidden == LOW[name]
    for column in columns:
        assert "hide" not in column  # 没有静态隐藏：≥1280 时全部列显示，列集合与原来相同
        if ":hide" in column:
            assert column[":hide"] == HIDE_JS


@pytest.mark.parametrize("name", ["strategy", "pending", "external", "trades"])
def test_risk_columns_are_never_hidden(name):
    columns = _table(name)["columnDefs"]
    hidden = {c["field"] for c in columns if ":hide" in c}
    assert not hidden & NEVER_HIDDEN_FIELDS
    assert not set(_toggle_fields(_table(name))) & NEVER_HIDDEN_FIELDS
    present = {c["field"] for c in columns}
    risk = RISK_TRADES if name == "trades" else RISK_REGISTERED & present | ({"exchange_stop", "flags"} & present)
    assert risk <= present - hidden
    assert risk <= NEVER_HIDDEN_FIELDS


def test_registered_risk_columns_named_by_req_dens_09_are_all_present_and_kept():
    fields = {c["field"] for c in position_columns("strategy") if ":hide" not in c}
    assert RISK_REGISTERED <= fields
    for group in ("pending", "external"):
        kept = {c["field"] for c in position_columns(group) if ":hide" not in c}
        assert {"exchange_stop", "flags", "consistent", "unconfirmed", "pnl", "liquidation"} <= kept
    assert "pending_reason" in {c["field"] for c in position_columns("pending") if ":hide" not in c}


@pytest.mark.parametrize("name", ["strategy", "pending", "external", "trades"])
def test_the_resize_toggle_lists_exactly_the_hidden_columns(name):
    options = _table(name)
    assert _toggle_fields(options) == LOW[name]


def test_tables_without_low_priority_columns_are_unchanged():
    others = [
        oplog_grid_options(oplog_rows([make_oplog_item()], tz=UTC7)),
        alert_grid_options(alert_rows([make_alert()], tz=UTC7)),
        watchlist_grid_options([]),
        rejected_grid_options([]),
        stats_group_grid_options("模型", []),
    ]
    for options in others:
        assert ":onGridSizeChanged" not in options
        assert all(":hide" not in c and "hide" not in c for c in options["columnDefs"])


def test_the_column_toggle_never_carries_kernel_data():
    evil = "'; alert(1); //</script>"
    hostile_trades = trade_rows(make_trades(make_trade(symbol=evil, entry_reason=evil, exit_reason=evil, model=evil)), tz=UTC7)
    benign, hostile = trade_grid_options(_trade_rows()), trade_grid_options(hostile_trades)
    assert benign[":onGridSizeChanged"] == hostile[":onGridSizeChanged"]
    assert [c.get(":hide") for c in benign["columnDefs"]] == [c.get(":hide") for c in hostile["columnDefs"]]
    assert evil not in hostile[":onGridSizeChanged"]
    evil_positions = list(group_positions([make_position(symbol=evil, origin_note=evil)], [], tz=UTC7)[0].rows)
    for group in POSITION_GROUP_KEYS:
        assert position_grid_options(group, evil_positions)[":onGridSizeChanged"] == \
            position_grid_options(group, _registered_rows())[":onGridSizeChanged"]


def test_module_constants_are_not_mutated_by_building_options():
    before = [dict(c) for c in grids.REGISTERED_COLUMNS]
    options = position_grid_options("strategy", _registered_rows())
    options["columnDefs"][0]["width"] = 1
    assert [dict(c) for c in grids.REGISTERED_COLUMNS] == before
