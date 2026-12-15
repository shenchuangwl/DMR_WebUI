"""第二阶段 S2-T-80（约定 K-10）：``POST /engine/open_holds/clear``——暂停表的人工解除接口。

投资人 403；会话没席位 409；会话没刚校验口令 403；本机令牌通过；币种不合格 422；写出的指令 ``kind=clear_open_hold``；
回执 ok / refused / 没回执三种答复；审计一条；被拒的不写指令、不写审计；缺省模式 404（没席位的会话也是 404，不是 409）。
K 层修复第 1 轮 K-S-8：写指令出 ``OSError`` 时先查指令目录再定答复（已写出 → 照常等回执；没写出 → failed；不知道 → no_ack + 说明）。
引擎一侧是 ``bridge_kit`` 的假账本和假引擎（读指令、写回执）；不联网。
"""
from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.unit.bridge import bridge_kit
from tests.unit.bridge.bridge_kit import T0, FakeEngine, make_engine, read_json
from dmr_kernel.api import routes_engine
from dmr_kernel.api.auth import ScryptParams
from dmr_kernel.core.clock import ManualClock
from dmr_kernel.core.scheduler import build_kernel
from dmr_kernel.ledger import repo_audit
from dmr_kernel.settings import load_settings
from tests.support.fake_adapter import FakeAdapter
from tests.unit.listsync.listsync_world import make_instrument

NOW = T0 + 60_000
FAST = ScryptParams(n=2**4, r=1, p=1)
PASSWORD = "correct-horse-battery"
CAPS = json.dumps(["s2_guard", "open_holds", "clear_open_hold"])
HOLDS = json.dumps({"EUL/USDT": {"since_ms": T0, "items": [
    {"reason": "qty_mismatch", "since_ms": T0, "detail": "side=long", "cid": None, "sent_ms": None, "ref_ids": [],
     "filled": False, "clean_cycles": 0, "checks": 0},
    {"reason": "foreign_order", "since_ms": T0 + 1, "detail": "id=55", "cid": None, "sent_ms": None, "ref_ids": [],
     "filled": False, "clean_cycles": 0, "checks": 0}]}})
CLEARED = {"status": "ok", "per_position": [{"symbol": "EULUSDT", "side": None, "result": "cleared",
                                             "reason": "qty_mismatch,foreign_order", "order_id": None,
                                             "remaining_amount": None}]}


class World:
    def __init__(self, kernel, client: httpx.AsyncClient, tmp_path: Path, clock: ManualClock) -> None:
        self.kernel, self.client, self.clock = kernel, client, clock
        self.bridge = tmp_path / "bridge"
        self.cli_headers = {"Authorization": f"Bearer {kernel.app.state.ctx.local_token}"}

    async def account(self, name: str, role: str) -> dict[str, str]:
        await self.kernel.app.state.services.auth.create_operator(name, PASSWORD, role=role)
        response = await self.client.post("/auth/login", json={"username": name, "password": PASSWORD})
        assert response.status_code == 200, response.text
        return {"Authorization": f"Bearer {response.json()['token']}"}

    async def seat(self, headers: dict[str, str]) -> None:
        assert (await self.client.post("/seat/acquire", headers=headers)).status_code == 200

    async def reauth(self, headers: dict[str, str]) -> None:
        assert (await self.client.post("/auth/reauth", json={"password": PASSWORD}, headers=headers)).status_code == 200

    async def clear(self, headers: dict[str, str], symbol: str = "EULUSDT", op_id: str = "clear-1") -> httpx.Response:
        return await self.client.post("/engine/open_holds/clear", json={"op_id": op_id, "symbol": symbol},
                                      headers=headers)

    def commands(self) -> list[dict]:
        found = []
        for directory in (self.bridge / "control" / "commands", self.bridge / "control" / "commands" / "done"):
            if directory.is_dir():
                found += [read_json(directory / name) for name in sorted(os.listdir(directory))
                          if name.endswith(".json")]
        return found

    async def audits(self) -> list:
        return await self.kernel.ledger.read(repo_audit.recent, action="engine.clear_open_hold")


@asynccontextmanager
async def engine_app(tmp_path: Path, monkeypatch, *, script: dict | None = None):
    monkeypatch.setattr(bridge_kit, "_KINDS", (*bridge_kit._KINDS, "clear_open_hold"))   # 第二阶段的引擎认识这个指令
    clock = ManualClock(NOW)
    engine = make_engine(tmp_path / "bridge", heartbeat_ms=NOW)
    engine.set_state("capabilities", CAPS, updated_ms=T0 + 1)
    engine.set_state("open_holds", HOLDS, updated_ms=T0 + 1)
    adapter = FakeAdapter()
    adapter.set_read("load_instruments", [make_instrument("EULUSDT")])
    settings = load_settings({"DMR_ENV": "engine", "DMR_VAR_DIR": str(tmp_path / "var"),
                              "DMR_BACKUP_DIR": str(tmp_path / "backup"), "DMR_BRIDGE_DIR": str(tmp_path / "bridge")},
                             webui_root=tmp_path / "webui")
    kernel = build_kernel(settings, clock=clock, adapter=adapter)
    try:
        await kernel.start(serve_http=False, run_jobs=False)
        kernel.app.state.services.auth._params = FAST
        async with kernel.app.router.lifespan_context(kernel.app):
            transport = httpx.ASGITransport(app=kernel.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://kernel.test/api/v1") as client:
                fake = FakeEngine(tmp_path / "bridge", now_ms=clock.now_ms, script=script or {})
                async with fake:
                    yield World(kernel, client, tmp_path, clock), fake
    finally:
        await kernel.stop()
        engine.close()


async def test_investor_is_forbidden_and_nothing_is_written(tmp_path, monkeypatch):
    async with engine_app(tmp_path, monkeypatch) as (world, fake):
        investor = await world.account("inv1", "investor")
        await world.seat(investor)
        await world.reauth(investor)
        response = await world.clear(investor)
        assert response.status_code == 403 and response.json()["code"] == "forbidden"
        assert response.json()["message"].startswith("只有项目总开发师能解除暂停；当前账号 inv1 的角色是投资人")
        assert world.commands() == [] and await world.audits() == []


async def test_a_session_without_the_seat_gets_409_and_without_reauth_gets_403(tmp_path, monkeypatch):
    async with engine_app(tmp_path, monkeypatch) as (world, fake):
        developer = await world.account("dev1", "developer")
        response = await world.clear(developer)
        assert response.status_code == 409 and response.json()["code"] == "seat_required"
        await world.seat(developer)
        response = await world.clear(developer)
        assert response.status_code == 403 and response.json()["code"] == "reauth_required"
        assert world.commands() == [] and await world.audits() == []


@pytest.mark.parametrize("symbol", ["EUL", "EUL-USDT", "", "EULUSDC"])
async def test_a_bad_symbol_is_422(tmp_path, monkeypatch, symbol):
    async with engine_app(tmp_path, monkeypatch) as (world, fake):
        response = await world.clear(world.cli_headers, symbol=symbol)
        assert response.status_code == 422 and response.json()["code"] == "invalid"
        assert world.commands() == []


async def test_bad_bodies_and_op_ids_are_422(tmp_path, monkeypatch):
    async with engine_app(tmp_path, monkeypatch) as (world, fake):
        for body in ({"symbol": "EULUSDT"}, {"op_id": "x"}, {"op_id": 5, "symbol": "EULUSDT"}, ["x"]):
            response = await world.client.post("/engine/open_holds/clear", json=body, headers=world.cli_headers)
            assert response.status_code == 422, body
        response = await world.clear(world.cli_headers, op_id="bad op id!")
        assert response.status_code == 422 and world.commands() == []


async def test_the_local_token_clears_and_the_answer_lists_the_cleared_reasons(tmp_path, monkeypatch):
    async with engine_app(tmp_path, monkeypatch, script={"clear_open_hold": CLEARED}) as (world, fake):
        response = await world.clear(world.cli_headers, symbol=" eulusdt ")
        assert response.status_code == 200, response.text
        assert response.json() == {"op_id": "clear-1", "symbol": "EULUSDT", "status": "ok", "reason": None,
                                   "cleared": {"reasons": ["qty_mismatch", "foreign_order"]}}
        commands = world.commands()
        assert len(commands) == 1
        command = commands[0]
        assert (command["kind"], command["symbol"], command["op_id"], command["operator"]) == (
            "clear_open_hold", "EULUSDT", "clear-1", "cli")
        audits = await world.audits()
        assert len(audits) == 1
        audit = audits[0]
        assert (audit.operator, audit.target) == ("cli", "EULUSDT")
        assert audit.before["hold"]["reasons"] == ["qty_mismatch", "foreign_order"]
        assert audit.after == {"status": "ok", "reason": None, "op_id": "clear-1"}


async def test_a_developer_session_with_seat_and_reauth_can_clear(tmp_path, monkeypatch):
    async with engine_app(tmp_path, monkeypatch, script={"clear_open_hold": CLEARED}) as (world, fake):
        developer = await world.account("dev1", "developer")
        await world.seat(developer)
        await world.reauth(developer)
        response = await world.clear(developer, op_id="dev-clear")
        assert response.status_code == 200 and response.json()["status"] == "ok"
        assert world.commands()[0]["operator"] == "dev1"


async def test_a_refusal_from_the_engine_is_passed_through(tmp_path, monkeypatch):
    script = {"clear_open_hold": {"status": "refused", "reason": "no_open_hold"}}
    async with engine_app(tmp_path, monkeypatch, script=script) as (world, fake):
        response = await world.clear(world.cli_headers, symbol="ZKUSDT")
        assert response.json() == {"op_id": "clear-1", "symbol": "ZKUSDT", "status": "refused",
                                   "reason": "no_open_hold", "cleared": None}
        audits = await world.audits()
        assert len(audits) == 1 and audits[0].before == {"hold": None}           # 暂停表里没有这个币：照样发了指令
        assert audits[0].after["status"] == "refused"


async def test_no_ack_is_reported_and_a_repeat_does_not_rewrite_the_command(tmp_path, monkeypatch):
    monkeypatch.setattr(routes_engine, "CLEAR_HOLD_ACK_WAIT_S", 0.3)
    async with engine_app(tmp_path, monkeypatch, script={"clear_open_hold": {"silent": True}}) as (world, fake):
        response = await world.clear(world.cli_headers)
        assert response.json() == {"op_id": "clear-1", "symbol": "EULUSDT", "status": "no_ack", "reason": None,
                                   "cleared": None}
        again = await world.clear(world.cli_headers)
        assert again.json()["status"] == "no_ack" and len(world.commands()) == 1   # 同一个操作号不重写指令
        assert len(await world.audits()) == 2


async def test_a_write_error_after_the_command_was_written_still_waits_for_the_ack(tmp_path, monkeypatch):
    """K 层修复第 1 轮 K-S-8：指令文件已经改名写好、之后才出 ``OSError``——查到指令已在目录里，照常等回执、照实答复。"""
    async with engine_app(tmp_path, monkeypatch, script={"clear_open_hold": CLEARED}) as (world, fake):
        commands = world.kernel.app.state.engine.commands
        real = commands.send

        async def send_then_fail(**kwargs: Any):
            await real(**kwargs)
            raise OSError("关目录句柄时出错")

        monkeypatch.setattr(commands, "send", send_then_fail)
        response = await world.clear(world.cli_headers)
        assert response.json() == {"op_id": "clear-1", "symbol": "EULUSDT", "status": "ok", "reason": None,
                                   "cleared": {"reasons": ["qty_mismatch", "foreign_order"]}}
        assert len(world.commands()) == 1
        audits = await world.audits()
        assert len(audits) == 1 and audits[0].after == {"status": "ok", "reason": None, "op_id": "clear-1"}


async def test_a_write_error_with_nothing_written_is_failed(tmp_path, monkeypatch):
    """K-S-8：确实没写出（目录里没有、也没有回执）→ ``failed`` / ``command_write_failed``，审计照写。"""
    async with engine_app(tmp_path, monkeypatch, script={"clear_open_hold": CLEARED}) as (world, fake):
        commands = world.kernel.app.state.engine.commands

        async def fail(**kwargs: Any):
            raise OSError("磁盘满")

        monkeypatch.setattr(commands, "send", fail)
        response = await world.clear(world.cli_headers)
        assert response.json() == {"op_id": "clear-1", "symbol": "EULUSDT", "status": "failed",
                                   "reason": "command_write_failed", "cleared": None}
        assert world.commands() == []
        audits = await world.audits()
        assert len(audits) == 1 and audits[0].after["status"] == "failed"


async def test_a_write_error_that_may_have_been_written_says_so(tmp_path, monkeypatch):
    """K-S-8：写出了却等不到回执，或者查指令目录又出错 → ``no_ack``，reason 是「可能已经写出……」那句（不答 failed）。"""
    monkeypatch.setattr(routes_engine, "CLEAR_HOLD_ACK_WAIT_S", 0.3)
    async with engine_app(tmp_path, monkeypatch, script={"clear_open_hold": {"silent": True}}) as (world, fake):
        commands = world.kernel.app.state.engine.commands
        real = commands.send

        async def send_then_fail(**kwargs: Any):
            await real(**kwargs)
            raise OSError("关目录句柄时出错")

        monkeypatch.setattr(commands, "send", send_then_fail)
        response = await world.clear(world.cli_headers)
        assert response.json() == {"op_id": "clear-1", "symbol": "EULUSDT", "status": "no_ack",
                                   "reason": routes_engine.COMMAND_MAYBE_WRITTEN, "cleared": None}
        assert len(world.commands()) == 1

        async def unknown(engine: Any, op_id: str):
            return "", None                                              # 查的时候又出错：不知道

        async def fail(**kwargs: Any):
            raise OSError("磁盘满")

        monkeypatch.setattr(routes_engine, "_command_already_written", unknown)
        monkeypatch.setattr(commands, "send", fail)
        response = await world.clear(world.cli_headers, op_id="clear-2")
        assert response.json()["status"] == "no_ack"
        assert response.json()["reason"] == routes_engine.COMMAND_MAYBE_WRITTEN
        assert "可能已经写出" in routes_engine.COMMAND_MAYBE_WRITTEN and "暂停表" in routes_engine.COMMAND_MAYBE_WRITTEN


def test_default_mode_answers_like_an_unknown_path_even_without_a_seat(kit):
    sess = kit.login()                                                           # 没有申请席位
    unknown = kit.request("POST", "/no/such/endpoint", token=sess.token, json={})
    for body in ({"op_id": "x-1", "symbol": "EULUSDT"}, {"bad": True}, None):
        response = kit.request("POST", "/engine/open_holds/clear", token=sess.token, json=body)
        assert response.status_code == 404 and response.content == unknown.content, body
    cli = kit.cli()
    response = kit.request("POST", "/engine/open_holds/clear", token=cli.token, json={"op_id": "x", "symbol": "A"})
    assert response.status_code == 404
    assert kit.request("POST", "/engine/open_holds/clear", json={}).status_code == 401      # 没有令牌：先鉴权
