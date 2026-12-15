"""模型切换（第 6 层 ops，报告 F6）。

``Switch(deps, *, intents, close_all, bus, crash, poll_s=0.5)``（调用方都要是持有席位的会话；本机令牌不能切换）：

- ``await preview(caller, *, op_id, target)`` → 结果字典（也存在操作记录里，重复的操作号返回同一份）::
      {"target","model_version","current":{"active_model","gate","suppressions","op_locks"},"counts_by_ownership",
       "open_orders":[...],"expires_ms","notes":[...]}
  置「切换预览中」锁（有效期 ``switch_preview_ttl_s``），预览期间不新开仓（协调者据 ``can_open`` 跳过并写进意图原因，留痕）。
  ``model_version`` 是拿锁之后的状态版本，确认时拿它核对。
- ``await cancel(caller, *, op_id)`` → ``{"cancelled": True}``：只有发起预览的会话能取消。
- ``await confirm(caller, *, op_id, model_version, mode, password=None, verify=None)`` → ``(记录, 报文)``，``mode`` 是
  ``"keep"``（保留原规则继续托管，同步做完）或 ``"close_all_first"``（先走一键全平，范围固定全部托管持仓，立即返回
  ``status="running"``，后台做完；全部结果为已平或已由外部平掉才继续）。报文 ``{"status","active_model","gate","detail"}``，
  失败时另有 ``reason``（停不稳、平不完等：留在旧模型的已停止，不是错误码，HTTP 仍是 200）。
- ``await wait(op_id)``：等先平后切的后台任务；``await expire_due()``：清掉到期的预览（返回是否清了）；
  ``await on_seat_changed(holder_session_id)``：席位被释放或被别人拿走时取消预览（持有者自己续租不取消）；
  ``await start()`` / ``await stop()``：订阅总线上的 ``SeatChanged`` 事件（按类名与字段识别：ops 层不能导入 api 层），
  并起一个每秒清理到期预览的任务；
- ``crashed``：中断点 8（``switch_midway``，F6 第 4–6 步之间）触发时的 ``CrashSignal``。

执行（F6 第 3–8 步）：加「切换中」锁 → 关闸、撤未成交的开仓单 → ``switch_settle_s`` 内停稳（开仓意图全部终态、没有状态未知的订单、
没有接管中或保护重建中的持仓）→ **中断点 8** → 同一事务写新生效模型并解锁（``modelstate.set_active_model``，一律已停止）。
停不稳就释放锁，留在旧模型的已停止。

``BulkOps(close_all, switch)``：路由层从 ``app.state.bulk_ops`` 取这一对服务。

引擎模式用同文件里的 ``EngineSwitch(deps, *, close_all, bus)``（``Switch`` 的子类，装配层构造；``Switch`` 不动）。预览锁、取消、
到期、席位变化、先平后切的外壳都是继承来的；换掉的是切换本体：内核写一条 ``switch_model`` 指令，引擎回执 ``ok`` 之后才改生效模型。
- 目标只能是 ``m1``、``m2``。
- 步骤：先看引擎链路（不是 ``ok`` 就直接失败，不拿锁、不写指令）→ 加「切换中」锁 → 关闸、立即重写设置文件（没有落盘就失败，
  不写指令）→ 写指令、等回执（最长 60 秒）→ 回执 ``ok``：同一事务写新生效模型并解锁；没有回执：解锁，记 ``unknown``
  （引擎的模型可能已经变了）；其余：留在旧模型的已停止。
- ``keep`` 方式的确认最多同步等 2 秒，回执没到先答 ``status="running"``（报文里的生效模型、闸是当时的现值），后台做完。
- 没拿到「切换中」锁的任务不放锁：同一次预览被确认了两次时，后到的那个只把自己记失败，不动先到的那个拿着的锁。
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
from typing import Any

from dmr_kernel.core.crashpoints import CrashRegistry, CrashSignal
from dmr_kernel.core.events import EventBus
from dmr_kernel.core.modelstate import OpLockConflict, StaleVersion, allowed_operations
from dmr_kernel.core.types import (
    Gate,
    IntentAction,
    Model,
    OperationStatus,
    OperationType,
    OpLock,
    Ownership,
    PositionStatus,
    ProtectionState,
    OrderState,
)
from dmr_kernel.ledger.records import OperationRecord
from dmr_kernel.ops.close_all import CloseAll
from dmr_kernel.ops.close_all import EngineCloseAll  # 引擎模式；单列一行，上一行不动
from dmr_kernel.ops.common import (
    Caller,
    OpRejected,
    OpsDeps,
    Verifier,
    admit,
    finish_op,
    invalid,
    jsonable_result,
    not_allowed,
    require_seat,
    run_engine_command,
    run_protected,
    seat_required,
)

from dmr_kernel.core.configdefs import ROLE_DEVELOPER  # 引擎模式的角色判定；单列一行，上面的不动
from dmr_kernel.ops.common import require_role  # 同上

log = logging.getLogger(__name__)

__all__ = ["BulkOps", "EngineSwitch", "MODES", "Switch"]

MODES = ("keep", "close_all_first")
MODE_LABEL = {"keep": "保留原规则继续托管", "close_all_first": "先全部平仓再切换"}
OP_ID_ROOM = 61
_UNKNOWN_ORDER = frozenset({OrderState.SENT_UNKNOWN, OrderState.PENDING_SEND})


@dataclasses.dataclass
class BulkOps:
    close_all: Any  # CloseAll，引擎模式是 EngineCloseAll
    switch: Any  # Switch，引擎模式是 EngineSwitch


@dataclasses.dataclass
class _Preview:
    op_id: str
    session_id: int
    target: Model
    expires_ms: int


class Switch:
    def __init__(self, deps: OpsDeps, *, intents: Any, close_all: CloseAll, bus: EventBus | None,
                 crash: CrashRegistry | None, poll_s: float = 0.5) -> None:
        self._deps = deps
        self._intents = intents
        self._close_all = close_all
        self._bus = bus
        self._crash = crash
        self._poll_s = poll_s
        self._preview: _Preview | None = None
        self._tasks: dict[str, asyncio.Task] = {}
        self._done: dict[str, asyncio.Event] = {}
        self._sub: Any = None
        self._sweeper: asyncio.Task | None = None
        self.crashed: CrashSignal | None = None

    # ================================================================ 预览

    @staticmethod
    def _need_session(caller: Caller) -> int:
        if not caller.is_session or caller.session_id is None:
            raise seat_required("切换模型只能由持有操作席位的会话进行，本机令牌不能切换")
        require_seat(caller)  # 先于允许表：没有席位的会话看到的是「需要席位」，不是别的原因
        return caller.session_id

    def _target_of(self, target: Any) -> Model:
        try:
            model = Model(target) if isinstance(target, str) else None
        except ValueError:
            model = None
        if model is None:
            raise invalid("目标模型必须是 m1、m2 或 m3")
        if model is self._deps.modelstate.current().active_model:
            raise invalid("目标模型就是当前生效模型，无需切换")
        return model

    async def preview(self, caller: Caller, *, op_id: str, target: Any) -> dict[str, Any]:
        return await run_protected(self._preview_op(caller, op_id, target))

    async def _preview_op(self, caller: Caller, op_id: str, target: Any) -> dict[str, Any]:
        deps = self._deps
        session_id = self._need_session(caller)
        model = self._target_of(target)
        admission = await admit(deps, caller, op_id=op_id, op_type=OperationType.SWITCH, allowed_key="switch",
                                scope=model.value, params={"target": model.value})
        if not admission.is_new:
            return jsonable_result(admission.record.result or {})
        now = deps.clock.now_ms()
        expires = now + int(deps.config_get("switch_preview_ttl_s")) * 1000
        try:
            await deps.modelstate.acquire_op_lock(OpLock.SWITCH_PREVIEW, owner=f"session:{session_id}",
                                                  expires_ms=expires)
        except OpLockConflict as exc:
            await finish_op(deps, op_id, OperationStatus.REJECTED, {"message": str(exc)})
            raise not_allowed(str(exc)) from None
        self._preview = _Preview(op_id, session_id, model, expires)
        state = deps.modelstate.current()
        counts = {owner.value: 0 for owner in (Ownership.STRATEGY, Ownership.TAKEOVER, Ownership.AI, Ownership.NONE)}
        for rec in deps.registry.all_active():
            counts[rec.ownership.value] += 1
        orders = [{"client_order_id": o.client_order_id, "symbol": o.symbol,
                   "position_side": getattr(o.position_side, "value", o.position_side),
                   "purpose": getattr(o.purpose, "value", o.purpose), "qty": o.qty,
                   "state": o.state.value} for o in await deps.orders.non_terminal()]
        notes = ["已有持仓的归属与退出规则不变；切走后策略仓仍按信号平仓"]
        if model is Model.M3:
            notes.append("切到模型 3：不开仓，也不接管新仓")
        if state.gate is Gate.RUNNING:
            notes.append("当前在运行中：确认切换时会先停止（关闸、撤未成交的开仓单）")
        notes.append("切换完成后开仓闸一律是已停止，需要手动启动")
        result = {
            "target": model.value, "model_version": state.version,
            "current": {"active_model": state.active_model.value, "gate": state.gate.value,
                        "suppressions": sorted(s.value for s in state.suppressions),
                        "op_locks": sorted(lock.value for lock in state.op_locks)},
            "counts_by_ownership": counts, "open_orders": orders, "expires_ms": expires, "notes": notes}
        result = jsonable_result(result)
        await finish_op(deps, op_id, OperationStatus.SUCCEEDED, result)
        return result

    # ================================================================ 取消、到期、席位

    async def cancel(self, caller: Caller, *, op_id: str) -> dict[str, Any]:
        return await run_protected(self._cancel_op(caller, op_id))

    async def _cancel_op(self, caller: Caller, op_id: str) -> dict[str, Any]:
        deps = self._deps
        self._need_session(caller)

        async def mine(state: Any, position: Any) -> None:
            if self._preview is not None and self._preview.session_id != caller.session_id:
                raise not_allowed("这个切换预览属于另一个会话，只有发起它的会话可以取消")

        admission = await admit(deps, caller, op_id=op_id, op_type=OperationType.SWITCH, allowed_key="switch_cancel",
                                params={"cancel": True}, precheck=mine)
        if not admission.is_new:
            return {"cancelled": True}
        await self._drop_preview()
        await finish_op(deps, op_id, OperationStatus.SUCCEEDED, {"cancelled": True})
        return {"cancelled": True}

    async def _drop_preview(self) -> None:
        self._preview = None
        await self._deps.modelstate.release_op_lock(OpLock.SWITCH_PREVIEW)

    async def expire_due(self) -> bool:
        state = self._deps.modelstate.current()
        if OpLock.SWITCH_PREVIEW not in state.op_locks:
            return False
        expires = self._preview.expires_ms if self._preview is not None else state.op_lock_expires_ms
        if expires is None or self._deps.clock.now_ms() < expires:
            return False
        await self._drop_preview()
        return True

    async def on_seat_changed(self, holder_session_id: int | None) -> bool:
        if OpLock.SWITCH_PREVIEW not in self._deps.modelstate.current().op_locks:
            return False
        if self._preview is not None and holder_session_id == self._preview.session_id:
            return False
        await self._drop_preview()
        return True

    def _on_event(self, event: Any) -> Any:
        if type(event).__name__ == "SeatChanged" and hasattr(event, "holder_session_id"):
            return self.on_seat_changed(event.holder_session_id)
        return None

    async def start(self) -> None:
        if self._bus is not None and self._sub is None:
            self._sub = self._bus.subscribe(None, self._on_event, name="switch-seat-watch")
        if self._sweeper is None:
            self._sweeper = asyncio.ensure_future(self._sweep())

    async def _sweep(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            try:
                await self.expire_due()
            except Exception:
                log.exception("清理到期的切换预览出错")

    async def stop(self) -> None:
        if self._sub is not None:
            self._sub.cancel()
            self._sub = None
        if self._sweeper is not None:
            self._sweeper.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._sweeper
            self._sweeper = None

    # ================================================================ 确认

    async def wait(self, op_id: str) -> None:
        done = self._done.get(op_id)
        if done is not None:
            await done.wait()

    def _payload_of(self, record: OperationRecord) -> dict[str, Any]:
        if isinstance(record.result, dict) and "status" in record.result:
            return jsonable_result(record.result)
        state = self._deps.modelstate.current()
        return {"status": "running", "active_model": state.active_model.value, "gate": state.gate.value,
                "detail": "先全部平仓，全部已平后再切换模型"}

    async def confirm(self, caller: Caller, *, op_id: str, model_version: int, mode: Any, password: str | None = None,
                      verify: Verifier | None = None) -> tuple[OperationRecord, dict[str, Any]]:
        return await run_protected(self._confirm_op(caller, op_id, model_version, mode, password, verify))

    async def _confirm_op(self, caller: Caller, op_id: str, model_version: int, mode: Any, password: str | None,
                          verify: Verifier | None) -> tuple[OperationRecord, dict[str, Any]]:
        deps = self._deps
        self._need_session(caller)
        if mode not in MODES:
            raise invalid("切换方式必须是 keep（保留原规则）或 close_all_first（先全部平仓再切换）")
        preview = self._preview

        async def mine_and_fresh(state: Any, position: Any) -> None:
            current = self._preview
            if current is None:
                raise not_allowed("切换预览已失效，请重新预览")
            if current.session_id != caller.session_id:
                raise not_allowed("这个切换预览属于另一个会话，只有发起它的会话可以确认")
            if deps.clock.now_ms() >= current.expires_ms:
                await self._drop_preview()
                raise not_allowed("切换预览已过期，请重新预览")

        admission = await admit(deps, caller, op_id=op_id, op_type=OperationType.SWITCH, allowed_key="switch_confirm",
                                model_version=model_version, reauth=True, password=password, verify=verify,
                                scope=preview.target.value if preview else None, params={"mode": mode},
                                precheck=mine_and_fresh)
        if not admission.is_new:
            return admission.record, self._payload_of(admission.record)
        target = self._preview.target
        old = admission.state.active_model
        if mode == "keep":
            return await self._commit(caller, op_id, target, old, mode, None, model_version)
        return await self._start_close_first(caller, admission.record, target, old)

    # ------------------------------------------------------------ 先平后切

    async def _start_close_first(self, caller: Caller, record: OperationRecord, target: Model,
                                 old: Model) -> tuple[OperationRecord, dict[str, Any]]:
        deps = self._deps
        op_id = record.op_id
        inner_id = f"{op_id[:OP_ID_ROOM]}:ca"
        fresh = dataclasses.replace(caller, reauth_ms=deps.clock.now_ms()) if caller.is_session else caller
        try:
            await self._close_all.start(fresh, op_id=inner_id, scope="all_managed",
                                        model_version=deps.modelstate.current().version, parent_op_id=op_id)
        except OpRejected as exc:
            await finish_op(deps, op_id, OperationStatus.REJECTED, {"status": "failed", "reason": exc.message,
                                                                    "active_model": old.value, "gate": "stopped"})
            raise
        self._preview = None
        done = asyncio.Event()
        self._done[op_id] = done
        self._tasks[op_id] = asyncio.ensure_future(self._after_close_all(caller, op_id, inner_id, target, old, done))
        return record, self._payload_of(record)

    async def _after_close_all(self, caller: Caller, op_id: str, inner_id: str, target: Model, old: Model,
                               done: asyncio.Event) -> None:
        deps = self._deps
        rows: list = []
        crashed = False
        try:
            await self._close_all.wait(inner_id)
            inner = await deps.operations.get(inner_id)
            rows = list(inner.per_position or []) if inner is not None else []
            if inner is None or inner.status is not OperationStatus.SUCCEEDED:
                bad = [f"{r['symbol']} {r['side']}：{r['result']}" for r in rows
                       if r["result"] not in ("closed", "closed_externally")]
                why = "一键全平没有全部完成" + (f"（{'；'.join(bad[:5])}）" if bad else "") + "，留在旧模型的已停止"
                if inner is not None and inner.status is OperationStatus.ABORTED:
                    why = "一键全平被中止，留在旧模型的已停止"
                await self._fail(op_id, old, why, rows)
                return
            permission = allowed_operations(deps.modelstate.current())["switch"]
            if not permission.allowed:
                await self._fail(op_id, old, f"{permission.reason}，留在旧模型的已停止", rows)
                return
            await self._commit(caller, op_id, target, old, "close_all_first", rows, None)
        except CrashSignal as signal:
            self.crashed = signal
            crashed = True
        except Exception as exc:
            log.exception("先平后切 %s 出现内部错误", op_id)
            await self._release_locks()
            with contextlib.suppress(Exception):
                await finish_op(deps, op_id, OperationStatus.FAILED,
                                {"status": "failed", "active_model": old.value, "gate": "stopped",
                                 "reason": f"内部错误（{type(exc).__name__}），详情见内核日志"})
        finally:
            if not crashed:
                done.set()
                self._tasks.pop(op_id, None)

    # ------------------------------------------------------------ 切换本体（F6 第 3–8 步）

    async def _release_locks(self) -> None:
        ms = self._deps.modelstate
        for lock in (OpLock.SWITCHING, OpLock.SWITCH_PREVIEW):
            with contextlib.suppress(OpLockConflict):
                await ms.release_op_lock(lock)
        self._preview = None

    async def _fail(self, op_id: str, old: Model, reason: str,
                    per_position: Any = None) -> tuple[OperationRecord, dict[str, Any]]:
        deps = self._deps
        await self._release_locks()
        if deps.modelstate.current().gate is not Gate.STOPPED:
            await deps.modelstate.set_gate(Gate.STOPPED, reason=f"切换失败（操作 {op_id}）")
        payload = {"status": "failed", "active_model": old.value, "gate": "stopped", "reason": reason}
        record = await finish_op(deps, op_id, OperationStatus.FAILED, payload, per_position=per_position)
        return record, payload

    async def _unsettled(self) -> list[str]:
        deps = self._deps
        reasons: list[str] = []
        opens = await self._intents.non_terminal(action=IntentAction.OPEN)
        if opens:
            reasons.append(f"仍有 {len(opens)} 个开仓意图没到终态")
        unknown = [o for o in await deps.orders.non_terminal() if o.state in _UNKNOWN_ORDER]
        if unknown:
            reasons.append(f"仍有 {len(unknown)} 个状态未知的订单")
        registered = deps.registry.registered()
        taking = [r for r in registered if r.status is PositionStatus.TAKING_OVER]
        if taking:
            reasons.append(f"仍有 {len(taking)} 个接管中的持仓")
        rebuilding = [r for r in registered if r.protection_state is ProtectionState.REBUILDING]
        if rebuilding:
            reasons.append(f"仍有 {len(rebuilding)} 个持仓的保护在重建中")
        return reasons

    async def _commit(self, caller: Caller, op_id: str, target: Model, old: Model, mode: str, per_position: Any,
                      expected_version: int | None) -> tuple[OperationRecord, dict[str, Any]]:
        deps = self._deps
        # 停稳的时限从停旧模型这一步开始算（F6：switch_settle_s 秒内停不稳就放弃）
        deadline = deps.clock.now_ms() + int(deps.config_get("switch_settle_s")) * 1000
        try:
            try:
                await deps.modelstate.acquire_op_lock(OpLock.SWITCHING, owner=op_id, expected_version=expected_version)
            except (OpLockConflict, StaleVersion) as exc:
                return await self._fail(op_id, old, f"{exc}，留在旧模型的已停止", per_position)
            await deps.modelstate.set_gate(Gate.STOPPED, reason=f"模型切换（操作 {op_id}）：先停旧模型")
            try:
                await deps.coordinator.cancel_unfilled_opens(model=None, reason=f"模型切换（操作 {op_id}）")
            except Exception:
                log.exception("切换时撤未成交的开仓单出错（操作 %s）", op_id)
            while True:
                reasons = await self._unsettled()
                if not reasons:
                    break
                if deps.clock.now_ms() >= deadline:
                    why = f"{int(deps.config_get('switch_settle_s'))} 秒内旧模型没有停稳：{'；'.join(reasons)}，留在旧模型的已停止"
                    return await self._fail(op_id, old, why, per_position)
                await asyncio.sleep(self._poll_s)
            if self._crash is not None:
                self._crash.hit("switch_midway")
            try:
                await deps.modelstate.set_active_model(
                    target, expected_version=deps.modelstate.current().version, operator=caller.operator, op_id=op_id,
                    mode=MODE_LABEL[mode])
            except (OpLockConflict, StaleVersion) as exc:
                return await self._fail(op_id, old, f"{exc}，留在旧模型的已停止", per_position)
            self._preview = None
            payload = {"status": "succeeded", "active_model": target.value, "gate": "stopped",
                       "detail": f"生效模型已由 {old.value} 切换为 {target.value}（{MODE_LABEL[mode]}）；开仓闸已停止，需要手动启动"}
            record = await finish_op(deps, op_id, OperationStatus.SUCCEEDED, payload, per_position=per_position)
            return record, payload
        except CrashSignal as signal:
            self.crashed = signal
            raise


# ---------------------------------------------------------------- 引擎模式

ENGINE_MODELS = (Model.M1, Model.M2)
ENGINE_PREVIEW_NOTES = (
    "切换由引擎执行：内核写一条指令，引擎回执后才改生效模型",
    "已有持仓继续按原策略管理",
    "切换完成后开仓闸一律是已停止，需要手动启动",
    "等引擎回执期间不能停止、不能一键全平；平掉此仓不受影响",
)
ENGINE_RUNNING_DETAIL = "切换进行中：正在等引擎回执，或正在等一键全平结束"
ENGINE_MODEL_HINT = "看状态里的引擎模型；和这里不一致时再做一次切换"


class EngineSwitch(Switch):
    """引擎模式的模型切换：模型是引擎的，内核写一条 ``switch_model`` 指令，回执 ``ok`` 之后才改自己的生效模型。"""

    def __init__(self, deps: OpsDeps, *, close_all: EngineCloseAll, bus: EventBus | None) -> None:
        super().__init__(deps, intents=None, close_all=close_all, bus=bus, crash=None)

    # ---- 三个对外入口：先判席位（本机令牌、没席位的会话照旧是 409 seat_required），再判角色（投资人 403），然后才是原流程。
    # 角色判定排在操作号去重之前：同一个操作号换一个投资人账号重发，被拒绝而不是重放。预览也判：预览会挂「切换预览中」锁。

    async def preview(self, caller: Caller, *, op_id: str, target: Any) -> dict[str, Any]:
        self._need_session(caller)
        require_role(caller, ROLE_DEVELOPER, what="switch_preview")
        await self._refuse_while_rescue()  # X1 §3.8
        return await super().preview(caller, op_id=op_id, target=target)

    async def confirm(self, caller: Caller, *, op_id: str, model_version: int, mode: Any, password: str | None = None,
                      verify: Verifier | None = None) -> tuple[OperationRecord, dict[str, Any]]:
        self._need_session(caller)
        require_role(caller, ROLE_DEVELOPER, what="switch_confirm")
        await self._refuse_while_rescue()  # X1 §3.8
        return await super().confirm(caller, op_id=op_id, model_version=model_version, mode=mode, password=password,
                                     verify=verify)

    async def cancel(self, caller: Caller, *, op_id: str) -> dict[str, Any]:
        self._need_session(caller)
        require_role(caller, ROLE_DEVELOPER, what="switch_cancel")
        return await super().cancel(caller, op_id=op_id)

    async def _refuse_while_rescue(self) -> None:
        """X1 §3.8：应急平仓通道在运行（启动中、运行中、卡住）→ 409。通道开关没设（门面上没有通道对象）时什么都不做。"""
        rescue_channel = getattr(self._deps.engine, "rescue", None)
        if rescue_channel is not None and await rescue_channel.blocking() is not None:
            raise not_allowed(RESCUE_SWITCH_REFUSAL)

    def _target_of(self, target: Any) -> Model:
        try:
            model = Model(target) if isinstance(target, str) else None
        except ValueError:
            model = None
        if model not in ENGINE_MODELS:
            raise invalid("引擎模式只能在模型一、模型二之间切换")
        if model is self._deps.modelstate.current().active_model:
            raise invalid("目标模型就是当前生效模型，无需切换")
        return model

    async def _preview_op(self, caller: Caller, op_id: str, target: Any) -> dict[str, Any]:
        """流程照 ``Switch._preview_op``，只换两处数据来源：持仓数按引擎持仓的来源数；没有内核自己的订单。"""
        deps = self._deps
        session_id = self._need_session(caller)
        model = self._target_of(target)
        admission = await admit(deps, caller, op_id=op_id, op_type=OperationType.SWITCH, allowed_key="switch",
                                scope=model.value, params={"target": model.value})
        if not admission.is_new:
            return jsonable_result(admission.record.result or {})
        now = deps.clock.now_ms()
        expires = now + int(deps.config_get("switch_preview_ttl_s")) * 1000
        try:
            await deps.modelstate.acquire_op_lock(OpLock.SWITCH_PREVIEW, owner=f"session:{session_id}",
                                                  expires_ms=expires)
        except OpLockConflict as exc:
            await finish_op(deps, op_id, OperationStatus.REJECTED, {"message": str(exc)})
            raise not_allowed(str(exc)) from None
        self._preview = _Preview(op_id, session_id, model, expires)
        state = deps.modelstate.current()
        counts = {owner.value: 0 for owner in (Ownership.STRATEGY, Ownership.TAKEOVER, Ownership.AI, Ownership.NONE)}
        notes = list(ENGINE_PREVIEW_NOTES)
        if not await self._count_engine_positions(counts):
            notes.append("读不到引擎账本，持仓数未知")
        result = {
            "target": model.value, "model_version": state.version,
            "current": {"active_model": state.active_model.value, "gate": state.gate.value,
                        "suppressions": sorted(s.value for s in state.suppressions),
                        "op_locks": sorted(lock.value for lock in state.op_locks)},
            "counts_by_ownership": counts, "open_orders": [], "expires_ms": expires, "notes": notes}
        result = jsonable_result(result)
        await finish_op(deps, op_id, OperationStatus.SUCCEEDED, result)
        return result

    async def _count_engine_positions(self, counts: dict[str, int]) -> bool:
        """把引擎持仓按来源数进 ``counts``（策略开仓记在 strategy，接管记在 takeover）。读不到账本返回假，四项保持 0。"""
        engine = self._deps.engine
        try:
            if not (await engine.snapshot()).available:
                return False
            for record, _ in await engine.positions():
                counts[record.ownership.value] = counts.get(record.ownership.value, 0) + 1
        except Exception:
            log.exception("切换预览：读引擎持仓出错，按读不到处理")
            for key in counts:
                counts[key] = 0
            return False
        return True

    async def _unsettled(self) -> list[str]:
        return []

    def _payload_of(self, record: OperationRecord) -> dict[str, Any]:
        if isinstance(record.result, dict) and "status" in record.result:
            return jsonable_result(record.result)
        state = self._deps.modelstate.current()  # 还在进行中：生效模型还是旧的；闸写现值（后台任务可能还没走到关闸）
        return {"status": "running", "active_model": state.active_model.value, "gate": state.gate.value,
                "detail": ENGINE_RUNNING_DETAIL}

    async def _commit(self, caller: Caller, op_id: str, target: Model, old: Model, mode: str, per_position: Any,
                      expected_version: int | None) -> tuple[OperationRecord, dict[str, Any]]:
        """外壳：起后台任务做切换。``keep`` 最多同步等一小会儿（没做完先答进行中）；先平后切本来就在后台，一直等到做完。"""
        deps = self._deps
        tasks = deps.engine_tasks
        tasks.spawn(op_id, self._commit_engine(caller, op_id, target, old, mode, per_position, expected_version))
        if mode == "keep":
            await tasks.settle(op_id)
        else:
            await tasks.wait(op_id)
        record = await deps.operations.get(op_id)
        return record, self._payload_of(record)

    async def _commit_engine(self, caller: Caller, op_id: str, target: Model, old: Model, mode: str,
                             per_position: Any, expected_version: int | None) -> None:
        """做事的协程。只兜 ``Exception``（出错就把操作记为失败；本任务拿到了「切换中」锁才放锁）；被取消时什么都不记，
        操作留在进行中，下次启动按回执收尾。"""
        deps = self._deps
        engine = deps.engine
        locked = False  # 本任务是不是拿着「切换中」锁：没拿到的任务不放锁（锁可能是另一个确认的）
        try:
            # 切换不是应急操作：引擎不在时不拿「切换中」锁白等 60 秒
            link, why = await engine.link()
            if link != "ok":
                await self._fail_unlocked(op_id, old, f"引擎不可达（{why}），切换指令送不到", per_position)
                return
            try:
                await deps.modelstate.acquire_op_lock(OpLock.SWITCHING, owner=op_id, expected_version=expected_version)
            except (OpLockConflict, StaleVersion) as exc:
                await self._fail_unlocked(op_id, old, str(exc), per_position)
                return
            locked = True
            await deps.modelstate.set_gate(Gate.STOPPED, reason=f"模型切换（操作 {op_id}）：先停旧模型")
            if not await engine.writer.write_now():
                await self._fail(op_id, old, "设置文件写不进去，切换取消，留在旧模型的已停止", per_position)
                return
            # 引擎发现有一轮在跑时会把这条指令留到下一次轮询，回执可能晚几秒到十几秒
            outcome = await run_engine_command(deps, op_id=op_id, kind="switch_model", operator=caller.operator,
                                               model=target.value)
            if outcome.status is OperationStatus.SUCCEEDED:
                try:
                    await deps.modelstate.set_active_model(
                        target, expected_version=deps.modelstate.current().version, operator=caller.operator,
                        op_id=op_id, mode=MODE_LABEL[mode])
                except (OpLockConflict, StaleVersion) as exc:
                    await self._fail(op_id, old, f"{exc}；引擎已经切到 {target.value}，内核仍是 {old.value}："
                                                 f"请在网页上再切一次到 {target.value}", per_position)
                    return
                self._preview = None
                locked = False  # set_active_model 在同一个事务里把锁解了
                wrote = bool(await engine.writer.write_now())
                payload = {"status": "succeeded", "active_model": target.value, "gate": "stopped",
                           "detail": f"生效模型已由 {old.value} 切换为 {target.value}（{MODE_LABEL[mode]}）；"
                                     f"开仓闸已停止，需要手动启动",
                           "engine": outcome.result, "settings_written": wrote}
                await finish_op(deps, op_id, OperationStatus.SUCCEEDED, payload, per_position=per_position)
            elif outcome.status is OperationStatus.UNKNOWN:
                await self._release_locks()
                locked = False
                # 只有「等到时限没有回执」才说没收到回执（P4 §4.10）；写出指令之后的内部错误照实说出错
                reason = (f"没有收到引擎回执，引擎的模型可能已经变了。{ENGINE_MODEL_HINT}"
                          if outcome.ack_wait == "timeout"
                          else f"{outcome.result['message']}。引擎的模型可能已经变了：{ENGINE_MODEL_HINT}")
                payload = {"status": "unknown", "active_model": old.value, "gate": "stopped", "reason": reason,
                           "engine": outcome.result}
                await finish_op(deps, op_id, OperationStatus.UNKNOWN, payload, per_position=per_position)
            else:
                await self._fail(op_id, old, outcome.result["message"], per_position)
        except Exception as exc:
            log.exception("引擎模式的模型切换 %s 出现内部错误", op_id)
            if locked:
                with contextlib.suppress(Exception):
                    await self._release_locks()
            with contextlib.suppress(Exception):
                state = deps.modelstate.current()  # 出错的位置不定：生效模型、闸照实写现值
                await finish_op(deps, op_id, OperationStatus.FAILED,
                                {"status": "failed", "active_model": state.active_model.value,
                                 "gate": state.gate.value,
                                 "reason": f"内部错误（{type(exc).__name__}），详情见内核日志"})

    async def _fail_unlocked(self, op_id: str, old: Model, why: str, per_position: Any = None) -> None:
        """本任务没有拿到「切换中」锁时记失败。不调 ``_fail``：它不带属主放锁，会把另一个确认拿着的「切换中」锁放掉。

        「切换中」锁被拿着（同一次预览的另一个确认先拿到了）：只把本操作记失败，锁、预览、闸都不动，免得打扰那一次切换。
        没有别的切换在进行：和 ``_fail`` 一样收场（预览作废、闸停下、留在旧模型），只是不去放「切换中」锁。"""
        deps = self._deps
        state = deps.modelstate.current()
        if OpLock.SWITCHING in state.op_locks:
            payload = {"status": "failed", "active_model": state.active_model.value, "gate": state.gate.value,
                       "reason": f"{why}；另一个切换操作正在进行，这次确认没有执行"}
        else:
            with contextlib.suppress(OpLockConflict):
                await deps.modelstate.release_op_lock(OpLock.SWITCH_PREVIEW)
            self._preview = None
            if deps.modelstate.current().gate is not Gate.STOPPED:
                await deps.modelstate.set_gate(Gate.STOPPED, reason=f"切换失败（操作 {op_id}）")
            payload = {"status": "failed", "active_model": old.value, "gate": "stopped",
                       "reason": f"{why}，留在旧模型的已停止"}
        await finish_op(deps, op_id, OperationStatus.FAILED, payload, per_position=per_position)


# X1 §3.8：应急平仓通道在运行时，切换的预览、确认被拒绝（取消不拦：要能放掉预览锁）
RESCUE_SWITCH_REFUSAL = "应急平仓通道正在运行，不能切换模型"
