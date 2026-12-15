"""第二阶段 S2-T-81（约定 K-10）：命令行 ``clear-open-hold`` 与 ``alerts``（WP-22 的看护脚本用）。

- ``clear-open-hold``：暂停表里有这一项 → 打印、确认后 POST；没有 → 失败码、不 POST；``engine.open_holds`` 是 null →
  打印「现在看不到暂停表…」、失败码、不 POST，加 ``--force`` 才 POST；不输入 yes 就取消；``--yes`` 不问。
- ``alerts``：``--after-id`` 过滤、按编号升序、``--json`` 每行一个 ``{"id","at_ms","level","kind","message"}``（不含 delivered）；
  （K 层修复第 1 轮 K-S-3）满页而最早编号 > N+1 时标准错误一行「可能漏读」，标准输出不变。
传输一律是假的，不开套接字；本机令牌，不占席位。
"""
from __future__ import annotations

import json
import re

import pytest

from cli_kit import UNREACHABLE, error_response, json_response, transport
from ops_kit import run_ops

HOLD = {"symbol": "EULUSDT", "reason": "qty_mismatch", "reasons": ["qty_mismatch", "foreign_order"],
        "since_ms": 1_796_241_600_000, "detail": "side=long", "cid": None}


def state(open_holds) -> dict:
    return {"env": "engine", "engine": {"link": "ok", "open_holds": open_holds}}


CLEARED = {"op_id": "x", "symbol": "EULUSDT", "status": "ok", "reason": None,
           "cleared": {"reasons": ["qty_mismatch", "foreign_order"]}}


def test_clear_with_a_listed_hold_asks_then_posts(rig):
    fake = transport(json_response(200, state([HOLD])), json_response(200, CLEARED))
    result, asked, _ = run_ops(rig, ["clear-open-hold", "--symbol", "eulusdt"], fake, answers=["yes"])
    assert result.code == 0, result.text
    get, post = fake.sent
    assert (get.method, get.path) == ("GET", "/api/v1/state")
    assert (post.method, post.path) == ("POST", "/api/v1/engine/open_holds/clear")
    body = post.json()
    assert body["symbol"] == "EULUSDT" and re.fullmatch(r"cli-clear-EULUSDT-\d{13}", body["op_id"])
    assert len(asked) == 1 and "EULUSDT" in asked[0] and "yes" in asked[0]
    assert "暂停表里的 EULUSDT：原因 qty_mismatch,foreign_order" in result.out
    assert "状态 ok" in result.out and "qty_mismatch,foreign_order" in result.out
    assert rig.token not in result.text


def test_clear_with_yes_does_not_ask_and_a_refusal_is_a_failure(rig):
    refused = {**CLEARED, "status": "refused", "reason": "no_open_hold", "cleared": None}
    fake = transport(json_response(200, state([HOLD])), json_response(200, refused))
    result, asked, _ = run_ops(rig, ["clear-open-hold", "--symbol", "EULUSDT", "--yes"], fake)
    assert result.code == 1 and asked == [] and "状态 refused，原因 no_open_hold" in result.err


def test_clear_without_the_hold_fails_without_posting(rig):
    fake = transport(json_response(200, state([HOLD])))
    result, asked, _ = run_ops(rig, ["clear-open-hold", "--symbol", "ZKUSDT"], fake, answers=["yes"])
    assert result.code == 1 and "暂停表里没有 ZKUSDT" in result.err
    assert len(fake.sent) == 1 and asked == []


def test_clear_when_the_hold_list_cannot_be_seen_needs_force(rig):
    fake = transport(json_response(200, state(None)))
    result, _, _ = run_ops(rig, ["clear-open-hold", "--symbol", "EULUSDT"], fake, answers=["yes"])
    assert result.code == 1 and len(fake.sent) == 1
    assert "现在看不到暂停表（引擎版本不支持、刚重启还没写、或账本读不到），没有发指令" in result.err
    assert "暂停表里没有" not in result.text
    fake = transport(json_response(200, {"env": "engine"}), json_response(200, CLEARED))   # 没有 engine 组也算看不到
    result, _, _ = run_ops(rig, ["clear-open-hold", "--symbol", "EULUSDT", "--force", "--yes"], fake)
    assert result.code == 0 and [s.path for s in fake.sent] == ["/api/v1/state", "/api/v1/engine/open_holds/clear"]


def test_force_also_sends_when_the_symbol_is_not_listed(rig):
    fake = transport(json_response(200, state([])), json_response(200, {**CLEARED, "status": "refused",
                                                                        "reason": "no_open_hold", "cleared": None}))
    result, _, _ = run_ops(rig, ["clear-open-hold", "--symbol", "ZKUSDT", "--force", "--yes"], fake)
    assert result.code == 1 and len(fake.sent) == 2 and "no_open_hold" in result.err


@pytest.mark.parametrize("answer", ["", "y", "no", "YES please"])
def test_anything_but_yes_cancels(rig, answer):
    fake = transport(json_response(200, state([HOLD])))
    result, _, _ = run_ops(rig, ["clear-open-hold", "--symbol", "EULUSDT"], fake, answers=[answer])
    assert result.code == 1 and len(fake.sent) == 1 and "已取消" in result.out


def test_clear_reports_kernel_errors_and_unreachable(rig):
    fake = transport(json_response(200, state([HOLD])), error_response(403, "forbidden", "只有项目总开发师能解除暂停"))
    result, _, _ = run_ops(rig, ["clear-open-hold", "--symbol", "EULUSDT", "--yes"], fake)
    assert result.code == 1 and "只有项目总开发师能解除暂停" in result.err
    result, _, _ = run_ops(rig, ["clear-open-hold", "--symbol", "EULUSDT"], transport(UNREACHABLE("connect")))
    assert result.code == 3


def test_a_chinese_symbol_gets_an_ascii_op_id(rig):
    fake = transport(json_response(200, state([{**HOLD, "symbol": "币安人生USDT"}])), json_response(200, CLEARED))
    result, _, _ = run_ops(rig, ["clear-open-hold", "--symbol", "币安人生USDT", "--yes"], fake)
    body = fake.sent[1].json()
    assert result.code == 0 and body["symbol"] == "币安人生USDT"
    assert re.fullmatch(r"cli-clear-x[0-9a-f]{12}-\d{13}", body["op_id"]) and len(body["op_id"]) <= 64


ALERTS = {"items": [
    {"id": 12, "at_ms": 1_796_241_660_000, "level": "critical", "kind": "engine_stop_missing", "message": "EULUSDT 止损",
     "delivered": True},
    {"id": 10, "at_ms": 1_796_241_600_000, "level": "warning", "kind": "engine_data_stale", "message": "ZKUSDT K 线",
     "delivered": False},
    {"id": 11, "at_ms": 1_796_241_630_000, "level": "info", "kind": "engine_open_hold_cleared", "message": "解除",
     "delivered": True},
]}


def test_alerts_json_filters_and_sorts(rig):
    fake = transport(json_response(200, ALERTS))
    result, _, _ = run_ops(rig, ["alerts", "--after-id", "10", "--json"], fake)
    assert result.code == 0 and fake.sent[0].path == "/api/v1/alerts?limit=200"
    lines = [json.loads(line) for line in result.out.splitlines()]
    assert [line["id"] for line in lines] == [11, 12]
    assert list(lines[0]) == ["id", "at_ms", "level", "kind", "message"]
    assert lines[1] == {"id": 12, "at_ms": 1_796_241_660_000, "level": "critical", "kind": "engine_stop_missing",
                        "message": "EULUSDT 止损"}


def test_alerts_text_lines_and_limit(rig):
    fake = transport(json_response(200, ALERTS))
    result, _, _ = run_ops(rig, ["alerts", "--limit", "5"], fake)
    assert result.code == 0 and fake.sent[0].path == "/api/v1/alerts?limit=5"
    lines = result.out.splitlines()
    assert [line.split()[0] for line in lines] == ["#10", "#11", "#12"]
    assert "[严重] engine_stop_missing：EULUSDT 止损" in lines[2] and "2026-12-02 20:01:00 UTC" in lines[2]


def _page(first: int, count: int) -> dict:
    return {"items": [{"id": number, "at_ms": 1_796_241_600_000 + number, "level": "warning", "kind": "engine_data_stale",
                       "message": f"#{number}", "delivered": True} for number in range(first + count - 1, first - 1, -1)]}


def test_alerts_warns_on_stderr_when_a_full_page_may_have_skipped_older_alerts(rig):
    """K 层修复第 1 轮 K-S-3：/alerts 给的是最新的 limit 条；满页而最早编号 > N+1 → 标准错误一行「可能漏读」，
    标准输出格式不变、退出码仍是 0。"""
    fake = transport(json_response(200, _page(20, 5)))                 # 最新 5 条：20..24；N=10 → 11..19 不在这一页
    result, _, _ = run_ops(rig, ["alerts", "--after-id", "10", "--limit", "5", "--json"], fake)
    assert result.code == 0 and fake.sent[0].path == "/api/v1/alerts?limit=5"
    assert [json.loads(line)["id"] for line in result.out.splitlines()] == [20, 21, 22, 23, 24]
    warned = [line for line in result.err.splitlines() if line.strip()]
    assert len(warned) == 1 and warned[0].startswith("可能漏读：返回的最早编号是 20，--after-id 是 10，编号 11–19")
    assert "--limit" in warned[0]


@pytest.mark.parametrize("argv, page", [
    (["alerts", "--after-id", "19", "--limit", "5"], _page(20, 5)),     # 最早编号正好是 N+1：没有漏
    (["alerts", "--after-id", "10", "--limit", "5"], _page(20, 4)),     # 不满页：已经是全部
    (["alerts", "--limit", "5"], _page(20, 5)),                         # 没给 --after-id：不判
])
def test_alerts_does_not_warn_without_a_possible_gap(rig, argv, page):
    result, _, _ = run_ops(rig, argv, transport(json_response(200, page)))
    assert result.code == 0 and "可能漏读" not in result.err and result.out.strip()


@pytest.mark.parametrize("argv", [["alerts", "--limit", "0"], ["alerts", "--limit", "1001"],
                                  ["alerts", "--after-id", "-1"], ["clear-open-hold"]])
def test_usage_errors(rig, argv):
    result, _, _ = run_ops(rig, argv, transport())
    assert result.code == 2
