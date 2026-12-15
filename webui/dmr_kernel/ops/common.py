"""操作入口的统一步骤（第 6 层 ops）：启动、停止、部分平仓、平掉此仓、测试造仓（M2A）与一键全平、切换（M2B）共用。

每个改变状态的入口按计划第 1 节的顺序做（``admit`` 一次做完；顺序不能换）：

0. **操作号去重**：该操作号已登记过，直接返回第一次的记录（先于一切校验：重复提交不会因为状态已变而被拒绝）；
   操作号被另一种操作用过 → 422 ``invalid``；操作号格式不对 → 422 ``invalid``。
1. **允许表**：``core.modelstate.allowed_operations(状态)[key]`` 不允许 → 409 ``not_allowed``，``message`` 是表里的原因原文。
2. **席位**：会话主体必须持有席位（409 ``seat_required``）；本机令牌（cli）不占席位。
3. **重新输入口令**（``reauth=True`` 的操作）：会话最近 ``reauth_window_s`` 秒内校验过，或请求带了 ``password`` 当场校验
   （403 ``reauth_required`` / 401 ``bad_credentials``，后者由调用方给的 ``verify`` 抛出）；本机令牌免。
4. **状态版本**：模型级操作校验 ``model_version``，持仓级操作校验该持仓的 ``version``（409 ``stale_version``）。
5. **预检**（可选 ``precheck(state, position)``）：各操作自己的复核（例如部分平仓的 F4 第 3 步），不过就抛 ``OpRejected``。
6. **登记**：``Operations.begin``（并发的同一操作号只有一个是新建，其余拿到第一次的记录）。
被 1–5 步拒绝的请求不占用操作号、不进操作记录（客户端刷新后可以用同一个操作号重试）。

公共函数签名（M2B 复用）::

    class OpRejected(Exception): status, code, message, extra; body() -> {"code","message",**extra}
    not_allowed / stale_version / seat_required / reauth_required / invalid / not_found / unavailable / not_implemented (message, **extra)
    @dataclass(frozen=True) Caller(operator, session_id=None, is_session=False, holds_seat=False, reauth_ms=None); Caller.cli()
    @dataclass OpsDeps(clock, modelstate, registry, operations, config_get, models, coordinator, adapter, rules, orders,
                       is_live=False, list_valid=None, legacy_check=None, close_all_loader=None, wait_s=None)
    @dataclass OpsWiring(coordinator, adapter, rules, orders, list_valid=None, legacy_check=None); OpsWiring.from_kernel(kernel)
    require_allowed(state, key) -> Permission        require_seat(caller)
    await require_reauth(caller, *, now_ms, window_s, password, verify)
    require_model_version(state, version)            require_position_version(position, version)
    await admit(deps, caller, *, op_id, op_type, allowed_key=None, model_version=None, position_id=None,
                position_version=None, reauth=False, password=None, verify=None, scope=None, params=None,
                precheck=None) -> Admission(record, is_new, state, position)
    response_of(record) -> {"op_id","status","result"}      jsonable_result(value)      await finish_op(deps, op_id, status, result, per_position=None)
    close_outcome(intent_state, filled_qty) -> (outcome, OperationStatus)      await filled_close_qty(deps, intent_id)
    intent_wait_s(deps) -> 等意图终态的真实秒数      await run_protected(coro)  # 调用方被取消时操作照样做完
    await fail_op(deps, op_id, exc)  # 内部错误时尽力把进行中的操作记为失败（不盖掉原错误）
    await run_intent(deps, spec) -> IntentRecord  # 提交意图并等到终态（或 intent_wait_s 超时返回当前记录）
    intent_result(rec, filled_qty, outcome) -> 逐意图的结果字典 {"intent_id","state","filled_qty","outcome"[,"reason"]}
    load_close_all(deps) -> 模块或 None（M2B 的 ``dmr_kernel.ops.close_all``；``/ops/stop`` 带 close_all 时调
                                         ``start_close_all(deps, caller, *, op_id, model_version, scope, parent_op_id)``）

``verify`` 是 ``async def (password) -> None``，口令错误时抛错（api 层给的是 ``AuthService.reauth`` 的包装，错误原样向上传）。

引擎模式（``OpsDeps.engine`` 不是 None；缺省模式下面这些都用不到）：交易由 bit/ 多币种引擎做，操作改成「往桥接目录写一条指令、
等引擎的回执」。只有 ``_command_already_written`` 一处在用到时导入 ``bridge.command_op_id``（X1 §11 V14 (1)），
其余只经 ``deps.engine``（门面对象）和 ``deps.engine_tasks`` 调用::

    OpsDeps 末尾另有两个字段：engine=None（门面 bridge.EngineBridge）、engine_tasks=None（EngineTasks）
    ENGINE_SYNC_WAIT_S = 2.0  # HTTP 请求最多同步等这么久，没等到就先答「进行中」
    @dataclass(frozen=True) EngineOutcome(status, ack, command_op_id, result, per_position)
    await run_engine_command(deps, *, op_id, kind, operator, wait_s=60.0, symbol=None, side=None, fraction=None,
                             model=None, included=()) -> EngineOutcome  # 写指令、等回执、换算成操作状态；不抛异常
    EngineTasks(*, sync_wait_s=ENGINE_SYNC_WAIT_S)：spawn(op_id, coro, *, key=None) / holder(key) / guard(key) /
                             await settle(op_id) -> bool / await wait(op_id) / await stop()  # 在后台等回执的操作任务
    running_response(op_id) / engine_response(record) -> {"op_id","status","result"}  # 还没到终态时答「进行中」
    await engine_position(deps, position_id) -> PositionRecord | None  # 引擎账本读不到 503 ``unavailable``
    engine_close_result(outcome) -> 平掉此仓、部分平仓写进操作记录的结果（公共部分加 outcome 等七个键）

引擎模式下 ``admit`` 对「平掉此仓」「部分平仓」在预检之后、登记之前多查一项：同一持仓（币种 + 方向）在指令目录里还有一条
这两种指令没有回执、也没过期，就 409 ``not_allowed``（不占操作号、不写指令）；读指令目录出错时不挡。

角色（只在引擎模式判；缺省模式下没有任何地方读 ``Caller.role``）::

    Caller 末尾另有一个字段：role=None（账号表里的原值；api 层从登录主体带来，本机令牌是 "developer"）
    forbidden(message, **extra) -> 403 ``forbidden``
    role_text(operator, stored_role) -> 「当前账号 … 的角色是…（原值）」，旧账号另加一句重建提示（操作和设置两处拒绝共用）
    require_role(caller, role, *, what="") -> 生效角色不是所要求的就 403 ``forbidden``（附 required_role、role），并记一条警告日志
    admit(..., role_required=None)：给了并且是引擎模式，就在席位之后、口令之前多判一步角色（第 2b 步）。
    先后：操作号去重 → 允许表 → 席位 → 角色 → 口令 → 版本。因为角色被拒的请求不占操作号、不写审计。
停止、平仓、全平不传 ``role_required``：任何角色都能停、能平。

P4 另加（只在引擎模式用到）::

    ENGINE_LINK_NOTE_TIMEOUT_S = 1.0  # 写指令前「记一笔」链路、一键全平受理时读持仓，各最多等这么久；到时指令照发
    EngineOutcome 末尾另有 ack_wait="acked"（"acked" / "timeout" / "error" / "not_sent"；是属性，不进 result）
    ack_text(value)、ack_verdict(ack)  # 回执的换算，重启收尾也用（原来的 _ack_text、_ack_verdict）
    close_keys_from_ack(status, ack) -> 平仓结果的七个键（outcome、position_closed、intent_id、state、filled_qty、
                                        order_id、remaining_amount）；engine_close_result 和重启收尾共用
"""
from __future__ import annotations

import asyncio
import importlib
import logging
from collections.abc import Awaitable, Callable, Mapping
from collections.abc import Sequence  # 引擎模式的签名用；单列一行，上一行不动
from dataclasses import dataclass
from datetime import datetime, timezone  # 引擎模式的文字用；单列一行，上一行不动
from decimal import Decimal
from enum import Enum
from typing import Any

from dmr_kernel.core.clock import Clock
from dmr_kernel.core.configdefs import ROLE_LABELS, ROLES, effective_role  # 角色判定用（只在引擎模式）
from dmr_kernel.core.coordinator import Coordinator
from dmr_kernel.core.modelstate import ModelStateService, ModelStateSnapshot, Permission, allowed_operations
from dmr_kernel.core.orders import OrderService
from dmr_kernel.core.registry import Registry
from dmr_kernel.core.types import IntentState, Model, OperationStatus, OperationType, OrderPurpose, RunMode
from dmr_kernel.core.types import Gate  # X1 §3.6：应急平仓通道之前关闸用；单列一行，上一行不动
from dmr_kernel.exchange.adapter import ExchangeAdapter
from dmr_kernel.exchange.rules import InstrumentRules
from dmr_kernel.ledger.records import OperationRecord, PositionRecord
from dmr_kernel.models.base import TradingModel
from dmr_kernel.ops.operations import Operations, check_op_id

log = logging.getLogger(__name__)

__all__ = [
    "Admission", "Caller", "OpRejected", "OpsDeps", "OpsWiring", "Verifier", "admit", "close_outcome", "fail_op",
    "filled_close_qty", "finish_op", "intent_result", "run_intent", "intent_wait_s", "invalid", "jsonable_result", "load_close_all", "not_allowed", "not_found",
    "not_implemented", "reauth_required", "require_allowed", "require_model_version", "require_position_version",
    "require_reauth", "require_seat", "response_of", "run_protected", "seat_required", "stale_version", "unavailable",
    "ENGINE_SYNC_WAIT_S", "EngineOutcome", "EngineTasks", "engine_close_result", "engine_position", "engine_response",
    "run_engine_command", "running_response",
    "forbidden", "require_role", "role_text",
    "ENGINE_LINK_NOTE_TIMEOUT_S", "ack_text", "ack_verdict", "close_keys_from_ack",
]

CLOSE_ALL_MODULE = "dmr_kernel.ops.close_all"
Verifier = Callable[[str], Awaitable[Any]]


# ---------------------------------------------------------------- 错误


class OpRejected(Exception):
    """操作被拒绝：HTTP 状态、英文代码、中文原因，附加字段并入响应体顶层（控制接口把它转成 4xx/5xx JSON）。"""

    def __init__(self, status: int, code: str, message: str, **extra: Any) -> None:
        super().__init__(f"{code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra

    def body(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.extra}


def not_allowed(message: str, **extra: Any) -> OpRejected:
    return OpRejected(409, "not_allowed", message, **extra)


def stale_version(message: str = "状态版本已过期，请刷新后重试", **extra: Any) -> OpRejected:
    return OpRejected(409, "stale_version", message, **extra)


def seat_required(message: str = "需要持有操作席位：请先申请席位", **extra: Any) -> OpRejected:
    return OpRejected(409, "seat_required", message, **extra)


def reauth_required(message: str = "需要重新输入口令", **extra: Any) -> OpRejected:
    return OpRejected(403, "reauth_required", message, **extra)


def invalid(message: str, **extra: Any) -> OpRejected:
    return OpRejected(422, "invalid", message, **extra)


def not_found(message: str = "不存在", **extra: Any) -> OpRejected:
    return OpRejected(404, "not_found", message, **extra)


def unavailable(message: str, **extra: Any) -> OpRejected:
    return OpRejected(503, "unavailable", message, **extra)


def not_implemented(message: str = "尚未实现", **extra: Any) -> OpRejected:
    return OpRejected(501, "not_implemented", message, **extra)


def forbidden(message: str, **extra: Any) -> OpRejected:
    """身份没问题，但这件事不许这种身份做（引擎模式的角色判定用）。"""
    return OpRejected(403, "forbidden", message, **extra)


# ---------------------------------------------------------------- 调用方与依赖


@dataclass(frozen=True)
class Caller:
    """发起操作的主体（api 层从登录主体转来；ops 不依赖 api）。``holds_seat`` 由 api 层在受理时查好。"""

    operator: str
    session_id: int | None = None
    is_session: bool = False
    holds_seat: bool = False
    reauth_ms: int | None = None  # 会话上最近一次口令校验的时间
    role: str | None = None  # 账号表里的角色原值（本机令牌是 "developer"）；只在引擎模式判，缺省模式不读

    @classmethod
    def cli(cls) -> "Caller":
        return cls(operator="cli", role="developer")


@dataclass
class OpsWiring:
    """api 层自己拿不到、要装配层交进来的东西（``ApiContext.ops_wiring``）。``list_valid``：名单是否有效（M4 接入前没有）；
    ``legacy_check``：实盘时旧入口互斥的问题清单（空表示通过）。"""

    coordinator: Coordinator
    adapter: ExchangeAdapter
    rules: InstrumentRules
    orders: OrderService
    list_valid: Callable[[], bool | None] | None = None
    legacy_check: Callable[[], list[str]] | None = None
    recover: Callable[[], Awaitable[Any]] | None = None  # 重新跑一次重启恢复，返回 RecoveryResult（``POST /ops/recover``）
    last_recovery: Callable[[], Any] | None = None  # 上一次恢复的结果（RecoveryResult 或 None）

    @classmethod
    def from_kernel(cls, kernel: Any) -> "OpsWiring":
        return cls(coordinator=kernel.coordinator, adapter=kernel.adapter, rules=kernel.rules, orders=kernel.orders,
                   recover=getattr(kernel, "rerun_recovery", None),
                   last_recovery=(lambda: getattr(kernel, "recovery_result", None)))


@dataclass
class OpsDeps:
    """各操作入口共用的依赖。适配层只用读方法（写只经协调者）。``wait_s`` 覆盖等意图终态的真实秒数（测试用）；
    ``close_all_loader`` 覆盖 close_all 模块的加载（测试用）。"""

    clock: Clock
    modelstate: ModelStateService
    registry: Registry
    operations: Operations
    config_get: Callable[[str], Any]
    models: Mapping[Model, TradingModel]
    coordinator: Coordinator
    adapter: ExchangeAdapter
    rules: InstrumentRules
    orders: OrderService
    is_live: bool = False
    list_valid: Callable[[], bool | None] | None = None
    legacy_check: Callable[[], list[str]] | None = None
    close_all_loader: Callable[[], Any] | None = None
    wait_s: float | None = None
    recover: Callable[[], Awaitable[Any]] | None = None
    last_recovery: Callable[[], Any] | None = None
    engine: Any = None  # 引擎模式的门面对象（bridge.EngineBridge）；缺省模式是 None
    engine_tasks: Any = None  # 引擎模式下在后台等回执的操作任务（EngineTasks）；缺省模式是 None


# ---------------------------------------------------------------- 单项校验


def require_allowed(state: ModelStateSnapshot, key: str) -> Permission:
    """第 1 步：允许表不允许 → 409 ``not_allowed``（原因原文）。``key`` 不在表里是程序错误（KeyError）。"""
    permission = allowed_operations(state)[key]
    if not permission.allowed:
        raise not_allowed(permission.reason)
    return permission


def require_seat(caller: Caller) -> None:
    """第 2 步：会话必须持有席位；本机令牌不占席位。"""
    if caller.is_session and not caller.holds_seat:
        raise seat_required()


ROLE_SHOWN_MAX = 32  # 拒绝文字里回显账号表原值时最多显示这么多个字符（建号时的规则本来就不超过 32 位）
LEGACY_ROLE_HINT = "（这是旧账号，请用 create-operator --role 重建）"


def role_text(operator: str, stored_role: Any) -> str:
    """拒绝文字的后半句：「当前账号 alice 的角色是投资人（admin）」。账号表里的原值不是两种角色代码之一时，
    末尾加一句重建提示。操作（``require_role``）和设置（``api.routes_config``）两处拒绝共用，写法只有这一种。"""
    shown = "未设置" if stored_role is None else str(stored_role)[:ROLE_SHOWN_MAX]
    text = f"当前账号 {operator} 的角色是{ROLE_LABELS[effective_role(stored_role)]}（{shown}）"
    legacy = not (isinstance(stored_role, str) and stored_role in ROLES)
    return text + LEGACY_ROLE_HINT if legacy else text


def require_role(caller: Caller, role: str, *, what: str = "") -> None:
    """生效角色不是所要求的 → 403 forbidden。

    生效角色由 ``configdefs.effective_role`` 算：只有账号表里恰好是 ``developer`` 才是项目总开发师，其余（含 ``admin``、
    空、不认识的写法）一律按投资人。被拒绝的请求不占操作号、不进操作记录、不写审计，只记一条警告日志。
    ``what`` 是哪个操作（只用于日志）。调用方自己保证只在引擎模式调用。"""
    actual = effective_role(caller.role)
    if actual == role:
        return
    log.warning("角色不够，拒绝操作：操作人 %s，操作 %s，角色 %s（账号表里是 %r），需要 %s",
                caller.operator, what or "未注明", actual, caller.role, role)
    raise forbidden(f"这个操作需要{ROLE_LABELS.get(role, role)}账号；{role_text(caller.operator, caller.role)}",
                    required_role=role, role=actual)


async def require_reauth(caller: Caller, *, now_ms: int, window_s: int, password: str | None,
                         verify: Verifier | None) -> None:
    """第 3 步：窗口内校验过口令，或请求里带的口令当场校验通过。恰好到窗口边缘算过期。本机令牌免。"""
    if not caller.is_session:
        return
    if caller.reauth_ms is not None and now_ms < caller.reauth_ms + window_s * 1000:
        return
    if password:
        if verify is None:
            raise ValueError("带了口令却没有校验函数：调用方必须给 verify")
        await verify(password)
        return
    raise reauth_required()


def require_model_version(state: ModelStateSnapshot, version: int) -> None:
    if state.version != version:
        raise stale_version(f"模型状态版本已过期（请求基于 {version}，当前 {state.version}），请刷新后重试")


def require_position_version(position: PositionRecord, version: int) -> None:
    if position.version != version:
        raise stale_version(f"持仓状态版本已过期（请求基于 {version}，当前 {position.version}），请重新预览或刷新后重试")


# ---------------------------------------------------------------- 统一入口


@dataclass(frozen=True)
class Admission:
    record: OperationRecord
    is_new: bool  # False：同一操作号第一次的记录，不要再执行
    state: ModelStateSnapshot
    position: PositionRecord | None = None


PreCheck = Callable[[ModelStateSnapshot, PositionRecord | None], Awaitable[None]]


async def admit(deps: OpsDeps, caller: Caller, *, op_id: str, op_type: OperationType | str, allowed_key: str | None = None,
                model_version: int | None = None, position_id: int | None = None, position_version: int | None = None,
                reauth: bool = False, password: str | None = None, verify: Verifier | None = None,
                scope: str | None = None, params: Mapping[str, Any] | None = None,
                precheck: PreCheck | None = None, role_required: str | None = None) -> Admission:
    """统一步骤 0–6（见模块说明）。``role_required``：只在引擎模式判的角色（第 2b 步，席位之后、口令之前）。"""
    op_type = OperationType(op_type)
    try:
        op_id = check_op_id(op_id)
    except ValueError as exc:
        raise invalid(str(exc)) from None
    existing = await deps.operations.get(op_id)
    if existing is not None:
        return _replay(existing, op_type, deps)
    state = deps.modelstate.current()
    if allowed_key is not None:
        require_allowed(state, allowed_key)
    require_seat(caller)
    if role_required is not None and deps.engine is not None:      # 第 2b 步：只在引擎模式判
        require_role(caller, role_required, what=op_type.value)
    if reauth:
        await require_reauth(caller, now_ms=deps.clock.now_ms(), window_s=int(deps.config_get("reauth_window_s")),
                             password=password, verify=verify)
    if model_version is not None:
        require_model_version(state, model_version)
    position: PositionRecord | None = None
    if position_id is not None:
        position = (await engine_position(deps, position_id) if deps.engine is not None
                    else deps.registry.by_id(position_id))
        if position is None:
            raise not_found(f"没有这个持仓（编号 {position_id}，或已平仓）")
        if position_version is not None:
            require_position_version(position, position_version)
    if precheck is not None:
        await precheck(state, position)
    if deps.engine is not None and position is not None and op_type in _ENGINE_PENDING_GUARDED:
        await _refuse_while_command_pending(deps, position)  # 引擎模式：同一持仓还有指令在等引擎处理就不受理
    state_version = model_version if model_version is not None else position_version
    record, is_new = await deps.operations.begin(
        op_id, op_type, operator=caller.operator, session_id=caller.session_id, scope=scope,
        state_version=state_version, params=params)
    if not is_new:
        return _replay(record, op_type, deps)
    return Admission(record, True, state, position)


def _replay(record: OperationRecord, op_type: OperationType, deps: OpsDeps) -> Admission:
    if record.op_type is not op_type:
        raise invalid(f"操作号 {record.op_id} 已用于另一种操作（{record.op_type.value}），请换一个新的操作号")
    return Admission(record, False, deps.modelstate.current())


# ---------------------------------------------------------------- 结果


def jsonable_result(value: Any) -> Any:
    """结果里的金额一律字符串（``format(x, 'f')``），枚举取值，其余原样；递归处理字典与列表。"""
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {str(key): jsonable_result(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable_result(item) for item in value]
    return value


def response_of(record: OperationRecord) -> dict[str, Any]:
    """成功响应的外壳：``{"op_id","status","result"}``（还没有结果时 ``result`` 为空字典）。"""
    result = record.result if isinstance(record.result, Mapping) else {}
    return {"op_id": record.op_id, "status": record.status.value, "result": jsonable_result(result)}


async def finish_op(deps: OpsDeps, op_id: str, status: OperationStatus, result: Mapping[str, Any],
                    per_position: Any = None) -> OperationRecord:
    return await deps.operations.finish(op_id, status, result=jsonable_result(result),
                                        per_position=jsonable_result(per_position))


_FAILED_STATES = frozenset({IntentState.REJECTED, IntentState.EXPIRED, IntentState.CANCELLED})


def close_outcome(state: IntentState, filled_qty: Decimal) -> tuple[str, OperationStatus]:
    """平仓类意图的结局 → (``closed`` | ``closed_externally`` | ``failed`` | ``unknown``, 操作状态)。
    完成但一笔也没成交 = 已由其它途径平掉；还没到终态（超时、回查中）= 未知，不当成失败也不当成成功。"""
    if state is IntentState.COMPLETED:
        if filled_qty > 0:
            return "closed", OperationStatus.SUCCEEDED
        return "closed_externally", OperationStatus.SUCCEEDED
    if state in _FAILED_STATES:
        return "failed", OperationStatus.FAILED
    return "unknown", OperationStatus.UNKNOWN


async def filled_close_qty(deps: OpsDeps, intent_id: int) -> Decimal:
    """该意图名下平仓类订单（整仓平仓、部分平仓）的累计成交量。"""
    purposes = (OrderPurpose.CLOSE, OrderPurpose.PARTIAL_CLOSE)
    return sum((o.filled_qty for o in await deps.orders.for_intent(intent_id) if o.purpose in purposes), Decimal("0"))


def intent_wait_s(deps: OpsDeps) -> float:
    """等意图到终态的真实秒数：单仓平仓时限，仅轮询降级时放宽一倍。"""
    if deps.wait_s is not None:
        return float(deps.wait_s)
    seconds = float(deps.config_get("close_one_timeout_s"))
    return seconds * 2 if deps.modelstate.current().run_mode is RunMode.POLLING_DEGRADED else seconds


async def fail_op(deps: OpsDeps, op_id: str, exc: BaseException) -> None:
    """内部错误：尽力把进行中的操作记为失败；记不上也不能盖掉原来的错误。"""
    log.error("操作 %s 出现内部错误：%s", op_id, exc, exc_info=exc)
    try:
        await finish_op(deps, op_id, OperationStatus.FAILED, {"message": f"内部错误（{type(exc).__name__}），详情见内核日志"})
    except Exception:
        log.exception("操作 %s 无法记为失败", op_id)


async def run_intent(deps: OpsDeps, spec: Any) -> Any:
    """提交意图并等到终态；超过 ``intent_wait_s`` 返回当时的记录（状态未到终态 = 结果未知）。"""
    submitted = await deps.coordinator.submit(spec)
    return await deps.coordinator.wait_terminal(submitted.intent_id, intent_wait_s(deps))


def intent_result(rec: Any, filled_qty: Decimal, outcome: str) -> dict[str, Any]:
    result: dict[str, Any] = {"intent_id": rec.id, "state": rec.state.value, "filled_qty": filled_qty, "outcome": outcome}
    if outcome in ("failed", "unknown") and rec.state_reason:
        result["reason"] = rec.state_reason
    elif outcome == "failed":
        result["reason"] = "意图被拒绝"
    return result


# ---------------------------------------------------------------- 其它


def load_close_all(deps: OpsDeps) -> Any | None:
    """M2B 的一键全平模块（延迟导入）。不存在、或没有 ``start_close_all`` 返回 None。"""
    if deps.close_all_loader is not None:
        module = deps.close_all_loader()
    else:
        try:
            module = importlib.import_module(CLOSE_ALL_MODULE)
        except ModuleNotFoundError as exc:
            if exc.name != CLOSE_ALL_MODULE:
                raise
            return None
    return module if module is not None and callable(getattr(module, "start_close_all", None)) else None


def _late_failure(task: asyncio.Future) -> None:
    if not task.cancelled() and task.exception() is not None:
        log.error("调用方已取消，操作在后台出错", exc_info=task.exception())


async def run_protected(coro: Awaitable[Any]) -> Any:
    """把一整个操作放进受保护的任务里做完：调用方被取消（例如连接断了）也不会留下做了一半的操作。"""
    task = asyncio.ensure_future(coro)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        task.add_done_callback(_late_failure)
        raise


# ---------------------------------------------------------------- 引擎模式：写指令、等回执

ENGINE_SYNC_WAIT_S = 2.0  # HTTP 请求最多同步等这么久；没等到就答「进行中」，后台任务继续等回执
# 写指令之前「记一笔」链路、一键全平受理时读持仓，各最多等这么久（P4 §4.3、§13 N3）：指令文件的写出不等读账本超过它
ENGINE_LINK_NOTE_TIMEOUT_S = 1.0
ENGINE_LINK_NOTE_TIMEOUT_REASON = "读链路状态超时（引擎账本被占用）"

# 回执是 failed 而原因属于「结果不明」：单子可能已经发出去了，记成失败会让人以为没平
_ACK_UNKNOWN_REASONS = frozenset({"interrupted_outcome_unknown", "internal_error"})
_CHECK_HINT = "请到持仓页和 Binance 页面核对"
# 回执是 refused 而原因在这张表里：给这句中文整句，不再显示「引擎拒绝了这条指令：<原因码>」（X1 §11 V13 (5)）。
# 结果里的 reason 仍是原因码；走通道时这几句不经换字
ACK_REASON_TEXT = {"rescue_close_only": "应急平仓通道只能平仓，不能执行这条指令（引擎没在运行）"}


@dataclass(frozen=True)
class EngineOutcome:
    """一条指令的结局。``result`` 是写进操作记录 ``result`` 的公共部分（各操作再加自己的键）::

        {"engine": True, "command_op_id", "kind", "ack_status", "reason", "warnings", "mode", "finished_ms",
         "waited_ms", "message", "engine_link", "engine_link_reason"}

    ``command_op_id`` 是指令文件里的操作号；指令没有写出去时是空字符串（没有这条指令）；
    写指令出错而查不清写没写出时，也填上换算出来的号（X1 §11 V14 (1)，V15 认可）。"""

    status: OperationStatus  # SUCCEEDED | PARTIAL | FAILED | REJECTED | UNKNOWN
    ack: dict | None  # 到时限还没有回执、或指令没写出去，是 None
    command_op_id: str
    result: dict[str, Any]
    per_position: list[dict[str, Any]]  # 回执里的逐仓明细（一键全平的已换成内核的写法）；没有是 []
    # 怎么结束的（P4 §4.10；不进 result）："acked" 有回执、"timeout" 等到时限没有回执、
    # "error" 指令写出之后出内部错误、"not_sent" 指令没写出去
    ack_wait: str = "acked"
    # X1 §3.3：最后实际走的那条路，"engine" 或 "rescue"（应急平仓通道）；不进 result 的公共键
    via: str = "engine"


def ack_text(value: Any) -> str | None:
    return None if value is None else str(value)


def _ack_entries(ack: Mapping[str, Any]) -> list[dict[str, Any]]:
    listed = ack.get("per_position")
    return [dict(item) for item in listed if isinstance(item, Mapping)] if isinstance(listed, list) else []


def ack_verdict(ack: Mapping[str, Any]) -> tuple[OperationStatus, str]:
    """回执 → (操作状态, 给人看的一句话)。"""
    status, reason = ack.get("status"), ack_text(ack.get("reason"))
    if status == "ok":
        return OperationStatus.SUCCEEDED, "引擎已执行"
    if status == "partial":
        return OperationStatus.PARTIAL, f"引擎只完成了一部分：{reason}"
    if status == "expired":
        return OperationStatus.FAILED, "指令在引擎执行前已过期，没有执行"
    if status == "refused":
        if reason in ACK_REASON_TEXT:
            return OperationStatus.REJECTED, ACK_REASON_TEXT[reason]
        return OperationStatus.REJECTED, f"引擎拒绝了这条指令：{reason}"
    if status == "failed":
        unknown = reason in _ACK_UNKNOWN_REASONS
        if reason == "close_order_not_submitted":  # 下单后读不到持仓（剩余数量是空）：不知道平没平
            unknown = not any(entry.get("remaining_amount") is not None for entry in _ack_entries(ack))
        if unknown:
            return OperationStatus.UNKNOWN, f"引擎执行时中断或出错，结果未知：{reason}；{_CHECK_HINT}"
        return OperationStatus.FAILED, f"引擎没有执行成功：{reason}"
    return OperationStatus.UNKNOWN, f"引擎回执的状态不认识（{status}），结果未知：{_CHECK_HINT}"


def _seconds_text(seconds: float) -> str:
    return format(seconds, "g")


def _link_note(link: str, reason: str | None) -> str:
    """发指令时链路不是 ok：附在「没有回执」后面的那半句。"""
    if link == "missing":
        return f"读不到引擎账本（{reason}）"
    return str(reason or "引擎链路异常")


async def run_engine_command(deps: OpsDeps, *, op_id: str, kind: str, operator: str, wait_s: float = 60.0,
                             symbol: str | None = None, side: str | None = None, fraction: float | None = None,
                             model: str | None = None, included: Sequence[PositionRecord] = ()) -> EngineOutcome:
    """写一条指令并等回执，换算成操作状态。不抛异常（内部错误也换成结局：指令还没写出去是 ``FAILED``，已经写出去是
    ``UNKNOWN``，因为引擎可能照常执行；被取消除外，照常往外抛）。

    ``wait_s`` 是等回执的上限（平掉此仓、部分平仓、切换模型 60 秒；一键全平由调用方另给），指令的过期时间比它早 5 秒。

    不因为链路状态拒绝：链路只记下来写进结果。``deps.wait_s``（测试用）只覆盖等回执的时长，不影响指令的过期时间。
    ``included`` 只有 ``close_all`` 传：预览时的持仓，用来给逐仓明细配编号。"""
    engine = deps.engine
    loop = asyncio.get_running_loop()
    began = loop.time()
    link: str = "missing"
    link_reason: str | None = None
    cid = ""
    # X1 §3.3：通道开关设了（门面上有通道对象）并且是三种平仓之一，才经通道判断；否则下面和 P4 逐字相同
    rescue_channel = getattr(engine, "rescue", None)
    use_rescue = rescue_channel is not None and kind in RESCUE_KINDS
    plan: Any = None

    def on_dead() -> Awaitable[bool]:
        return _rescue_close_gate(deps, op_id, operator)

    def conclude(status: OperationStatus, message: str, ack: dict | None = None,
                 per_position: list[dict[str, Any]] | None = None, ack_wait: str = "acked") -> EngineOutcome:
        via = "rescue" if plan is not None and plan.via == "rescue" else "engine"
        mode = ack.get("mode") if ack is not None else None
        finished = ack.get("finished_ms") if ack is not None else None
        warnings = ack.get("warnings") if ack is not None else None
        result = {
            "engine": True, "command_op_id": cid, "kind": kind,
            "ack_status": ack_text(ack.get("status")) if ack is not None else None,
            "reason": ack_text(ack.get("reason")) if ack is not None else None,
            "warnings": [str(item) for item in warnings] if isinstance(warnings, list) else [],
            "mode": mode if mode in ("dry", "live") else None,
            "finished_ms": finished if isinstance(finished, int) and not isinstance(finished, bool) else None,
            "waited_ms": int((loop.time() - began) * 1000), "message": message,
            "engine_link": link, "engine_link_reason": link_reason}
        if via == "rescue":  # 只有走通道时才有这个键（公共结果的 12 个键不变）
            result["rescue"] = dict(plan.detail)
        return EngineOutcome(status, ack, cid, result, list(per_position or []), ack_wait, via)

    try:
        try:
            link, link_reason = await asyncio.wait_for(engine.link(), ENGINE_LINK_NOTE_TIMEOUT_S)
        except TimeoutError:  # 引擎账本被占住：不为记这一笔拖住指令
            log.warning("操作 %s：读引擎链路状态超过 %s 秒，指令照发", op_id, _seconds_text(ENGINE_LINK_NOTE_TIMEOUT_S))
            link, link_reason = "missing", ENGINE_LINK_NOTE_TIMEOUT_REASON
        except Exception as exc:  # 链路只是记一笔：读不出来也不妨碍发指令
            log.exception("操作 %s：读引擎链路状态出错，指令照发", op_id)
            link, link_reason = "missing", f"读链路状态时出错（{type(exc).__name__}）"
        if use_rescue:  # 第 1–6 步：通道没就绪就不写指令，操作直接记失败（P4-D30：ack_wait 是 not_sent）
            plan = await rescue_channel.prepare(op_id=op_id, operator=operator, on_dead=on_dead)
            if plan.via == "rescue" and not plan.ok:
                return conclude(OperationStatus.FAILED, plan.message, ack_wait="not_sent")
        try:
            sent = await engine.commands.send(op_id=op_id, kind=kind, operator=operator, wait_s=float(wait_s),
                                              symbol=symbol, side=side, fraction=fraction, model=model)
        except OSError as exc:
            # X1 §11 V13 (4)（TS3）：文件可能已经改名写好、之后才出错（例如关目录句柄时）：先找这条指令的文件或回执
            found, written = await _command_already_written(engine, op_id)
            if written is not False:   # 找到了（True），或者查找本身出错、不知道（None；§11 V14 (1)）
                cid = found
                if written:
                    log.error("操作 %s：写指令时出错（%s），但指令 %s 已经在目录里", op_id, type(exc).__name__, cid)
                    text = (f"写指令时出错（{type(exc).__name__}），详情见内核日志；"
                            f"指令已经写出，引擎可能照常执行，{_CHECK_HINT}；请先看持仓再操作")
                else:
                    log.error("操作 %s：写指令时出错（%s），查指令目录又出错：指令可能已经写出", op_id, type(exc).__name__)
                    text = (f"写指令时出错（{type(exc).__name__}），详情见内核日志；"
                            f"查指令目录时也出错，指令可能已经写出，引擎可能照常执行，{_CHECK_HINT}；请先看持仓再操作")
                watch = getattr(engine, "watch", None)
                if watch is not None and cid:   # §11 V14 (2)：照超时分支登记，迟到的回执能发 engine_late_ack
                    try:
                        watch.note_timeout(op_id, cid)
                    except Exception:
                        log.exception("操作 %s：登记等回执超时出错", op_id)
                return conclude(OperationStatus.UNKNOWN, _rescue_words(text) if _via_rescue(plan) else text,
                                ack_wait="error")
            log.error("操作 %s：指令文件写不进去（%s）", op_id, type(exc).__name__)
            return conclude(OperationStatus.FAILED, f"指令文件写不进去（{type(exc).__name__}），指令没有发出；"
                                                    f"需要马上平仓请在 Binance 页面上操作", ack_wait="not_sent")
        cid = sent.command_op_id
        waited = float(deps.wait_s) if deps.wait_s is not None else float(wait_s)  # 覆盖只作用于等待
        if use_rescue:  # 第 8 步：等回执时看执行方还在不在
            ack, plan = await rescue_channel.wait_ack(engine.commands, cid, wait_s=waited, op_id=op_id,
                                                      operator=operator, plan=plan, on_dead=on_dead,
                                                      expires_ms=sent.expires_ms)
        else:
            ack = await engine.commands.wait_ack(cid, wait_s=waited)
        if ack is None:
            watch = getattr(engine, "watch", None)
            if watch is not None:
                try:
                    watch.note_timeout(op_id, cid)  # 之后回执到了，监视发一条「晚到的回执」
                except Exception:
                    log.exception("操作 %s：登记等回执超时出错", op_id)
            message = f"等了 {_seconds_text(waited)} 秒没有收到引擎回执，结果未知：{_CHECK_HINT}"
            if use_rescue and getattr(plan, "waited_s", None) is not None:  # X1 §11 V11 (2)：终点被推后过，写实际等了多久
                message = f"等了 {_seconds_text(plan.waited_s)} 秒没有收到引擎回执，结果未知：{_CHECK_HINT}"
            if link != "ok" and not _via_rescue(plan):
                message += f"（发指令时{_link_note(link, link_reason)}）"
            if _via_rescue(plan):  # 走通道：换字、不附链路注记（引擎不在是已知的事）；回执没写成、指令已过期的各有一句
                rescue_problem = plan.detail.get("problem")
                if rescue_problem == "command_expired":   # §11 V11 (1)：执行方在等回执期间没了、指令已过期：结果未知，不经换字
                    message = plan.message
                elif rescue_problem == "ack_unwritten":
                    message = RESCUE_ACK_UNWRITTEN
                else:
                    message = _rescue_words(message)
            rows = await engine.per_position_rows(None, included) if kind == "close_all" else []
            return conclude(OperationStatus.UNKNOWN, message, None, rows, ack_wait="timeout")
        status, message = ack_verdict(ack)
        # 表里的整句不换字（V13 (5)），只限「拒绝」：别的状态带这些原因码照常换字（§11 V14 (3)）
        whole = status is OperationStatus.REJECTED and ack_text(ack.get("reason")) in ACK_REASON_TEXT
        if _via_rescue(plan) and not whole:
            message = _rescue_words(message)
            if ack_text(ack.get("reason")) == "rescue_ledger_unwritable":
                message += RESCUE_LEDGER_NOTE
        rows = await engine.per_position_rows(ack, included) if kind == "close_all" else _ack_entries(ack)
        return conclude(status, message, ack, rows)
    except Exception as exc:
        log.exception("操作 %s：写指令或等回执时出现内部错误", op_id)
        if cid:  # 指令已经在目录里：引擎可能照常执行，结果不明，不能记成失败让人以为没平
            text = (f"内部错误（{type(exc).__name__}），详情见内核日志；"
                    f"指令已经写出，引擎可能照常执行，{_CHECK_HINT}；请先看持仓再操作")
            return conclude(OperationStatus.UNKNOWN, _rescue_words(text) if _via_rescue(plan) else text,
                            ack_wait="error")
        return conclude(OperationStatus.FAILED, f"内部错误（{type(exc).__name__}），详情见内核日志；指令没有发出",
                        ack_wait="not_sent")


# ---------------------------------------------------------------- X1 §3.3、§3.6：应急平仓通道（只在通道开关设了时用到）

RESCUE_KINDS = ("close_one", "partial_close", "close_all")   # 引擎不在时能经通道执行的三种指令
RESCUE_ACK_UNWRITTEN = ("应急平仓通道已经执行了这条指令，但回执没能写出来（桥接目录写不了）："
                        "结果请到持仓页和 Binance 页面核对")
RESCUE_LEDGER_NOTE = "（引擎账本写不进去，这条指令没有执行、没有下单）"


async def _command_already_written(engine: Any, op_id: str) -> tuple[str, bool | None]:
    """发指令时出了 ``OSError``：查这条指令写没写出（X1 §11 V13 (4)），返回（指令文件里的操作号, 写没写出）：

    - 文件已经在 ``control/commands/`` 里（还没回执、没过期），或者已经有回执 →（操作号, True）；
    - 都没有 →（""，False），照 P4 记「没有发出」；
    - 查的时候又出错 →（操作号, None）：不知道，按「可能已经写出」记，不记「没有发出」（§11 V14 (1)）；只记日志。
      操作号换算不出来时是 ""。

    指令文件里的操作号由桥接层的 ``command_op_id`` 换算：只在这一处、用到时才导入（本层其余地方仍只经门面用桥接层）。"""
    cid = ""
    try:
        from dmr_kernel.bridge import command_op_id

        cid = command_op_id(op_id)
        if await engine.pending_command(command_op_id=cid) is not None:
            return cid, True
        if await engine.commands.read_ack(cid) is not None:
            return cid, True
    except Exception:
        log.exception("操作 %s：写指令出错之后查指令文件又出错，按指令可能已经写出处理", op_id)
        return cid, None
    return "", False


def _via_rescue(plan: Any) -> bool:
    return plan is not None and getattr(plan, "via", None) == "rescue"


def _rescue_words(text: str) -> str:
    """走通道时只在三句话上把「引擎」换成「应急平仓通道」（§3.3）：ack_verdict 给的那句、等不到回执那句、指令已写出后的
    内部错误那句。R1–R6 不经它。"""
    return text.replace("引擎", "应急平仓通道")


async def _rescue_close_gate(deps: OpsDeps, op_id: str, operator: str) -> bool:
    """§3.6 ``on_dead``：开仓闸不是已停止 → 关闸并立即重写设置文件；已经是已停止就什么都不做。返回闸是不是已关并落盘
    （已经是已停止算真）。任何异常只记日志、返回假（关闸失败不拦平仓）。"""
    try:
        if deps.modelstate.current().gate is Gate.STOPPED:
            return True
        await deps.modelstate.set_gate(Gate.STOPPED, reason=f"应急平仓通道（操作 {op_id}，{operator}）")
        return bool(await deps.engine.writer.write_now())
    except Exception:
        log.exception("操作 %s：应急平仓通道之前关闸出错，平仓照常进行", op_id)
        return False


# 这两种操作在准入时要看同一持仓有没有指令还在等引擎处理；一键全平、停止不查（应急操作不能被挡）
_ENGINE_PENDING_GUARDED = frozenset({OperationType.CLOSE_ONE, OperationType.PARTIAL_CLOSE})
_PENDING_CLOSE_KINDS = ("close_one", "partial_close")  # 要找的指令种类


def _utc_text(ms: int) -> str:
    try:  # 外来指令文件的 expires_ms 可能超出日期范围（P4 §4.11）：换算不了给「时间未知」，不抛异常
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (OverflowError, OSError, ValueError, TypeError):
        return "时间未知"


async def _refuse_while_command_pending(deps: OpsDeps, position: PositionRecord) -> None:
    """同一持仓（币种 + 方向）在指令目录里有一条「平掉此仓」或「部分平仓」的指令，没有回执、也没过期 → 409。

    内核重启之后 ``EngineTasks`` 里的占用已经没有了，而上一条指令可能还等着引擎取：这时再发一条，引擎会两条都执行。
    放在准入的最后、登记操作之前：被拒绝的请求不占操作号、不写指令；同一个操作号重发在准入的第 0 步就答了，到不了这里。
    币种、方向照指令文件里的写法比（交易所原始代码、小写方向）。读指令目录出错时不挡，只记日志。"""
    try:
        found = await deps.engine.pending_command(symbol=position.symbol, side=position.side.value.lower(),
                                                  kinds=_PENDING_CLOSE_KINDS)
    except Exception:
        log.exception("准入：读指令目录出错，这一次不按「有指令在等引擎处理」挡（%s %s）", position.symbol,
                      position.side.value)
        return
    if found is not None:
        raise not_allowed(f"这笔持仓有一条指令还在等引擎处理（操作号 {found['op_id']}，"
                          f"最晚 {_utc_text(found['expires_ms'])} 过期），请等它有结果后再操作")


def engine_close_result(outcome: EngineOutcome) -> dict[str, Any]:
    """平掉此仓、部分平仓写进操作记录的结果：公共部分，再加 ``close_keys_from_ack`` 的七个键：``outcome``（closed /
    closed_externally / failed / unknown，取值集合和缺省模式相同）、``position_closed``、``intent_id``、``state``、
    ``filled_qty``（引擎没有意图，回执不带成交量：两个都是 None）、``order_id``、``remaining_amount``（回执逐仓明细里的值）。"""
    return {**outcome.result, **close_keys_from_ack(outcome.status, outcome.ack)}


def close_keys_from_ack(status: OperationStatus, ack: Mapping[str, Any] | None) -> dict[str, Any]:
    """从回执算平掉此仓、部分平仓结果里的七个键（P4 §4.14、§4.17；正常路径和重启收尾共用）。

    ``outcome`` 说的是「这条平仓指令做成了没有」；``position_closed`` 说的是「仓位没了没有」：回执逐仓结果是
    ``closed``、``already_flat`` → 真，``partially_closed`` → 假，失败、未知、没有回执 → None。"""
    entries = _ack_entries(ack) if ack is not None else []
    entry = entries[0] if entries else {}
    listed = entry.get("result")
    if status is OperationStatus.UNKNOWN:
        verdict = "unknown"
    elif listed in ("closed", "partially_closed"):
        verdict = "closed"
    elif listed == "already_flat":
        verdict = "closed_externally"
    elif listed is None and status is OperationStatus.SUCCEEDED:
        verdict = "closed"  # 回执说做成了却没带逐仓明细（引擎不会这样写）
    else:
        verdict = "failed"
    if listed in ("closed", "already_flat"):
        position_closed: bool | None = True
    elif listed == "partially_closed":
        position_closed = False
    else:
        position_closed = None
    ack_status = ack.get("status") if ack is not None else None
    return {"outcome": verdict, "position_closed": position_closed, "intent_id": None,
            "state": "no_ack" if ack is None else ack_text(ack_status), "filled_qty": None,
            "order_id": entry.get("order_id"), "remaining_amount": entry.get("remaining_amount")}


class EngineTasks:
    """引擎模式下在后台等回执的操作任务。全进程一个，装配层造好后放进 ``OpsDeps.engine_tasks``。"""

    def __init__(self, *, sync_wait_s: float = ENGINE_SYNC_WAIT_S) -> None:
        self._sync_wait_s = float(sync_wait_s)
        self._tasks: dict[str, asyncio.Task] = {}  # 操作号 → 任务
        self._keys: dict[str, str] = {}  # 互斥用的名字 → 占着它的操作号
        self._guards: dict[str, asyncio.Lock] = {}  # 按名字存，不清理（一个持仓编号一把，数量有限）

    def _running(self, op_id: str | None) -> asyncio.Task | None:
        task = self._tasks.get(op_id) if op_id is not None else None
        return task if task is not None and not task.done() else None

    def spawn(self, op_id: str, coro: Awaitable[Any], *, key: str | None = None) -> asyncio.Task:
        """起后台任务。``op_id`` 已有任务在跑、或 ``key`` 被别的操作占着，都是程序错误（``ValueError``）：
        调用方必须先在 ``guard(key)`` 里查过 ``holder(key)``。任务结束时自己从表里去掉；漏出的异常只记日志。"""
        problem = None
        if self._running(op_id) is not None:
            problem = f"操作 {op_id} 已经有后台任务在跑"
        elif key is not None and self.holder(key) is not None:
            problem = f"{key} 已被操作 {self.holder(key)} 占着"
        if problem is not None:
            close = getattr(coro, "close", None)
            if callable(close):
                close()  # 不会再被执行的协程：关掉，免得留下「从未等待」的告警
            raise ValueError(problem)
        task = asyncio.ensure_future(coro)
        self._tasks[op_id] = task
        if key is not None:
            self._keys[key] = op_id
        task.add_done_callback(lambda done: self._finished(op_id, key, done))
        return task

    def _finished(self, op_id: str, key: str | None, task: asyncio.Task) -> None:
        if self._tasks.get(op_id) is task:
            del self._tasks[op_id]
        if key is not None and self._keys.get(key) == op_id and self._running(op_id) is None:
            del self._keys[key]
        if not task.cancelled() and task.exception() is not None:
            log.error("操作 %s 的后台任务出错", op_id, exc_info=task.exception())

    def holder(self, key: str) -> str | None:
        """这个 ``key`` 上正在跑的操作号；没有是 None。"""
        op_id = self._keys.get(key)
        return op_id if self._running(op_id) is not None else None

    def guard(self, key: str) -> asyncio.Lock:
        """同一个 ``key`` 永远返回同一把锁。「查 ``holder`` → 准入 → ``spawn``」这一段要在它里面做。"""
        lock = self._guards.get(key)
        if lock is None:
            lock = self._guards[key] = asyncio.Lock()
        return lock

    async def settle(self, op_id: str) -> bool:
        """最多等 ``sync_wait_s`` 秒；返回任务是否已经结束。没有这个任务返回 True。"""
        task = self._running(op_id)
        if task is None:
            return True
        await asyncio.wait({task}, timeout=self._sync_wait_s)
        return task.done()

    async def wait(self, op_id: str) -> None:
        """一直等到任务结束（正常结束、出错、被取消都算）；没有这个任务立刻返回。"""
        task = self._running(op_id)
        if task is not None:
            await asyncio.wait({task})

    async def stop(self) -> None:
        """关停时调：取消全部任务并等它们退出。被取消的操作留在进行中，下次启动按回执收尾。"""
        tasks = [task for task in self._tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def running_response(op_id: str) -> dict[str, Any]:
    """指令已写出、还没等到回执时的答复（外壳同 ``response_of``）。"""
    return {"op_id": op_id, "status": "running",
            "result": {"status": "running",
                       "message": "指令已写出，正在等引擎回执；结果看 operation 帧或 GET /operations/{op_id}"}}


def engine_response(record: OperationRecord) -> dict[str, Any]:
    """记录还没到终态 → ``running_response``；到了终态 → ``response_of``。"""
    if record.status in (OperationStatus.ACCEPTED, OperationStatus.RUNNING):
        return running_response(record.op_id)
    return response_of(record)


async def engine_position(deps: OpsDeps, position_id: int) -> PositionRecord | None:
    """按编号找引擎的一笔持仓（引擎模式下 ``admit`` 用它取持仓）。没有这个编号返回 None；引擎账本读不到 503。"""
    record, why = await deps.engine.position_lookup(position_id)
    if why is not None:
        raise unavailable(f"读不到引擎账本（{why}），找不到这笔持仓；需要马上平仓请用「一键全平」或在 Binance 页面上操作")
    return record
