"""缺省模式（``DMR_ENV`` 不是 ``engine``）下，P4 新加的东西一样都看不见（P4 约定 §1.3 的 RK3b）。

- 五个引擎模式专有的配置项：逐个 ``PUT /config/<键>``，答复和未知键逐字相同（422 ``invalid``、带引号的那句文字），
  不登记操作、不留审计、账本里没有这五行，``GET /config`` 仍是 68 项。
- 角色：缺省模式不读角色。``POST /operators`` 带什么 ``role`` 都照旧忽略、建成 ``admin``；``admin`` 账号照常能启动之外的
  一切设置；``/state.me`` 仍是三个键。
"""
from __future__ import annotations

import pytest

from api_kit import PASSWORD
from dmr_kernel.core import configdefs
from dmr_kernel.ledger import repo_audit, repo_auth, repo_config

NEW_KEYS = ("engine_capital_usdt", "engine_leverage_cap", "trade_notional_max_usdt", "engine_live_confirm",
            "engine_long_program")
NEW_PASSWORD = "another-long-password"


def put(who, key: str, value, op_id: str):
    return who.put(f"/config/{key}", json={"op_id": op_id, "value": value})


def config_audits(kit) -> list:
    return kit.ledger.read_sync(repo_audit.recent, action="config.set")


@pytest.fixture
def seated(kit):
    sess = kit.login("alice")
    assert sess.post("/seat/acquire").status_code == 200
    return sess


S2_KEYS = ("trade_notional_by_symbol", "engine_expected_leverage_max", "engine_expected_margin_mode",
           "engine_expected_multi_assets", "engine_alert_list_empty_min", "engine_alert_rules_stale_h",
           "engine_alert_cycle_overdue_min", "engine_alert_consecutive_cycles", "engine_alert_backfill_cycles")


def test_the_five_keys_are_exactly_the_engine_only_definitions():
    # 第二阶段（约定 §2.7）：engine_only 的键 = 这五个 + 第二阶段的 9 个（缺省模式下的答复由 S2-T-70 另验）
    assert tuple(key for key, defn in configdefs.DEFINITIONS.items() if defn.engine_only) == NEW_KEYS + S2_KEYS


@pytest.mark.parametrize("key", NEW_KEYS)
def test_changing_a_new_key_in_default_mode_answers_exactly_like_an_unknown_key(kit, seated, key):
    unknown = put(seated, "no_such_item", 1, "op-unknown")
    assert unknown.status_code == 422
    assert unknown.json() == {"code": "invalid", "message": "未知的配置项：'no_such_item'"}
    counts_before = kit.row_counts()

    for index, (who, value) in enumerate(((seated, True), (seated, "10"), (kit.cli(), True), (kit.cli(), None))):
        response = put(who, key, value, f"op-{index}")
        assert response.status_code == 422, response.text
        assert response.json() == {"code": "invalid", "message": f"未知的配置项：{key!r}"}
        # 和未知键的答复逐字相同：把键名换掉就是同一句
        assert response.json()["message"] == unknown.json()["message"].replace("no_such_item", key)
        assert response.headers.get("content-type") == unknown.headers.get("content-type")

    after = kit.row_counts()
    assert after["operation"] == 0 and after == counts_before          # operation 表 0 行；别的表也没多出行
    assert config_audits(kit) == []                                    # 审计 0 条
    for index in range(4):
        assert kit.cli().get(f"/operations/op-{index}").status_code == 404
    assert key not in {record.key for record in kit.ledger.read_sync(repo_config.load_all)}
    with pytest.raises(KeyError):
        kit.config.get(key)


def test_get_config_still_has_68_items_after_the_refused_changes(kit, seated):
    before = seated.get("/config").json()
    for index, key in enumerate(NEW_KEYS):
        assert put(seated, key, True, f"op-{index}").status_code == 422
    after = seated.get("/config").json()

    assert len(after["items"]) == 68 and after == before
    assert not {item["key"] for item in after["items"]} & set(NEW_KEYS)
    assert kit.row_counts()["operation"] == 0 and config_audits(kit) == []


def test_an_ordinary_key_is_still_changed_by_an_admin_session_and_by_the_local_token(kit, seated):
    """缺省模式不判角色：``admin`` 账号、引擎模式下不使用的键，都照旧能改。"""
    assert configdefs.DEFINITIONS["leverage"].engine_used is False

    by_session = put(seated, "leverage", 3, "op-s")
    assert by_session.status_code == 200 and (by_session.json()["old"], by_session.json()["new"]) == (2, 3)
    by_token = put(kit.cli(), "max_symbols", 20, "op-t")               # 清单二的键，缺省模式下谁都能改
    assert by_token.status_code == 200 and by_token.json()["new"] == 20
    assert [(row.operator, row.target) for row in reversed(config_audits(kit))] == [
        ("alice", "leverage"), ("cli", "max_symbols")]
    assert kit.row_counts()["operation"] == 2


@pytest.mark.parametrize("role", [123, "developer", "investor", "root", None, ["developer"], {"a": 1}, True, ""])
def test_the_role_in_the_request_is_still_ignored_in_default_mode(kit, role):
    response = kit.cli().post("/operators", json={"username": "carol", "password": NEW_PASSWORD, "role": role})

    assert response.status_code == 201, response.text
    body = response.json()
    assert list(body) == ["id", "username", "role", "created_ms"]
    assert (body["username"], body["role"]) == ("carol", "admin")
    record = kit.ledger.read_sync(repo_auth.get_operator_by_name, "carol")
    assert record.role == "admin"
    created = kit.ledger.read_sync(repo_audit.recent, action="operator.create")
    assert [(row.operator, row.after) for row in created] == [("cli", {"username": "carol", "role": "admin"})]


def test_state_me_keeps_its_three_keys_in_default_mode(kit):
    sess = kit.login("alice")
    expected = ["operator", "principal", "reauth_valid_until_ms"]

    assert list(sess.get("/state").json()["me"]) == expected
    assert list(kit.cli().get("/state").json()["me"]) == expected
    assert kit.cli().get("/state").json()["me"] == {"operator": "cli", "principal": "cli",
                                                    "reauth_valid_until_ms": None}
    assert "engine" not in sess.get("/state").json()


def test_an_admin_session_may_still_start_in_default_mode_as_far_as_the_role_is_concerned(kit, seated):
    """缺省模式的启动不判角色：``admin`` 会话的启动请求得到的不是 403 ``forbidden``。"""
    response = seated.post("/ops/start", json={"op_id": "op-start", "model_version": kit.modelstate.current().version,
                                               "password": PASSWORD})
    # 钉住确切结果（§13.0 N8）：这套接口测试没有装配操作服务，请求在接口层就答 501，没有走到任何角色判定，
    # 也没有登记操作。操作层在缺省模式下不判角色，由 tests/unit/ops_engine/test_engine_roles.py 的缺省模式用例钉住。
    assert response.status_code == 501, response.text
    assert response.json() == {"code": "not_implemented", "message": "操作类接口在 M2 实现（操作服务尚未装配）"}
    assert kit.row_counts()["operation"] == 0
    assert kit.cli().get("/operations/op-start").status_code == 404
