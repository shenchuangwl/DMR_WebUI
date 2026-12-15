"""命令行 ``create-operator --role``：引擎模式的两种角色（``developer`` 项目总开发师、``investor`` 投资人）。

- 不带 ``--role``：请求体只有 ``username``、``password`` 两项，成功后的三行输出和以前逐字相同。
- 带 ``--role``：请求体多一项 ``"role"``；成功后在第一行后面多一行「角色：项目总开发师（developer）」。
  内核答复里的角色和所给的不一样（缺省模式的内核会答 ``admin``）时，改为提示「内核不在引擎模式，角色没有生效」，退出码仍是 0。
- 引擎模式的内核在没给角色时答 422：命令行照现有的「创建失败」分支打印内核原文、删掉口令文件、退出码 1。

全程用假的 HTTP 传输，不开套接字；口令文件在 ``tmp_path``。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from cli_kit import error_response, json_response, transport
from dmr_kernel.cli import commands
from dmr_kernel.cli.client import HttpResponse
from dmr_kernel.cli.main import EXIT_FAILED, EXIT_OK, EXIT_USAGE, build_parser
from dmr_kernel.core import configdefs

NEED_ROLE = "引擎模式下创建账号必须指定角色：developer（项目总开发师）或 investor（投资人）"
ROLE_NAMES = {"developer": "项目总开发师", "investor": "投资人"}


def created(role: str, username: str = "carol") -> HttpResponse:
    return json_response(201, {"id": 1, "username": username, "role": role, "created_ms": 1})


def read_password(path: Path) -> str:
    return path.read_text(encoding="utf-8").strip()


def create(rig, *extra: str, fake, username: str = "carol"):
    return rig.run(["create-operator", "--username", username, *extra], fake)


def plain_lines(rig, username: str = "carol") -> list[str]:
    """没给 ``--role`` 时成功输出的三行（以前就是这三行）。"""
    return [f"操作员 {username} 已创建。",
            f"口令文件：{rig.password_path(username)}（权限 0600；口令在其中单独一行）",
            "请取出口令妥善保管：内核只保存口令的哈希，口令丢了无法找回。"]


# ====================================================================== 不带 --role：和以前一样


@pytest.mark.parametrize("answered", ["admin", "developer", "investor"])
def test_without_the_option_the_request_and_the_output_are_what_they_were(rig, answered):
    """内核答什么角色都不影响：没给 ``--role`` 就不提角色。"""
    fake = transport(created(answered))

    result = create(rig, fake=fake)

    assert result.code == EXIT_OK and result.err == ""
    (sent,) = fake.sent
    assert (sent.method, sent.path) == ("POST", "/api/v1/operators")
    assert sent.json() == {"username": "carol", "password": read_password(rig.password_path("carol"))}
    assert list(sent.json()) == ["username", "password"]              # 请求体里没有 role 这一项
    assert result.out.splitlines() == plain_lines(rig)
    assert "角色" not in result.out


def test_without_the_option_an_engine_mode_kernel_refuses_and_the_password_file_is_removed(rig):
    """引擎模式的内核在没给角色时答 422：照现有的「创建失败」分支处理。"""
    fake = transport(error_response(422, "invalid", NEED_ROLE))

    result = create(rig, fake=fake)

    assert result.code == EXIT_FAILED and result.out == ""
    assert "创建失败" in result.err and NEED_ROLE in result.err and "口令文件已删除" in result.err
    assert not rig.password_path("carol").exists()
    assert "role" not in fake.sent[0].json()
    assert fake.sent[0].json()["password"] not in result.text and rig.token not in result.text


# ====================================================================== 带 --role


@pytest.mark.parametrize("role", ["developer", "investor"])
def test_the_role_goes_into_the_request_and_onto_the_second_line(rig, role):
    fake = transport(created(role))

    result = create(rig, "--role", role, fake=fake)

    assert result.code == EXIT_OK and result.err == ""
    (sent,) = fake.sent
    password = read_password(rig.password_path("carol"))
    assert sent.json() == {"username": "carol", "password": password, "role": role}
    first, second, third = plain_lines(rig)
    assert result.out.splitlines() == [first, f"角色：{ROLE_NAMES[role]}（{role}）", second, third]
    assert password not in result.text and rig.token not in result.text
    assert rig.mode_of(rig.password_path("carol")) == 0o600


def test_the_equals_form_and_a_custom_password_file_work_together(rig, tmp_path):
    target = tmp_path / "out" / "inv.pw"
    fake = transport(created("investor", "inv1"))

    result = create(rig, "--role=investor", "--password-file", str(target), fake=fake, username="inv1")

    assert result.code == EXIT_OK
    assert fake.sent[0].json() == {"username": "inv1", "password": read_password(target), "role": "investor"}
    assert result.out.splitlines()[:2] == ["操作员 inv1 已创建。", "角色：投资人（investor）"]
    assert str(target) in result.out.splitlines()[2]


@pytest.mark.parametrize("role, answered", [("developer", "admin"), ("investor", "admin"), ("developer", "investor"),
                                            ("investor", "developer")])
def test_a_different_role_in_the_answer_is_reported_and_the_exit_code_stays_zero(rig, role, answered):
    """缺省模式的内核忽略请求里的角色、建成 admin：账号是建成了，但角色没有生效，要说清楚。"""
    fake = transport(created(answered))

    result = create(rig, "--role", role, fake=fake)

    assert result.code == EXIT_OK and result.err == ""
    assert fake.sent[0].json()["role"] == role
    first, second, third = plain_lines(rig)
    assert result.out.splitlines() == [first, f"内核不在引擎模式，角色没有生效（账号角色是 {answered}）", second, third]
    assert f"角色：{ROLE_NAMES[role]}" not in result.out             # 不能让人以为角色生效了
    assert rig.password_path("carol").is_file()                       # 账号建成了，口令文件留着


@pytest.mark.parametrize("response", [
    json_response(201, {"id": 1, "username": "carol", "created_ms": 1}),         # 答复里没有 role
    json_response(201, {"id": 1, "username": "carol", "role": None, "created_ms": 1}),
    json_response(201, {"id": 1, "username": "carol", "role": 7, "created_ms": 1}),
    json_response(201, {"id": 1, "username": "carol", "role": "", "created_ms": 1}),
    json_response(201, ["developer"]),                                           # 不是对象
    HttpResponse(201, b"<html>ok</html>"),                                       # 读不懂的答复
], ids=["missing", "null", "number", "empty", "list", "not-json"])
def test_an_answer_without_a_readable_role_never_claims_the_role_took_effect(rig, response):
    result = create(rig, "--role", "developer", fake=transport(response))

    assert result.code == EXIT_OK
    lines = result.out.splitlines()
    assert lines[0] == "操作员 carol 已创建。"
    assert lines[1] == "内核的答复里读不到账号的角色，不能确认 developer 是否生效"
    assert "角色：项目总开发师" not in result.out and len(lines) == 4


def test_a_long_role_in_the_answer_is_cut_short(rig):
    result = create(rig, "--role", "developer", fake=transport(created("x" * 200)))

    assert result.code == EXIT_OK
    assert result.out.splitlines()[1] == f"内核不在引擎模式，角色没有生效（账号角色是 {'x' * 32}）"


def test_a_refusal_with_the_option_also_deletes_the_password_file(rig):
    fake = transport(error_response(409, "operator_exists", "用户名已存在：carol"))

    result = create(rig, "--role", "investor", fake=fake)

    assert result.code == EXIT_FAILED and result.out == ""
    assert "创建失败" in result.err and "用户名已存在：carol" in result.err and "口令文件已删除" in result.err
    assert not rig.password_path("carol").exists()
    assert fake.sent[0].json()["role"] == "investor"


# ====================================================================== 参数本身


@pytest.mark.parametrize("role", ["admin", "Developer", "DEVELOPER", "dev", "root", "", "developer,investor"])
def test_any_other_role_is_a_usage_error_and_nothing_is_sent_or_created(rig, capsys, role):
    fake = transport()

    result = create(rig, "--role", role, fake=fake)

    assert result.code == EXIT_USAGE
    shown = capsys.readouterr().err
    assert "用法错误" in shown and "--role" in shown
    assert fake.sent == [] and not rig.operators_dir.exists()


def test_the_option_needs_a_value_and_cannot_be_abbreviated(rig, capsys):
    fake = transport()
    assert create(rig, "--role", fake=fake).code == EXIT_USAGE
    assert create(rig, "--rol", "developer", fake=fake).code == EXIT_USAGE
    assert create(rig, "--r", "developer", fake=fake).code == EXIT_USAGE
    capsys.readouterr()
    assert fake.sent == [] and not rig.operators_dir.exists()


def test_the_parser_offers_exactly_the_two_roles_and_no_default():
    parser = build_parser()
    assert parser.parse_args(["create-operator", "--username", "carol"]).role is None
    for role in ("developer", "investor"):
        assert parser.parse_args(["create-operator", "--username", "carol", "--role", role]).role == role
    create_parser = parser._subparsers._group_actions[0].choices["create-operator"]
    (action,) = [item for item in create_parser._actions if "--role" in item.option_strings]
    assert tuple(action.choices) == ("developer", "investor") and action.required is False
    assert "引擎模式必须给" in action.help and "项目总开发师" in action.help and "投资人" in action.help


def test_the_command_lines_role_names_are_the_kernels():
    """命令行不导入内核的包，角色的中文名各写了一份：两份必须相同。"""
    assert commands.ROLE_LABELS == configdefs.ROLE_LABELS
    assert tuple(commands.ROLE_LABELS) == configdefs.ROLES


def test_run_create_operator_keeps_its_old_positional_signature():
    """``role`` 是加在末尾、带缺省值的参数：原来按三个位置参数调用的地方不受影响。"""
    import inspect

    parameters = list(inspect.signature(commands.run_create_operator).parameters.values())
    assert [item.name for item in parameters] == ["ctx", "username", "password_file", "role"]
    assert parameters[-1].default is None
