"""配置修改路由（设计约定第 10 节）：``PUT /config/{key} {op_id, value}``。

- 鉴权：会话令牌或本机令牌。会话必须持有未到期的操作席位（否则 409 ``seat_required``）；本机令牌（主体 ``cli``）不占席位。
  席位检查是依赖，所以排在请求体校验之前（没席位的人不用知道请求体哪里写错了）。
- 成功：200 ``{key, old, new, applies, affects_existing}``；``applies`` 是何时生效的中文说明；金额是字符串。
- 校验失败：422 ``invalid``，``message`` 是 ``ConfigError`` 的原文（含「部署级开关没开不能改模型 3 档位」「A、B 取值冲突」）。
- 同一个 ``op_id`` 只执行一次，重复提交返回第一次的结果（含第一次的拒绝）；``op_id`` 是 1 到 64 位的字母、数字或 ``. _ : -``。
- 实现在 ``ops.config_ops``；这里只做鉴权、席位与报文。
- 缺省模式下引擎模式专有的键（``engine_only``）按未知键答 422，文字和未知键逐字相同，不登记操作。
- 引擎模式（``app.state.engine`` 不是 None）在登记操作之前多判几步，被拒的都不登记操作、不占操作号、不留审计：
  引擎模式下不使用的键 409 ``not_allowed``；生效角色不在这一项的 ``editable_by`` 里 403 ``forbidden``
  （附 ``required_role``、``role``、``key``）；``engine_live_confirm`` 改成「是」只能是登录会话并且口令刚校验过
  （本机令牌 403 ``forbidden``，会话没有刚校验过 403 ``reauth_required``），改成「否」不设门槛。
  「改成是」按 ``configdefs.validate_value`` 的换算结果判（``"true"``、``1``、``"yes"``、``"on"`` 都算），不看请求里的写法。
- 引擎模式下改的是写给引擎的键（``bridge.writer.CONFIG_KEYS``）：改成之后、答复之前先把 ``settings.json`` 重写一遍，
  所以答复回来时引擎能读到的已经是新值（真实模式确认改成「否」尤其要这样）。没写成不算失败（账本已经改了），
  答复里多一项 ``"warnings": ["设置已保存，但写给引擎的文件没有更新成功"]``；写成了答复和以前一样，没有这一项。
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from dmr_kernel.api import errors
from dmr_kernel.api.common import Principal
from dmr_kernel.api.deps import ctx_of, ok, require_principal, services_of
from dmr_kernel.core import configdefs
from dmr_kernel.core.configdefs import ConfigError
from dmr_kernel.ops.common import role_text
from dmr_kernel.ops.config_ops import ConfigOps
from dmr_kernel.ops.operations import Operations, check_op_id

__all__ = ["config_ops_of", "require_seat", "router"]

log = logging.getLogger(__name__)

router = APIRouter()

LIVE_CONFIRM_KEY = "engine_live_confirm"
SETTINGS_NOT_WRITTEN = "设置已保存，但写给引擎的文件没有更新成功"
MAX_KEY_SHOWN = 64  # 和 ops.config_ops 回显未知键时的长度一致


class ConfigBody(BaseModel):
    op_id: str
    value: Any


async def require_seat(request: Request, principal: Principal = Depends(require_principal)) -> Principal:
    """改变状态的接口用的席位检查：本机令牌不占席位，直接放行；会话必须持有未到期的操作席位，否则 409 ``seat_required``。
    只在受理请求时校验，已受理的操作不因席位之后的变化而中断。"""
    if principal.is_session and not (await services_of(request).seat.view(principal))["mine"]:
        raise errors.seat_required()
    return principal


def config_ops_of(request: Request) -> ConfigOps:
    """应用里唯一的 ``ConfigOps``（第一次用到时建；它那把串行锁只有在全应用共用一个时才起作用）。"""
    state = request.app.state
    config_ops = getattr(state, "config_ops", None)
    if config_ops is None:
        ctx = ctx_of(request)
        config_ops = state.config_ops = ConfigOps(Operations(ctx.ledger, ctx.clock, ctx.bus), ctx.config)
    return config_ops


@router.put("/config/{key}")
async def put_config(key: str, body: ConfigBody, request: Request, principal: Principal = Depends(require_seat)):
    try:
        op_id = check_op_id(body.op_id)
    except ValueError as exc:
        raise errors.invalid(str(exc)) from None
    defn = configdefs.DEFINITIONS.get(key)
    engine = getattr(request.app.state, "engine", None)
    if engine is None:
        if defn is not None and defn.engine_only:  # 缺省模式：引擎模式专有的键当作不存在（和未知键的答复逐字相同）
            raise errors.invalid(f"未知的配置项：{key[:MAX_KEY_SHOWN]!r}")
    elif defn is not None:  # 引擎模式；未知键不拦，交给后面照常答 422
        _engine_admission(request, principal, key, defn, body.value)
    try:
        result = await config_ops_of(request).set_config(op_id, key, body.value, operator=principal.operator,
                                                         session_id=principal.session_id)
    except ConfigError as exc:
        raise errors.invalid(str(exc)) from None
    if engine is not None and not await _engine_settings_written(engine, key):
        result = {**result, "warnings": [SETTINGS_NOT_WRITTEN]}
    return ok(result)


async def _engine_settings_written(engine: Any, key: str) -> bool:
    """引擎模式：改的是写给引擎的键时，答复之前把设置文件重写一遍；返回这一次有没有写成。
    不是写给引擎的键不写，返回 True。不抛异常：账本已经改了，写文件出什么错都只能是一条警告。"""
    from dmr_kernel.bridge.writer import CONFIG_KEYS  # 在函数体里导入：缺省模式不加载桥接模块

    if key not in CONFIG_KEYS:
        return True
    try:
        written = bool(await engine.writer.write_now())
    except Exception:
        log.exception("设置项 %s 已保存，但重写给引擎的设置文件时出错", key)
        return False
    if not written:
        log.warning("设置项 %s 已保存，但给引擎的设置文件没有写成（写入器已发告警，下一次写入照常重试）", key)
    return written


def _engine_admission(request: Request, principal: Principal, key: str, defn: Any, value: Any) -> None:
    """引擎模式下改设置的准入（席位已经由依赖查过）。不通过就抛错；通过什么也不做。先后不能换：

    1. 这一项在引擎模式下不使用 → 409 ``not_allowed``（任何人都不能改，值保留不动）。
    2. 生效角色不在这一项的 ``editable_by`` 里 → 403 ``forbidden``。
    3. 真实模式确认改成「是」：本机令牌一律 403 ``forbidden``；会话必须刚校验过口令（403 ``reauth_required``）。
       不看引擎现在是演练还是真实。改成「否」、或者值本身不合格（后面照常答 422）不走这一步。"""
    if not defn.engine_used:
        log.warning("拒绝修改设置 %s：引擎模式下不使用（操作人 %s）", key, principal.operator)
        raise errors.not_allowed(f"{defn.label} 在引擎模式下不使用，不能修改")
    role = configdefs.effective_role(principal.role)
    if role not in defn.editable_by:
        log.warning("拒绝修改设置 %s：角色不够（操作人 %s，角色 %s，账号表里是 %r）", key, principal.operator, role,
                    principal.role)
        raise errors.ApiError(
            403, "forbidden",
            f"{defn.label} 只有{configdefs.ROLE_LABELS[configdefs.ROLE_DEVELOPER]}能改；"
            f"{role_text(principal.operator, principal.role)}",
            required_role=configdefs.ROLE_DEVELOPER, role=role, key=key)
    if key == LIVE_CONFIRM_KEY:
        try:
            turning_on = configdefs.validate_value(key, value) is True
        except ConfigError:
            return  # 值不合格：不走附加规则，后面的通路照常答 422（不会落成「是」）
        if not turning_on:
            return  # 改成「否」不设门槛
        if not principal.is_session:
            log.warning("拒绝把真实模式确认改成是：不是登录会话（操作人 %s）", principal.operator)
            raise errors.forbidden("真实模式确认只能由项目总开发师登录后在网页上操作")
        try:
            services_of(request).auth.require_recent_reauth(principal)
        except errors.ApiError:
            log.warning("拒绝把真实模式确认改成是：口令没有刚校验过（操作人 %s）", principal.operator)
            raise
