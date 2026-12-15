"""引擎模式的写接口（第 7 层 api；第二阶段约定 K-10）：``POST /engine/open_holds/clear``——暂停表的人工解除。

请求 ``{"op_id": str, "symbol": str}``（交易所原始代码，如 ``LTCUSDT``）；答复 ``{"op_id","symbol","status","reason","cleared"}``，
``status`` 是引擎回执的 ``ok`` / ``refused`` / ``failed``，没有回执是 ``no_ack``；``cleared`` 是 ``{"reasons": [...]}``（引擎
回执 ``per_position[0].reason`` 按逗号拆开）或 null。

顺序（被拒的不写指令、不写审计）：

1. 缺省模式（``app.state.engine`` 是 None）→ 404，文字同兜底路由。路由**不用** ``Depends(require_seat)`` 一类的依赖：
   依赖先于处理函数执行，缺省模式下没席位的会话会得到 409 而不是 404。下面各项都在函数体里、判完引擎之后依次做；
   请求体也在函数体里读（缺省模式下请求体写错同样答 404）。
2. 操作号不合格 → 422 ``invalid``。
3. 席位：会话必须持有席位（同 ``routes_config.require_seat``）；本机令牌免。
4. 角色：生效角色不是项目总开发师 → 403 ``forbidden``。
5. 口令：会话必须刚校验过口令（403 ``reauth_required``）；本机令牌免。
6. 合约代码换不成引擎写法 → 422 ``invalid``。
7. 暂停表里没有这个币也照样发指令，由引擎答 ``no_open_hold``。
8. 写指令 ``clear_open_hold``、等回执（最多 30 秒），写一条审计 ``engine.clear_open_hold``，答复。
   写指令出了 ``OSError``（K 层修复第 1 轮 K-S-8）：先查指令目录和回执（``ops/common.py`` 的 ``_command_already_written``）——
   确实没写出答 ``failed`` / ``command_write_failed``；已在目录里就照常等回执（等不到答 ``no_ack``，reason 写「可能已经写出」那句）；
   查的时候又出错答 ``no_ack``，reason 同那句。

同一个 ``op_id`` 重发时 ``CommandChannel.send`` 不重写指令，只再等一次回执。不新增 ``OperationType``（回退到旧内核时
读操作记录不会因不认识的枚举出错）。
"""
from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, Request

from dmr_kernel.api import errors
from dmr_kernel.api.common import Principal
from dmr_kernel.api.deps import ctx_of, ok, require_principal, services_of
from dmr_kernel.core import configdefs
from dmr_kernel.ledger import repo_audit
from dmr_kernel.ops.common import _command_already_written, role_text
from dmr_kernel.ops.operations import check_op_id

__all__ = ["CLEAR_HOLD_ACK_WAIT_S", "CLEAR_HOLD_WAIT_S", "COMMAND_MAYBE_WRITTEN", "authed"]

log = logging.getLogger(__name__)

authed = APIRouter(dependencies=[Depends(require_principal)])

ENGINE_NOT_HERE = "没有这个接口（或不支持这种请求方法）"   # 和兜底路由逐字相同（同 routes_read.ENGINE_NOT_HERE）
CLEAR_HOLD_WAIT_S = 30.0                                   # 写指令时给的等待上限（指令过期时间据此算）
CLEAR_HOLD_ACK_WAIT_S = 30.0                               # 等回执的上限
AUDIT_ACTION = "engine.clear_open_hold"
# 写指令出了 OSError 而指令可能已经写出（查到已在目录里却等不到回执，或查目录又出错）时答复的 reason（K-S-8）
COMMAND_MAYBE_WRITTEN = "写指令时出错，指令可能已经写出、引擎可能照常执行；请看暂停表再决定是否重发（同一操作号重发不会重写）"


async def _body(request: Request) -> dict[str, Any]:
    """请求体：必须是带字符串 ``op_id``、``symbol`` 的 JSON 对象，否则 422（不回显提交的内容）。"""
    try:
        data = json.loads(await request.body() or b"null")
    except (ValueError, UnicodeDecodeError):
        raise errors.invalid("请求体不是有效的 JSON") from None
    if not isinstance(data, dict):
        raise errors.invalid("请求体必须是 JSON 对象")
    for key in ("op_id", "symbol"):
        if not isinstance(data.get(key), str):
            raise errors.invalid(f"请求参数无效：{key}：必须是文本")
    return data


def _hold_of(snap: Any, code: str) -> dict | None:
    """当前快照的暂停表里这个币的那一项（``/state.engine.open_holds`` 的写法）；看不到、没有给 None。"""
    from dmr_kernel.bridge import views as engine_views

    try:
        holds = engine_views._ev_open_holds(snap) or []
    except Exception:
        log.exception("解除暂停：读当前暂停表出错（照样发指令）")
        return None
    for item in holds:
        if item.get("symbol") == code:
            return item
    return None


def _cleared(ack: dict | None) -> dict | None:
    if not isinstance(ack, dict) or ack.get("status") != "ok":
        return None
    rows = ack.get("per_position")
    first = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else None
    reason = first.get("reason") if first is not None else None
    if not isinstance(reason, str):
        return None
    return {"reasons": [part for part in reason.split(",") if part]}


@authed.post("/engine/open_holds/clear")
async def clear_open_hold(request: Request, principal: Principal = Depends(require_principal)):
    engine = getattr(request.app.state, "engine", None)
    if engine is None:
        raise errors.not_found(ENGINE_NOT_HERE)
    from dmr_kernel.bridge import to_engine_symbol

    body = await _body(request)
    try:
        op_id = check_op_id(body["op_id"])
    except ValueError as exc:
        raise errors.invalid(str(exc)) from None
    services = services_of(request)
    if principal.is_session and not (await services.seat.view(principal))["mine"]:
        raise errors.seat_required()
    role = configdefs.effective_role(principal.role)
    if role != configdefs.ROLE_DEVELOPER:
        log.warning("拒绝解除暂停：角色不够（操作人 %s，角色 %s）", principal.operator, role)
        raise errors.ApiError(403, "forbidden",
                              f"只有项目总开发师能解除暂停；{role_text(principal.operator, principal.role)}",
                              required_role=configdefs.ROLE_DEVELOPER, role=role)
    services.auth.require_recent_reauth(principal)      # 会话必须刚校验过口令；本机令牌免
    code = body["symbol"].strip().upper()
    if to_engine_symbol(code) is None:
        raise errors.invalid("symbol 必须是以 USDT 结尾的合约代码（例如 LTCUSDT）")

    hold = _hold_of(await engine.snapshot(), code)
    ack: dict | None = None
    status, reason = "no_ack", None
    try:
        sent = await engine.commands.send(op_id=op_id, kind="clear_open_hold", operator=principal.operator,
                                          wait_s=CLEAR_HOLD_WAIT_S, symbol=code)
        ack = await engine.commands.wait_ack(sent.command_op_id, wait_s=CLEAR_HOLD_ACK_WAIT_S)
    except OSError as exc:
        # K 层修复第 1 轮（K-S-8）：文件可能已经改名写好、之后才出错（例如关目录句柄时），引擎会照常执行。
        # 照操作那一侧的做法（ops/common.py 的 _command_already_written）先查一次指令目录和回执再定答复
        found, written = await _command_already_written(engine, op_id)
        if written is False:
            log.error("解除暂停：指令文件写不出来（%s），指令没有发出", type(exc).__name__)
            status, reason = "failed", "command_write_failed"
        elif written:
            log.error("解除暂停：写指令时出错（%s），但指令 %s 已经在目录里，照常等回执", type(exc).__name__, found)
            try:
                ack = await engine.commands.wait_ack(found, wait_s=CLEAR_HOLD_ACK_WAIT_S)
            except OSError as again:
                log.error("解除暂停：等回执时出错（%s）", type(again).__name__)
            if ack is None:
                reason = COMMAND_MAYBE_WRITTEN
        else:
            log.error("解除暂停：写指令时出错（%s），查指令目录又出错：指令可能已经写出", type(exc).__name__)
            reason = COMMAND_MAYBE_WRITTEN
    if ack is not None:
        status = ack.get("status") if isinstance(ack.get("status"), str) else "no_ack"
        reason = ack.get("reason")
    ctx = ctx_of(request)
    try:
        await ctx.ledger.write(repo_audit.append, at_ms=ctx.clock.now_ms(), operator=principal.operator,
                               action=AUDIT_ACTION, target=code, before={"hold": hold},
                               after={"status": status, "reason": reason, "op_id": op_id})
    except Exception:
        log.exception("解除暂停：审计没有写成（操作号 %s）", op_id)
    return ok({"op_id": op_id, "symbol": code, "status": status, "reason": reason, "cleared": _cleared(ack)})
