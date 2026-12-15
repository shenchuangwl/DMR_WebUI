"""引擎模式的角色（控制接口一层）：改设置、真实模式确认、``/state`` 给页面的角色信息、建账号、操作入口带角色。

装配是真的（``build_kernel(引擎模式的设置)`` 造出的应用），请求经进程内的 ASGI 传输（不开端口）。引擎一侧是 ``tmp_path`` 里的
假账本和指向文件；时钟是 ``ManualClock``。账号的口令哈希用最小的 scrypt 参数（免得每次登录花 0.3 秒）。

- 两种角色：``developer``（项目总开发师）、``investor``（投资人）；旧账号 ``admin`` 按投资人；本机令牌算项目总开发师。
- 设置：清单一（单笔金额、投入资金）两种角色都能改；清单二和其余引擎模式使用的键只有项目总开发师能改；
  引擎模式不使用的键任何人都不能改。
- 真实模式确认 ``engine_live_confirm`` 改成「是」：只能是登录会话并且口令刚校验过；本机令牌任何时候都不行。
  「改成是」按 ``configdefs.validate_value`` 的换算结果判，``"true"``、``1``、``"yes"`` 这些写法都算。这条规则不看引擎的模式。
- 被角色、口令挡下的请求不登记操作、不留审计、不改值。
"""
from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Any

import httpx
import pytest

from dmr_kernel.api import routes_config
from dmr_kernel.api.auth import ScryptParams
from dmr_kernel.bridge import views as engine_views
from dmr_kernel.core import configdefs
from dmr_kernel.core.clock import ManualClock
from dmr_kernel.core.modelstate import OPERATION_KEYS
from dmr_kernel.core.scheduler import EngineKernel, build_kernel
from dmr_kernel.core.types import Gate
from dmr_kernel.ledger import repo_audit, repo_auth, repo_config
from dmr_kernel.settings import load_settings
from tests.support.fake_adapter import FakeAdapter
from tests.unit.bridge.bridge_kit import T0, EngineLedgerKit, make_engine, read_json
from tests.unit.listsync.listsync_world import make_instrument

NOW = T0 + 60_000
FAST = ScryptParams(n=2**4, r=1, p=1)
PASSWORD = "correct-horse-battery"
SYMBOLS = ("EULUSDT", "ZKUSDT", "TIAUSDT")
LIVE_KEY = "engine_live_confirm"
LIVE_LABEL = configdefs.DEFINITIONS[LIVE_KEY].label
LIST_ONE = ("trade_notional_usdt", "engine_capital_usdt",             # 清单一：两种角色都能改
            "trade_notional_by_symbol")                                # 第二阶段 §2.7（OD-15）
NEW_KEYS = ("engine_capital_usdt", "engine_leverage_cap", "trade_notional_max_usdt", LIVE_KEY, "engine_long_program")
USED = [key for key, defn in configdefs.DEFINITIONS.items() if defn.engine_used]
UNUSED = [key for key, defn in configdefs.DEFINITIONS.items() if not defn.engine_used]
LIST_TWO = [key for key in USED if key not in LIST_ONE]                # 清单二和其余引擎模式使用的键
DEVELOPER_ONLY = ("start", "switch", "switch_confirm", "switch_cancel")
ROLE_REFUSED = {"allowed": False, "reason": "需要项目总开发师账号", "needs_live_read": False, "note": ""}
TOKEN_REFUSAL = "真实模式确认只能由项目总开发师登录后在网页上操作"
NEED_ROLE = "引擎模式下创建账号必须指定角色：developer（项目总开发师）或 investor（投资人）"
LEGACY_HINT = "（这是旧账号，请用 create-operator --role 重建）"
TRUE_SPELLINGS = [True, "true", "TRUE", "1", 1, "yes", "on"]           # validate_value 都换算成真的写法（§13 N2）
FALSE_SPELLINGS = [False, "false", "FALSE", "0", 0, "no", "off"]
ENGINE_STATES = ("dry", "live", "missing")                             # 引擎是演练、是真实、读不到引擎


def role_refusal(key: str, operator: str, stored: str) -> str:
    """改设置被角色挡下时的文字。"""
    tail = "" if stored in ("developer", "investor") else LEGACY_HINT
    return f"{configdefs.DEFINITIONS[key].label} 只有项目总开发师能改；当前账号 {operator} 的角色是投资人（{stored}）{tail}"


# ---------------------------------------------------------------- 引擎模式的应用和账号


class Sess:
    """一个带着令牌的调用方：登录会话，或本机令牌。"""

    def __init__(self, world: "World", name: str, token: str, role: str | None) -> None:
        self.world, self.name, self.token, self.role = world, name, token, role
        self._ops = 0

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    async def get(self, path: str) -> httpx.Response:
        return await self.world.client.get(path, headers=self.headers)

    async def post(self, path: str, json: Any = None) -> httpx.Response:
        return await self.world.client.post(path, json=json, headers=self.headers)

    async def put(self, key: str, value: Any, op_id: str | None = None) -> httpx.Response:
        """``PUT /config/<键>``；不给操作号就每次用一个新的。"""
        if op_id is None:
            self._ops += 1
            op_id = f"{self.name}-{self._ops}"
        self.last_op_id = op_id
        return await self.world.client.put(f"/config/{key}", json={"op_id": op_id, "value": value},
                                           headers=self.headers)

    async def state(self) -> dict:
        response = await self.get("/state")
        assert response.status_code == 200, response.text
        return response.json()


class World:
    def __init__(self, kernel: EngineKernel, client: httpx.AsyncClient, engine: EngineLedgerKit | None,
                 clock: ManualClock, tmp_path: Path) -> None:
        self.kernel, self.client, self.engine, self.clock = kernel, client, engine, clock
        self.bridge = tmp_path / "bridge"
        self.cli = Sess(self, "cli", kernel.app.state.ctx.local_token, "developer")
        self.holder: Sess | None = None

    async def account(self, name: str, role: str) -> Sess:
        """直接往账本里建一个这种角色的账号（所以也建得出旧的 ``admin``），登录，返回会话。还没有席位。"""
        auth = self.kernel.app.state.services.auth
        await auth.create_operator(name, PASSWORD, role=role)
        response = await self.client.post("/auth/login", json={"username": name, "password": PASSWORD})
        assert response.status_code == 200, response.text
        return Sess(self, name, response.json()["token"], role)

    async def seat(self, sess: Sess) -> Sess:
        """把席位交给这个会话（前一个持有者先释放）。"""
        if self.holder is not None and self.holder is not sess:
            assert (await self.holder.post("/seat/release")).status_code == 200
        response = await sess.post("/seat/acquire")
        assert response.status_code == 200, response.text
        self.holder = sess
        return sess

    async def seated(self, name: str, role: str) -> Sess:
        return await self.seat(await self.account(name, role))

    async def reauth(self, sess: Sess) -> None:
        response = await sess.post("/auth/reauth", {"password": PASSWORD})
        assert response.status_code == 200, response.text

    # ---- 看结果

    def settings_file(self) -> dict:
        return read_json(self.bridge / "control" / "settings.json")

    async def written(self) -> dict:
        """等事件送完、把设置文件重写一遍，再读它。"""
        await self.kernel.bus.drain(5.0)
        await self.kernel.engine.writer.write_now()
        return self.settings_file()

    async def stored(self, key: str) -> Any:
        """账本里这一项现在存的值（不经配置服务的内存）。"""
        return {row.key: row.value for row in await self.kernel.ledger.read(repo_config.load_all)}[key]

    async def audits(self, action: str = "config.set") -> list:
        return list(reversed(await self.kernel.ledger.read(repo_audit.recent, action=action, limit=200)))

    def operation_rows(self) -> int:
        with closing(sqlite3.connect(f"file:{self.kernel.ledger.path}?mode=ro", uri=True, isolation_level=None,
                                     timeout=5)) as conn:
            return conn.execute('SELECT COUNT(*) FROM "operation"').fetchone()[0]

    async def live_confirm(self) -> tuple:
        """真实模式确认在三个地方的值：配置服务、账本、写给引擎的设置文件。"""
        return (self.kernel.config.get(LIVE_KEY), await self.stored(LIVE_KEY), (await self.written())["live_confirm"])

    def tick(self, ms: int = 1000) -> None:
        self.clock.advance(ms)
        if self.engine is not None:
            self.engine.heartbeat(self.clock.now_ms())


@asynccontextmanager
async def engine_app(tmp_path: Path, clock: ManualClock, *, engine_state: str = "dry"):
    """引擎模式的应用。``engine_state``：``dry`` 演练引擎、``live`` 真实引擎、``missing`` 读不到引擎（没有指向文件）。"""
    engine = None
    if engine_state != "missing":
        engine = make_engine(tmp_path / "bridge", mode=engine_state, heartbeat_ms=NOW)
    adapter = FakeAdapter()
    adapter.set_read("load_instruments", [make_instrument(symbol) for symbol in SYMBOLS])
    settings = load_settings({"DMR_ENV": "engine", "DMR_VAR_DIR": str(tmp_path / "var"),
                              "DMR_BACKUP_DIR": str(tmp_path / "backup"), "DMR_BRIDGE_DIR": str(tmp_path / "bridge")},
                             webui_root=tmp_path / "webui")
    kernel = build_kernel(settings, clock=clock, adapter=adapter)
    try:
        await kernel.start(serve_http=False, run_jobs=False)
        kernel.app.state.services.auth._params = FAST               # 只影响这里新建账号的口令哈希
        async with kernel.app.router.lifespan_context(kernel.app):
            transport = httpx.ASGITransport(app=kernel.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://kernel.test/api/v1") as client:
                world = World(kernel, client, engine, clock, tmp_path)
                state = await world.cli.state()
                expected = {"dry": ("ok", "dry"), "live": ("ok", "live"), "missing": ("missing", None)}[engine_state]
                assert (state["engine"]["link"], state["engine"]["mode"]) == expected      # 假状态确实是所要的那种
                yield world
    finally:
        await kernel.stop()
        if engine is not None:
            engine.close()


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock(NOW)


def body_of(response: httpx.Response, status: int, code: str) -> dict:
    body = response.json()
    assert (response.status_code, body.get("code")) == (status, code), response.text
    return body


# ====================================================================== 清单：哪些键归哪一类


def test_the_three_groups_of_keys_are_what_the_plan_says():
    assert len(USED) == 31 and len(UNUSED) == 51 and len(LIST_TWO) == 28
    assert [key for key, defn in configdefs.DEFINITIONS.items()
            if defn.engine_used and "investor" in defn.editable_by] == list(LIST_ONE)
    assert all(configdefs.DEFINITIONS[key].editable_by == ("developer",) for key in LIST_TWO)
    assert set(NEW_KEYS) <= set(USED) and LIVE_KEY in LIST_TWO


# ====================================================================== /state：me 和 allowed


def test_engine_role_overrides_only_touches_the_four_developer_only_keys():
    assert engine_views.engine_role_overrides("developer") == {}
    for role in ("investor", "admin", None, "", "Developer", " developer", 7):
        overrides = engine_views.engine_role_overrides(role)
        assert list(overrides) == list(DEVELOPER_ONLY)
        assert all(item == ROLE_REFUSED for item in overrides.values())
    first, second = engine_views.engine_role_overrides("investor"), engine_views.engine_role_overrides("investor")
    assert first == second and first is not second and first["start"] is not second["start"]    # 每次是新的字典
    assert "engine_role_overrides" in engine_views.__all__


async def test_state_tells_the_page_who_is_asking_and_greys_out_start_and_switch_for_investors(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        token_state = await world.cli.state()
        assert list(token_state["me"]) == ["operator", "principal", "reauth_valid_until_ms", "role", "role_label",
                                           "role_stored"]
        assert token_state["me"] == {"operator": "cli", "principal": "cli", "reauth_valid_until_ms": None,
                                     "role": "developer", "role_label": "项目总开发师", "role_stored": "developer"}
        assert list(token_state["allowed"]) == list(OPERATION_KEYS)
        assert token_state["allowed"]["start"]["allowed"] is True       # 闸是已停止：项目总开发师可以启动
        assert token_state["allowed"]["switch"]["allowed"] is True

        developer = await world.account("dev1", "developer")
        investor = await world.account("inv1", "investor")
        legacy = await world.account("old1", "admin")

        developer_state = await developer.state()
        assert developer_state["me"] == {"operator": "dev1", "principal": "session", "reauth_valid_until_ms": None,
                                         "role": "developer", "role_label": "项目总开发师",
                                         "role_stored": "developer"}
        assert developer_state["allowed"] == token_state["allowed"]     # 项目总开发师：允许表不按角色覆盖

        for sess, stored in ((investor, "investor"), (legacy, "admin")):
            state = await sess.state()
            assert state["me"] == {"operator": sess.name, "principal": "session", "reauth_valid_until_ms": None,
                                   "role": "investor", "role_label": "投资人", "role_stored": stored}
            assert list(state["allowed"]) == list(OPERATION_KEYS)
            for key in DEVELOPER_ONLY:
                assert state["allowed"][key] == ROLE_REFUSED
            for key in OPERATION_KEYS:                                   # 其余十项和项目总开发师看到的一样
                if key not in DEVELOPER_ONLY:
                    assert state["allowed"][key] == developer_state["allowed"][key], key
            assert state["allowed"]["close_all"]["allowed"] is True and state["allowed"]["close_one"]["allowed"] is True
            assert list(state) == list(token_state)                     # 顶层 21 个键不变

        await world.reauth(developer)                                    # 口令校验过之后，有效期照常给出
        assert (await developer.state())["me"]["reauth_valid_until_ms"] == clock.now_ms() + 300_000


async def test_auth_me_is_unchanged(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        investor = await world.account("inv1", "investor")
        response = await investor.get("/auth/me")
        assert response.status_code == 200
        assert list(response.json()) == ["operator", "session_id", "principal", "reauth_valid_until_ms", "seat"]


# ====================================================================== PUT /config：三类键 × 角色


async def test_a_developer_session_and_the_local_token_may_change_every_key_the_engine_uses(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        developer = await world.seated("dev1", "developer")
        items = {item["key"]: item for item in (await developer.get("/config")).json()["items"]}
        assert sorted(key for key, item in items.items() if item["engine_used"]) == sorted(USED)

        for who in (developer, world.cli):
            for key in USED:                                             # 原值再写一遍：准入通过，值不变
                response = await who.put(key, items[key]["value"])
                assert response.status_code == 200, (who.name, key, response.text)
                assert response.json()["key"] == key

        changed = await developer.put("max_symbols", 5)                  # 清单二里真的改一项
        assert changed.status_code == 200 and changed.json()["new"] == 5
        by_token = await world.cli.put("engine_leverage_cap", "3")       # 本机令牌改清单二：不要口令、不占席位
        assert by_token.status_code == 200 and by_token.json()["new"] == "3"
        assert [(row.operator, row.target) for row in await world.audits()] == [
            ("dev1", "max_symbols"), ("cli", "engine_leverage_cap")]
        written = await world.written()
        assert written["max_symbols"] == 5 and written["leverage_cap"] == 3.0


@pytest.mark.parametrize("name, role", [("inv1", "investor"), ("old1", "admin")])
async def test_an_investor_may_change_list_one_and_nothing_else(tmp_path, clock, name, role, caplog):
    async with engine_app(tmp_path, clock) as world:
        investor = await world.seated(name, role)
        items = {item["key"]: item for item in (await investor.get("/config")).json()["items"]}
        before = {key: world.kernel.config.get(key) for key in USED}

        with caplog.at_level(logging.WARNING, logger=routes_config.__name__):
            for key in LIST_TWO:
                response = await investor.put(key, items[key]["value"])
                body = body_of(response, 403, "forbidden")
                assert body == {"code": "forbidden", "message": role_refusal(key, name, role),
                                "required_role": "developer", "role": "investor", "key": key}, key
        refused = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
        assert len(refused) == len(LIST_TWO) and all(name in text and "角色不够" in text for text in refused)
        assert world.operation_rows() == 0 and await world.audits() == []          # 不登记操作、不留审计
        assert {key: world.kernel.config.get(key) for key in USED} == before
        for key in LIST_TWO:                                             # 被拒的操作号没有被占
            assert (await investor.get(f"/operations/{name}-{LIST_TWO.index(key) + 1}")).status_code == 404

        notional = await investor.put("trade_notional_usdt", "12")       # 清单一：投资人能改
        assert notional.status_code == 200 and notional.json()["new"] == "12"
        capital = await investor.put("engine_capital_usdt", "500")
        assert capital.status_code == 200 and capital.json()["new"] == "500"
        emptied = await investor.put("engine_capital_usdt", None)        # 投入资金可以置空（用全部账户权益）
        assert emptied.status_code == 200 and emptied.json()["new"] is None
        assert [(row.operator, row.target) for row in await world.audits()] == [
            (name, "trade_notional_usdt"), (name, "engine_capital_usdt"),
            (name, "engine_capital_usdt")]
        written = await world.written()
        assert written["trade_notional_usdt"] == 12.0 and written["capital_usdt"] is None


async def test_keys_the_engine_does_not_use_cannot_be_changed_by_anyone(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        developer = await world.account("dev1", "developer")
        investor = await world.account("inv1", "investor")
        before = {key: world.kernel.config.get(key) for key in UNUSED}

        for who in (world.cli, developer, investor):
            if who is not world.cli:
                await world.seat(who)
            for key in UNUSED:
                body = body_of(await who.put(key, 1), 409, "not_allowed")
                assert body == {"code": "not_allowed",
                                "message": f"{configdefs.DEFINITIONS[key].label} 在引擎模式下不使用，不能修改"}, key

        assert {key: world.kernel.config.get(key) for key in UNUSED} == before     # 值保留不动
        assert world.operation_rows() == 0 and await world.audits() == []


async def test_the_seat_and_the_unknown_key_answers_are_what_they_were(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        investor = await world.account("inv1", "investor")

        no_seat = await investor.put("max_symbols", 5)                   # 席位先于角色：没席位的人先看到「需要席位」
        assert body_of(no_seat, 409, "seat_required")["message"] == "需要持有操作席位：请先申请席位"

        await world.seat(investor)
        for who in (investor, world.cli):                                # 未知键不按角色拦，照旧答 422
            unknown = await who.put("no_such_item", 1)
            assert body_of(unknown, 422, "invalid")["message"] == "未知的配置项：'no_such_item'"
        bad_op = await investor.put("max_symbols", 5, op_id="bad op id!")
        assert bad_op.status_code == 422                                 # 操作号格式先于角色（现有顺序）

        out_of_range = await investor.put("trade_notional_usdt", "5")    # 清单一也照常校验范围（下限 6）
        assert body_of(out_of_range, 422, "invalid")["message"].startswith("单笔")
        assert world.kernel.config.get("trade_notional_usdt") == 10


# ====================================================================== 真实模式确认：四种组合 × 三种引擎状态


@pytest.mark.parametrize("engine_state", ENGINE_STATES)
async def test_live_confirm_rules_do_not_depend_on_the_engine_mode(tmp_path, clock, engine_state):
    """角色 × 会话/令牌 × 改真/改假，在引擎是演练、是真实、读不到引擎三种情形下结果相同。"""
    async with engine_app(tmp_path, clock, engine_state=engine_state) as world:
        developer = await world.account("dev1", "developer")
        investor = await world.account("inv1", "investor")
        assert await world.live_confirm() == (False, False, False)

        # 投资人（会话，持有席位，口令刚校验过）：改真、改假都不行——这一项只有项目总开发师能改
        await world.seat(investor)
        await world.reauth(investor)
        for value in (True, False):
            body = body_of(await investor.put(LIVE_KEY, value), 403, "forbidden")
            assert body == {"code": "forbidden", "message": role_refusal(LIVE_KEY, "inv1", "investor"),
                            "required_role": "developer", "role": "investor", "key": LIVE_KEY}

        # 本机令牌：改真不行（任何时候），改假可以
        body = body_of(await world.cli.put(LIVE_KEY, True), 403, "forbidden")
        assert body == {"code": "forbidden", "message": TOKEN_REFUSAL}
        to_false = await world.cli.put(LIVE_KEY, False)
        assert to_false.status_code == 200 and to_false.json()["new"] is False
        assert await world.live_confirm() == (False, False, False)

        # 项目总开发师的会话：没有刚校验过口令，改真不行；改假不要口令
        await world.seat(developer)
        body = body_of(await developer.put(LIVE_KEY, True), 403, "reauth_required")
        assert body == {"code": "reauth_required", "message": "需要重新输入口令"}
        assert (await developer.put(LIVE_KEY, False)).status_code == 200
        assert await world.live_confirm() == (False, False, False)
        assert world.operation_rows() == 2 and await world.audits() == []   # 只有两次「改假」登记了操作；值没变不留审计

        # 口令刚校验过：改真成功，三处都是真
        await world.reauth(developer)
        turned_on = await developer.put(LIVE_KEY, True)
        assert turned_on.status_code == 200, turned_on.text
        assert turned_on.json() == {"key": LIVE_KEY, "old": False, "new": True,
                                    "applies": configdefs.ENGINE_APPLY_MODES["engine_restart"],
                                    "affects_existing": turned_on.json()["affects_existing"]}
        assert await world.live_confirm() == (True, True, True)
        audit = (await world.audits())[-1]
        assert (audit.operator, audit.target, audit.before, audit.after) == (
            "dev1", LIVE_KEY, {"value": False}, {"value": True})

        # 口令的有效窗口过了：再提交「是」同样要口令（值仍是真，没有被这次拒绝改动）
        world.tick(301_000)
        await world.seat(developer)                                      # 席位租约也过了，重新申请
        again = body_of(await developer.put(LIVE_KEY, True), 403, "reauth_required")
        assert again["message"] == "需要重新输入口令"
        assert await world.live_confirm() == (True, True, True)

        # 是 → 否：不要口令；本机令牌也可以
        turned_off = await developer.put(LIVE_KEY, False)
        assert turned_off.status_code == 200 and turned_off.json()["new"] is False
        assert await world.live_confirm() == (False, False, False)
        await world.reauth(developer)
        assert (await developer.put(LIVE_KEY, "true")).status_code == 200
        assert await world.live_confirm() == (True, True, True)
        by_token = await world.cli.put(LIVE_KEY, False)
        assert by_token.status_code == 200 and by_token.json() == {**by_token.json(), "old": True, "new": False}
        assert await world.live_confirm() == (False, False, False)
        assert world.kernel.modelstate.current().gate is Gate.STOPPED    # 全程没有人开过闸


# ====================================================================== 真实模式确认：「真」的各种写法（§13 N2）


@pytest.mark.parametrize("value", TRUE_SPELLINGS)
async def test_every_spelling_of_true_is_refused_for_the_token_and_for_a_session_without_a_fresh_password(
        tmp_path, clock, value):
    assert configdefs.validate_value(LIVE_KEY, value) is True            # 这种写法配置层确实会换算成真
    async with engine_app(tmp_path, clock) as world:
        developer = await world.seated("dev1", "developer")              # 登录了、有席位，但没有刚输过口令
        audits_before = await world.audits()

        body = body_of(await world.cli.put(LIVE_KEY, value), 403, "forbidden")
        assert body["message"] == TOKEN_REFUSAL
        assert await world.live_confirm() == (False, False, False)
        assert await world.audits() == audits_before and world.operation_rows() == 0

        body = body_of(await developer.put(LIVE_KEY, value), 403, "reauth_required")
        assert body["message"] == "需要重新输入口令"
        assert await world.live_confirm() == (False, False, False)
        assert await world.audits() == audits_before and world.operation_rows() == 0
        for sess in (world.cli, developer):                              # 被拒的操作号没有被占
            assert (await sess.get(f"/operations/{sess.last_op_id}")).status_code == 404


async def test_a_fresh_password_lets_the_string_true_through_and_the_ledger_holds_a_real_boolean(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        developer = await world.seated("dev1", "developer")
        await world.reauth(developer)

        response = await developer.put(LIVE_KEY, "true")

        assert response.status_code == 200, response.text
        assert response.json()["old"] is False and response.json()["new"] is True
        assert world.kernel.config.get(LIVE_KEY) is True
        assert await world.stored(LIVE_KEY) is True                      # 账本里落的是布尔真，不是字符串
        assert (await world.written())["live_confirm"] is True
        audits = await world.audits()
        assert [(row.operator, row.after) for row in audits] == [("dev1", {"value": True})]


@pytest.mark.parametrize("value", FALSE_SPELLINGS)
async def test_every_spelling_of_false_passes_without_a_password(tmp_path, clock, value):
    assert configdefs.validate_value(LIVE_KEY, value) is False
    async with engine_app(tmp_path, clock) as world:
        developer = await world.seated("dev1", "developer")
        await world.kernel.config.set(LIVE_KEY, True, operator="test")   # 先置成真，再看「改否」不设门槛
        assert await world.live_confirm() == (True, True, True)

        response = await world.cli.put(LIVE_KEY, value)
        assert response.status_code == 200 and response.json()["new"] is False
        assert await world.live_confirm() == (False, False, False)

        await world.kernel.config.set(LIVE_KEY, True, operator="test")
        response = await developer.put(LIVE_KEY, value)                  # 会话没有刚输过口令：改否照样可以
        assert response.status_code == 200 and response.json()["new"] is False
        assert await world.live_confirm() == (False, False, False)


@pytest.mark.parametrize("value", ["maybe", 2, 1.0, " true", "true ", "是", None, [], [True], {"value": True}, "t"])
async def test_a_value_that_is_neither_true_nor_false_is_a_422_and_never_becomes_true(tmp_path, clock, value):
    """认不出的写法不走附加规则，照常答 422；重要的是它不会被当成真落下去。"""
    with pytest.raises(configdefs.ConfigError):
        configdefs.validate_value(LIVE_KEY, value)
    async with engine_app(tmp_path, clock) as world:
        developer = await world.seated("dev1", "developer")
        await world.reauth(developer)

        for who in (world.cli, developer):
            body_of(await who.put(LIVE_KEY, value), 422, "invalid")
            assert await world.live_confirm() == (False, False, False)
        assert await world.audits() == []


async def test_a_refused_true_cannot_be_finished_by_resending_the_same_operation_number(tmp_path, clock):
    """被拒的「改成是」没有登记操作：同一个操作号换成「改否」再发，做的是这一次的「否」，不会把上一次的「是」做完。"""
    async with engine_app(tmp_path, clock) as world:
        refused = await world.cli.put(LIVE_KEY, True, op_id="same-1")
        assert refused.status_code == 403

        accepted = await world.cli.put(LIVE_KEY, False, op_id="same-1")
        assert accepted.status_code == 200 and accepted.json()["new"] is False
        replay = await world.cli.put(LIVE_KEY, True, op_id="same-1")     # 再发「是」：先被附加规则挡下
        assert replay.status_code == 403
        assert await world.live_confirm() == (False, False, False)


# ====================================================================== POST /operators


async def test_creating_an_operator_in_engine_mode_needs_one_of_the_two_roles(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        async def names() -> list[str]:
            return [record.username for record in await world.kernel.ledger.read(repo_auth.list_operators)]

        for name, role in (("dev1", "developer"), ("inv1", "investor")):
            response = await world.cli.post("/operators", {"username": name, "password": PASSWORD, "role": role})
            assert response.status_code == 201, response.text
            body = response.json()
            assert list(body) == ["id", "username", "role", "created_ms"]
            assert (body["username"], body["role"], body["created_ms"]) == (name, role, clock.now_ms())
        assert await names() == ["dev1", "inv1"]
        created = await world.audits("operator.create")
        assert [(row.operator, row.target, row.after) for row in created] == [
            ("cli", "operator:dev1", {"username": "dev1", "role": "developer"}),
            ("cli", "operator:inv1", {"username": "inv1", "role": "investor"})]

        missing = await world.cli.post("/operators", {"username": "nobody", "password": PASSWORD})
        assert body_of(missing, 422, "invalid") == {"code": "invalid", "message": NEED_ROLE}
        for index, role in enumerate(["admin", "Developer", "developer ", "", "root", 123, None, True,
                                      ["developer"], {"role": "developer"}]):
            response = await world.cli.post("/operators", {"username": f"bad{index}", "password": PASSWORD,
                                                           "role": role})
            assert body_of(response, 422, "invalid")["message"] == NEED_ROLE, role
        assert await names() == ["dev1", "inv1"]                         # 没给或给错角色：不建号
        assert len(await world.audits("operator.create")) == 2

        login = await world.client.post("/auth/login", json={"username": "inv1", "password": PASSWORD})
        investor = Sess(world, "inv1", login.json()["token"], "investor")
        assert (await investor.state())["me"]["role"] == "investor"      # 建成的角色就是登录后生效的角色
        by_session = await investor.post("/operators", {"username": "x1", "password": PASSWORD, "role": "investor"})
        assert by_session.status_code == 403 and by_session.json()["code"] == "forbidden"     # 只认本机令牌（现有）


# ====================================================================== 操作入口：角色跟着登录主体进到操作里


async def test_the_role_reaches_start_and_switch_through_the_http_routes(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        developer = await world.account("dev1", "developer")
        investor = await world.account("inv1", "investor")
        legacy = await world.account("old1", "admin")
        version = world.kernel.modelstate.current().version

        for sess, stored in ((investor, "investor"), (legacy, "admin")):
            await world.seat(sess)
            tail = "" if stored == "investor" else LEGACY_HINT
            message = f"这个操作需要项目总开发师账号；当前账号 {sess.name} 的角色是投资人（{stored}）{tail}"
            start = await sess.post("/ops/start", {"op_id": f"start-{sess.name}", "model_version": version})
            assert body_of(start, 403, "forbidden") == {"code": "forbidden", "message": message,
                                                        "required_role": "developer", "role": "investor"}
            preview = await sess.post("/ops/switch/preview", {"op_id": f"pv-{sess.name}", "target": "m2"})
            assert body_of(preview, 403, "forbidden") == {"code": "forbidden", "message": message,
                                                          "required_role": "developer", "role": "investor"}
            cancel = await sess.post("/ops/switch/cancel", {"op_id": f"cx-{sess.name}"})
            assert body_of(cancel, 403, "forbidden")["message"] == message
            confirm = await sess.post("/ops/switch/confirm", {"op_id": f"sw-{sess.name}", "model_version": version,
                                                              "mode": "keep"})
            assert body_of(confirm, 403, "forbidden")["message"] == message
        assert world.operation_rows() == 0
        assert world.kernel.modelstate.current().gate is Gate.STOPPED
        assert world.kernel.modelstate.current().op_locks == frozenset()
        assert world.settings_file()["gate"] == "stopped"

        by_token = await world.cli.post("/ops/switch/preview", {"op_id": "pv-cli", "target": "m2"})
        assert body_of(by_token, 409, "seat_required")["message"] == (
            "切换模型只能由持有操作席位的会话进行，本机令牌不能切换")

        await world.seat(developer)
        started = await developer.post("/ops/start", {"op_id": "start-dev1", "model_version": version})
        assert started.status_code == 200, started.text
        assert started.json()["status"] == "succeeded" and world.kernel.modelstate.current().gate is Gate.RUNNING

        await world.seat(investor)                                       # 投资人：停止照常可以
        stopped = await investor.post("/ops/stop", {"op_id": "stop-inv1",
                                                    "model_version": world.kernel.modelstate.current().version})
        assert stopped.status_code == 200 and stopped.json()["status"] == "succeeded"
        assert world.kernel.modelstate.current().gate is Gate.STOPPED
        closing_preview = await investor.post("/ops/close_all/preview", {"scope": "all_managed"})
        assert closing_preview.status_code == 200                        # 一键全平的预览也可以

        await world.seat(developer)
        previewed = await developer.post("/ops/switch/preview", {"op_id": "pv-dev1", "target": "m2"})
        assert previewed.status_code == 200, previewed.text
        assert previewed.json()["status"] == "succeeded" and previewed.json()["result"]["target"] == "m2"
        cancelled = await developer.post("/ops/switch/cancel", {"op_id": "cx-dev1"})
        assert cancelled.status_code == 200 and cancelled.json()["result"] == {"cancelled": True}


async def test_the_local_token_cannot_start_a_live_engine_through_the_http_route(tmp_path, clock):
    async with engine_app(tmp_path, clock, engine_state="live") as world:
        version = world.kernel.modelstate.current().version

        refused = await world.cli.post("/ops/start", {"op_id": "start-cli", "model_version": version})

        assert body_of(refused, 403, "forbidden") == {
            "code": "forbidden",
            "message": "引擎是真实模式：启动必须由项目总开发师登录后在网页上按，并输入口令；本机令牌不能代按"}
        assert world.operation_rows() == 0 and world.kernel.modelstate.current().gate is Gate.STOPPED

        developer = await world.seated("dev1", "developer")              # 会话：要重输口令
        no_password = await developer.post("/ops/start", {"op_id": "start-dev1", "model_version": version})
        assert body_of(no_password, 403, "reauth_required")["message"] == "需要重新输入口令"
        assert world.kernel.modelstate.current().gate is Gate.STOPPED


# ====================================================================== 约定 §13.0 N5(1)：答复之前设置文件已经重写

NOT_WRITTEN = "设置已保存，但写给引擎的文件没有更新成功"
WRITTEN_KEYS = ("trade_notional_usdt", "timeframe_short", "timeframe_long", "max_symbols", *NEW_KEYS,
                "trade_notional_by_symbol", "engine_expected_leverage_max", "engine_expected_margin_mode",
                "engine_expected_multi_assets")                         # 第二阶段 K-2 第 4 条
RESULT_KEYS = ["key", "old", "new", "applies", "affects_existing"]


def cut_the_event_path(world: World) -> list[str]:
    """把写入器从事件总线上摘下来，并记下之后每一次直接调用 ``write_now()``。
    摘掉以后，设置文件只会被「直接调用 write_now() 的地方」重写：用来证明接口是在答复之前自己写的，不是碰巧赶上了事件。"""
    writer = world.kernel.engine.writer
    for subscription in writer._subscriptions:
        subscription.cancel()
    writer._subscriptions = []
    calls: list[str] = []
    original = writer.write_now

    async def counted() -> bool:
        calls.append("write_now")
        return await original()

    writer.write_now = counted
    return calls


def test_the_keys_written_to_the_engine_are_the_writers_list():
    from dmr_kernel.bridge.writer import CONFIG_KEYS

    assert tuple(CONFIG_KEYS) == WRITTEN_KEYS and set(WRITTEN_KEYS) <= set(USED)


async def test_turning_live_confirm_off_is_in_the_settings_file_before_the_answer_returns(tmp_path, clock):
    async with engine_app(tmp_path, clock, engine_state="live") as world:
        developer = await world.seated("dev1", "developer")
        await world.reauth(developer)
        turned_on = await developer.put(LIVE_KEY, True)
        assert turned_on.status_code == 200 and list(turned_on.json()) == RESULT_KEYS
        assert world.settings_file()["live_confirm"] is True         # 改成是：答复回来时文件里也已经是真
        calls = cut_the_event_path(world)

        turned_off = await world.cli.put(LIVE_KEY, False)

        assert turned_off.status_code == 200
        assert turned_off.json() == {"key": LIVE_KEY, "old": True, "new": False,
                                     "applies": configdefs.ENGINE_APPLY_MODES["engine_restart"],
                                     "affects_existing": False}    # 写成了：答复里没有警告这一项
        assert world.settings_file()["live_confirm"] is False        # 不等事件、不等 10 秒一次的作业：现在就是假
        assert calls == ["write_now"]
        assert world.kernel.engine.writer.last_values.live_confirm is False


async def test_every_key_written_to_the_engine_is_in_the_file_when_the_answer_returns(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        developer = await world.seated("dev1", "developer")
        calls = cut_the_event_path(world)
        changes = [("trade_notional_max_usdt", "50", None, None), ("trade_notional_usdt", "12", "trade_notional_usdt", 12.0),
                   ("timeframe_short", "15m", "timeframe_short", "15m"), ("timeframe_long", "4h", "timeframe_long", "4h"),
                   ("max_symbols", 5, "max_symbols", 5), ("engine_capital_usdt", "500", "capital_usdt", 500.0),
                   ("engine_leverage_cap", "3", "leverage_cap", 3.0),
                   ("engine_long_program", True, "long_program", True),
                   # 第二阶段（§4.4 D-I-14）：四行测试数据，排在单笔金额上限改成 50 之后（20 在 6–50 之内）
                   ("trade_notional_by_symbol", {"EULUSDT": "20"}, "trade_notional_by_symbol", {"EULUSDT": 20.0}),
                   ("engine_expected_leverage_max", 10, "expected_leverage_max", 10),
                   ("engine_expected_margin_mode", "cross", "expected_margin_mode", "cross"),
                   ("engine_expected_multi_assets", False, "expected_multi_assets", False)]
        assert {key for key, *_ in changes} | {LIVE_KEY} == set(WRITTEN_KEYS)

        for count, (key, value, field, expected) in enumerate(changes, start=1):
            version_before = world.settings_file()["settings_version"]
            response = await developer.put(key, value)
            assert response.status_code == 200 and list(response.json()) == RESULT_KEYS, (key, response.text)
            assert len(calls) == count, key
            if field is not None:
                assert world.settings_file()[field] == expected, key
                assert world.settings_file()["settings_version"] == version_before + 1, key


async def test_a_key_that_is_not_written_to_the_engine_does_not_rewrite_the_file(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        developer = await world.seated("dev1", "developer")
        calls = cut_the_event_path(world)
        not_written = [key for key in USED if key not in WRITTEN_KEYS]
        assert len(not_written) == 18 and "reauth_window_s" in not_written

        response = await developer.put("reauth_window_s", 120)
        assert response.status_code == 200 and response.json()["new"] == 120
        refused = await developer.put("trade_notional_usdt", "5")     # 被校验挡下的改动也不重写
        assert refused.status_code == 422
        unknown = await developer.put("no_such_item", 1)
        assert unknown.status_code == 422

        assert calls == []


async def test_a_failed_rewrite_is_reported_as_a_warning_and_the_change_is_still_saved(tmp_path, clock, monkeypatch):
    """账本已经改了，所以不答失败；答复里带一条警告，让人知道引擎还没拿到新值。"""
    from dmr_kernel.bridge import writer as writer_module

    async with engine_app(tmp_path, clock, engine_state="live") as world:
        await world.kernel.config.set(LIVE_KEY, True, operator="test")
        assert (await world.written())["live_confirm"] is True
        calls = cut_the_event_path(world)

        def broken(path, document):
            raise PermissionError(13, "测试：写不进去", str(path))

        monkeypatch.setattr(writer_module, "atomic_write_json", broken)
        response = await world.cli.put(LIVE_KEY, False)
        monkeypatch.undo()

        assert response.status_code == 200, response.text
        assert response.json() == {"key": LIVE_KEY, "old": True, "new": False,
                                   "applies": configdefs.ENGINE_APPLY_MODES["engine_restart"],
                                   "affects_existing": False, "warnings": [NOT_WRITTEN]}
        assert calls == ["write_now"]
        assert world.kernel.config.get(LIVE_KEY) is False and await world.stored(LIVE_KEY) is False
        assert [(row.operator, row.after) for row in await world.audits()][-1] == ("cli", {"value": False})
        assert world.settings_file()["live_confirm"] is True         # 文件确实没更新（引擎最迟 60 秒后因设置过期停止新开仓）
        assert world.kernel.engine.writer.status["settings_written"] is False

        retry = await world.cli.put(LIVE_KEY, False)                 # 值已经是否：再发一次，文件这回写成了，没有警告
        assert retry.status_code == 200 and "warnings" not in retry.json()
        assert world.settings_file()["live_confirm"] is False


async def test_a_rewrite_that_raises_is_also_only_a_warning(tmp_path, clock):
    async with engine_app(tmp_path, clock) as world:
        developer = await world.seated("dev1", "developer")
        cut_the_event_path(world)

        async def exploding() -> bool:
            raise RuntimeError("测试：写入器内部出错")

        world.kernel.engine.writer.write_now = exploding
        response = await developer.put("max_symbols", 7)

        assert response.status_code == 200 and response.json()["warnings"] == [NOT_WRITTEN]
        assert response.json()["new"] == 7 and world.kernel.config.get("max_symbols") == 7


# ====================================================================== 约定 §13.0 N5(2)：大到写不成浮点数的投入资金


@pytest.mark.parametrize("huge", ["1E+309", "1e400", "9" * 400])
async def test_a_capital_too_large_for_a_float_is_a_422_and_the_gate_is_not_forced_shut(tmp_path, clock, huge):
    async with engine_app(tmp_path, clock) as world:
        investor = await world.seated("inv1", "investor")
        before = await world.written()
        assert before["capital_usdt"] is None and world.kernel.engine.writer.status["settings_ok"] is True

        response = await investor.put("engine_capital_usdt", huge)

        assert body_of(response, 422, "invalid")["message"] == "投入资金 太大了，写不成给引擎的数值"
        assert world.kernel.config.get("engine_capital_usdt") is None and await world.audits() == []
        after = await world.written()
        assert after["capital_usdt"] is None and after["settings_version"] == before["settings_version"]
        status = world.kernel.engine.writer.status
        assert status["settings_ok"] is True and status["settings_problem"] is None    # 没有不合格项，闸不会被强制关

        fine = await investor.put("engine_capital_usdt", "1E+12")    # 很大但写得成：照常收下
        assert fine.status_code == 200 and (await world.written())["capital_usdt"] == 1e12
