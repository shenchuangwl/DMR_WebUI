"""引擎模式的两个命令（第 7 层 cli；第二阶段约定 K-10）：``clear-open-hold``、``alerts``。

只经控制接口，凭本机令牌（主体 ``cli``：不占席位、不需要口令，内核按项目总开发师判角色）；不打开数据库，不读别的文件。

- ``clear-open-hold --symbol <代码> [--yes] [--force]``：暂停表的人工解除。先 ``GET /state`` 打印 ``engine.open_holds`` 里这个币的
  那一项；没有这一项打印「暂停表里没有 {代码}」、以失败码退出、不发请求；``engine.open_holds`` 是 null（引擎版本不支持、刚重启
  还没写、或账本读不到）时打印「现在看不到暂停表……没有发指令」、以失败码退出。加 ``--force`` 时这两种情况都照样发指令，由
  引擎的回执说明有没有。不带 ``--yes`` 时要求输入 ``yes`` 确认。然后 ``POST /engine/open_holds/clear``（操作号
  ``cli-clear-<代码>-<毫秒>``），打印状态和原因；``ok`` 退出 0，其余退出失败码。
- ``alerts [--after-id N] [--limit 1–1000] [--json]``：只读。``GET /alerts?limit=…``，只取编号大于 N 的，按编号升序输出；
  ``--json`` 时每行一个 ``{"id","at_ms","level","kind","message"}``（不输出 ``delivered``），否则每行一条中文。
  给看护脚本转推内核告警用（WP-22）。``/alerts`` 给的是最新的 ``limit`` 条：给了 ``--after-id N`` 而这一页是满的、返回的最早
  编号又大于 N+1 时，标准输出照旧，只往标准错误打一行「可能漏读：……」（K 层修复第 1 轮 K-S-3；看护把它计入 ``watch_error``）。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from dmr_kernel.cli.client import KernelError, KernelUnreachable
from dmr_kernel.cli.commands import EXIT_FAILED, EXIT_OK, CommandContext, _say
from dmr_kernel.cli.ops_commands import _fail_lines

__all__ = ["ALERTS_LIMIT_DEFAULT", "ALERTS_LIMIT_RANGE", "clear_op_id", "run_alerts", "run_clear_open_hold"]

ALERTS_LIMIT_DEFAULT = 200
ALERTS_LIMIT_RANGE = (1, 1000)
LEVEL_LABEL = {"info": "提示", "warning": "警告", "critical": "严重"}
NO_HOLDS = "现在看不到暂停表（引擎版本不支持、刚重启还没写、或账本读不到），没有发指令"
GAP_WARNING = "可能漏读"              # alerts 满页且最早编号 > N+1 时标准错误那一行的开头（K-S-3）
_ASCII_CODE = re.compile(r"[A-Za-z0-9]{1,40}")


def _m(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def clear_op_id(code: str, now_ms: int) -> str:
    """``cli-clear-<代码>-<毫秒>``。代码不全是 ASCII 字母数字（中文合约名）时换成 ``x`` 加摘要前 12 位：
    操作号只许 ``[A-Za-z0-9._:-]``，最长 64。"""
    shown = code if _ASCII_CODE.fullmatch(code) else "x" + hashlib.sha256(code.encode("utf-8")).hexdigest()[:12]
    return f"cli-clear-{shown}-{int(now_ms)}"


def _hold_line(item: Mapping[str, Any]) -> str:
    reasons = item.get("reasons") if isinstance(item.get("reasons"), list) else [item.get("reason")]
    since = item.get("since_ms")
    since_text = _utc(since) if isinstance(since, int) and not isinstance(since, bool) else "时间未知"
    return (f"暂停表里的 {item.get('symbol')}：原因 {','.join(str(r) for r in reasons)}，自 {since_text}，"
            f"cid {item.get('cid') or '-'}，明细 {item.get('detail') or '-'}")


def _utc(ms: int) -> str:
    try:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (OverflowError, OSError, ValueError):
        return "时间未知"


def run_clear_open_hold(ctx: CommandContext, symbol: str, *, yes: bool, force: bool) -> int:
    code = symbol.strip().upper()
    try:
        state = ctx.client.get("/state")
    except (KernelUnreachable, KernelError) as exc:
        return _fail_lines(ctx, exc, sent=False)
    holds = _m(state.get("engine")).get("open_holds")
    if not isinstance(holds, list):
        if not force:
            _say(ctx.err, [NO_HOLDS + "。确认要发可以加 --force，由引擎的回执说明有没有。"])
            return EXIT_FAILED
        print("现在看不到暂停表；按 --force 照样发指令。", file=ctx.out)
    else:
        found = next((item for item in holds if isinstance(item, Mapping) and item.get("symbol") == code), None)
        if found is None:
            if not force:
                _say(ctx.err, [f"暂停表里没有 {code}"])
                return EXIT_FAILED
            print(f"暂停表里没有 {code}；按 --force 照样发指令。", file=ctx.out)
        else:
            print(_hold_line(found), file=ctx.out)
    if not yes:
        try:
            answer = ctx.ask(f"确认解除 {code} 的暂停新开？输入 yes 确认，其他任何输入取消：")
        except EOFError:
            answer = ""
        if answer.strip().lower() != "yes":
            print("已取消：没有向内核发出解除请求。", file=ctx.out)
            return EXIT_FAILED
    op_id = clear_op_id(code, int(time.time() * 1000))
    try:
        reply = _m(ctx.client.post("/engine/open_holds/clear", {"op_id": op_id, "symbol": code}))
    except (KernelUnreachable, KernelError) as exc:
        return _fail_lines(ctx, exc, sent=True)
    status, reason = reply.get("status"), reply.get("reason")
    cleared = _m(reply.get("cleared")).get("reasons")
    lines = [f"解除 {code} 的暂停：状态 {status}，原因 {reason if reason is not None else '-'}（操作号 {op_id}）。"]
    if isinstance(cleared, list) and cleared:
        lines.append(f"已解除的暂停原因：{','.join(str(item) for item in cleared)}")
    _say(ctx.out if status == "ok" else ctx.err, lines)
    return EXIT_OK if status == "ok" else EXIT_FAILED


def run_alerts(ctx: CommandContext, *, after_id: int | None, limit: int, as_json: bool) -> int:
    try:
        reply = ctx.client.get(f"/alerts?limit={int(limit)}")
    except (KernelUnreachable, KernelError) as exc:
        return _fail_lines(ctx, exc, sent=False)
    items = [item for item in (reply.get("items") or []) if isinstance(item, Mapping)]
    picked = []
    numbers = []
    for item in items:
        number = item.get("id")
        if isinstance(number, bool) or not isinstance(number, int):
            continue
        numbers.append(number)
        if after_id is not None and number <= after_id:
            continue
        picked.append(item)
    picked.sort(key=lambda item: item["id"])
    # K 层修复第 1 轮（K-S-3）：/alerts 给的是最新的 limit 条。满页、而返回的最早编号比 N+1 还大，说明 N 之后还有更早的告警
    # 不在这一页里：标准输出照旧（格式不变），只往标准错误打一行提示（看护脚本把它计入 watch_error）
    if after_id is not None and numbers and len(items) >= int(limit) and min(numbers) > after_id + 1:
        earliest = min(numbers)
        print(f"{GAP_WARNING}：返回的最早编号是 {earliest}，--after-id 是 {after_id}，编号 {after_id + 1}–{earliest - 1} 的告警"
              f"不在这 {int(limit)} 条里；请调大 --limit（最大 {ALERTS_LIMIT_RANGE[1]}）", file=ctx.err)
    for item in picked:
        if as_json:
            print(json.dumps({key: item.get(key) for key in ("id", "at_ms", "level", "kind", "message")},
                             ensure_ascii=False), file=ctx.out)
        else:
            at = item.get("at_ms")
            when = _utc(at) if isinstance(at, int) and not isinstance(at, bool) else "时间未知"
            level = LEVEL_LABEL.get(str(item.get("level")), str(item.get("level")))
            print(f"#{item['id']} {when} [{level}] {item.get('kind')}：{item.get('message')}", file=ctx.out)
    return EXIT_OK
