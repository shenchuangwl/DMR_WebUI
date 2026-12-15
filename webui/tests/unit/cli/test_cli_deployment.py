"""部署标记的探测和用法（P4 §5.2）：``cli.deployment.probe``、``resolve``，以及 ``main`` 什么时候探测。

标记文件都在 ``tmp_path`` 里；``main`` 只在 ``env is None``（真的在用进程环境）或传了 ``deployment_probe`` 时探测，
所以这里一律显式传 ``env``，绝不读真实的桥接目录。命令行不连内核：传输用 ``cli_kit`` 的假传输。
"""
from __future__ import annotations

import json
from io import StringIO
from pathlib import Path

import pytest

from cli_kit import FakeTransport, json_response
from dmr_kernel.cli import deployment
from dmr_kernel.cli.deployment import Deployment, candidate_bridge_dir, probe, resolve
from dmr_kernel.cli.main import WEBUI_ROOT, main


def marker_doc(tmp_path: Path, webui_root: Path, **overrides) -> dict:
    doc = {"schema": 1, "env": "engine", "pid": 4321, "started_ms": 1_796_241_605_000,
           "webui_root": str(webui_root), "var_dir": str(tmp_path / "var-engine"), "kernel_host": "127.0.0.1",
           "kernel_port": 18299, "bridge_dir": str(tmp_path / "bridge")}
    doc.update(overrides)
    return doc


def write_marker(tmp_path: Path, content) -> Path:
    path = tmp_path / "bridge" / "control" / "kernel_current.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
    return path


@pytest.fixture
def webui(tmp_path) -> Path:
    root = tmp_path / "code" / "webui"
    root.mkdir(parents=True)
    return root


def bridge_env(tmp_path: Path) -> dict[str, str]:
    return {"DMR_BRIDGE_DIR": str(tmp_path / "bridge")}


VALUES = lambda tmp_path: {"DMR_ENV": "engine", "DMR_VAR_DIR": str(tmp_path / "var-engine"),  # noqa: E731
                           "DMR_KERNEL_HOST": "127.0.0.1", "DMR_KERNEL_PORT": "18299",
                           "DMR_BRIDGE_DIR": str(tmp_path / "bridge")}


# ---------------------------------------------------------------- probe


def test_the_candidate_bridge_dir_is_an_absolute_env_value_or_the_engine_default(tmp_path, webui):
    assert candidate_bridge_dir({"DMR_BRIDGE_DIR": " /x/y "}, webui) == Path("/x/y")
    assert candidate_bridge_dir({"DMR_BRIDGE_DIR": "relative/dir"}, webui) == tmp_path / "code" / "data" / "bit_multi"
    assert candidate_bridge_dir({}, webui) == tmp_path / "code" / "data" / "bit_multi"


def test_no_marker_file_means_not_an_engine_deployment(tmp_path, webui):
    assert probe(bridge_env(tmp_path), webui) is None
    assert probe({}, webui) is None                                            # 缺省桥接目录下也没有


def test_a_well_formed_marker_gives_the_five_variables(tmp_path, webui):
    path = write_marker(tmp_path, marker_doc(tmp_path, webui))
    found = probe(bridge_env(tmp_path), webui)
    assert found == Deployment(path, values=VALUES(tmp_path), problem=None)


def test_the_marker_in_the_default_bridge_dir_is_found_without_any_variable(tmp_path, webui):
    default_bridge = tmp_path / "code" / "data" / "bit_multi"
    path = default_bridge / "control" / "kernel_current.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(marker_doc(tmp_path, webui, bridge_dir=str(default_bridge))), encoding="utf-8")
    found = probe({}, webui)
    assert found is not None and found.problem is None
    assert found.values["DMR_BRIDGE_DIR"] == str(default_bridge)


@pytest.mark.parametrize("content, why", [
    ("{不是 JSON", "不是 JSON"),
    ("[1, 2]", "内容不是 JSON 对象"),
])
def test_a_marker_that_is_not_a_json_object_cannot_be_judged(tmp_path, webui, content, why):
    path = write_marker(tmp_path, content)
    found = probe(bridge_env(tmp_path), webui)
    assert found == Deployment(path, values={}, problem=f"部署标记 {path} 不合格：{why}")


@pytest.mark.parametrize("override, why", [
    ({"schema": 2}, "schema 是 2，应当是 1"),
    ({"schema": True}, "schema 是 True，应当是 1"),
    ({"schema": "1"}, "schema 是 '1'，应当是 1"),
    ({"env": "standin"}, "env 是 'standin'，应当是 'engine'"),
    ({"var_dir": "var-engine"}, "var_dir 不是绝对路径（'var-engine'）"),
    ({"var_dir": None}, "var_dir 不是绝对路径（None）"),
    ({"kernel_host": "10.0.0.5"}, "kernel_host 不是回环地址（'10.0.0.5'）"),
    ({"kernel_port": "18200"}, "kernel_port 不是端口号（'18200'）"),
    ({"kernel_port": 70000}, "kernel_port 不是端口号（70000）"),
    ({"kernel_port": True}, "kernel_port 不是端口号（True）"),
])
def test_each_bad_field_makes_the_marker_unjudgeable(tmp_path, webui, override, why):
    path = write_marker(tmp_path, marker_doc(tmp_path, webui, **override))
    found = probe(bridge_env(tmp_path), webui)
    assert found is not None and found.values == {}
    assert found.problem == f"部署标记 {path} 不合格：{why}"


def test_a_marker_whose_bridge_dir_is_another_directory_cannot_be_judged(tmp_path, webui):
    path = write_marker(tmp_path, marker_doc(tmp_path, webui, bridge_dir="/elsewhere/bridge"))
    found = probe(bridge_env(tmp_path), webui)
    assert found.problem == (f"部署标记 {path} 不合格：bridge_dir（'/elsewhere/bridge'）和找到标记的桥接目录 "
                             f"{tmp_path / 'bridge'} 不是同一个")


def test_a_marker_written_by_another_copy_of_the_code_cannot_be_judged(tmp_path, webui):
    other = tmp_path / "other" / "webui"
    path = write_marker(tmp_path, marker_doc(tmp_path, other))
    found = probe(bridge_env(tmp_path), webui)
    assert found.problem == f"部署标记 {path} 不合格：webui_root（'{other}'）和这份代码所在的 {webui} 不是同一个"


def test_symlinked_paths_to_the_same_directories_are_the_same(tmp_path, webui):
    link = tmp_path / "link-to-code"
    link.symlink_to(tmp_path / "code")
    write_marker(tmp_path, marker_doc(tmp_path, link / "webui"))
    found = probe(bridge_env(tmp_path), webui)
    assert found is not None and found.problem is None


def test_an_unreadable_marker_cannot_be_judged(tmp_path, webui):
    path = tmp_path / "bridge" / "control" / "kernel_current.json"
    path.mkdir(parents=True)                                                   # 读它会得到 IsADirectoryError
    found = probe(bridge_env(tmp_path), webui)
    assert found is not None and found.values == {}
    assert found.problem.startswith(f"部署标记 {path} 读不了（IsADirectoryError：")


# ---------------------------------------------------------------- resolve（P4 §5.2 的表）


def good(tmp_path: Path) -> Deployment:
    return Deployment(tmp_path / "bridge" / "control" / "kernel_current.json", values=VALUES(tmp_path))


@pytest.mark.parametrize("emergency", [True, False])
def test_without_a_marker_everything_is_as_before(emergency):
    env = {"DMR_ENV": "standin", "DMR_VAR_DIR": "/v"}
    result = resolve(None, env, emergency=emergency)
    assert result.env is env and result.warnings == () and result.notice is None and result.refusal is None


def test_emergency_with_a_good_marker_and_a_bare_terminal_uses_the_marker(tmp_path):
    result = resolve(good(tmp_path), {"HOME": "/home/x"}, emergency=True)
    assert result.refusal is None and result.warnings == ()
    assert result.env == {"HOME": "/home/x", **VALUES(tmp_path)}
    assert result.notice == f"按引擎模式的部署标记运行：运行目录 {tmp_path / 'var-engine'}，内核 127.0.0.1:18299"


def test_emergency_overrides_every_differing_variable_and_warns_once_each(tmp_path):
    env = {"DMR_ENV": "engine", "DMR_VAR_DIR": "/old/var", "DMR_KERNEL_PORT": "18200",
           "DMR_BRIDGE_DIR": str(tmp_path / "bridge") + "/"}                     # 末尾多一个 / 不算不一致
    result = resolve(good(tmp_path), env, emergency=True)
    assert result.env == VALUES(tmp_path)
    assert result.warnings == (
        f"警告：环境变量 DMR_VAR_DIR=/old/var 和部署标记不一致，按标记的 {tmp_path / 'var-engine'} 运行。",
        "警告：环境变量 DMR_KERNEL_PORT=18200 和部署标记不一致，按标记的 18299 运行。",
    )
    assert result.refusal is None


def test_emergency_refuses_when_the_terminal_names_another_environment(tmp_path):
    result = resolve(good(tmp_path), {"DMR_ENV": "standin"}, emergency=True)
    assert result.refusal == (f"部署标记说这里是引擎模式（标记文件 {tmp_path / 'bridge' / 'control' / 'kernel_current.json'}），"
                              "而环境变量 DMR_ENV=standin。本命令什么都没有做。确实已经退回替身环境的话，先删掉这个标记文件")


def test_emergency_refuses_when_the_marker_cannot_be_judged(tmp_path):
    marker = Deployment(tmp_path / "m.json", problem="部署标记 m.json 不合格：不是 JSON")
    result = resolve(marker, {}, emergency=True)
    assert result.refusal == ("部署标记 m.json 不合格：不是 JSON\n"
                              "判断不了部署模式，本命令什么都没有做；需要马上平仓请到 Binance 页面")


def test_other_commands_fill_only_the_missing_variables_and_warn_about_differences(tmp_path):
    env = {"DMR_VAR_DIR": "/old/var", "DMR_KERNEL_HOST": "  "}                 # 空白等于没给
    result = resolve(good(tmp_path), env, emergency=False)
    assert result.env == {**VALUES(tmp_path), "DMR_VAR_DIR": "/old/var"}
    assert result.warnings == (
        f"警告：环境变量 DMR_VAR_DIR=/old/var 和部署标记不一致（标记是 {tmp_path / 'var-engine'}），按环境变量运行。",)
    assert result.notice is None and result.refusal is None


def test_other_commands_follow_another_environment_with_one_warning(tmp_path):
    env = {"DMR_ENV": "standin"}
    result = resolve(good(tmp_path), env, emergency=False)
    assert result.env is env and result.refusal is None
    assert result.warnings == (f"警告：部署标记说这里是引擎模式（标记文件 {tmp_path / 'bridge' / 'control' / 'kernel_current.json'}），"
                               "而环境变量 DMR_ENV=standin：按环境变量运行。",)


def test_other_commands_follow_the_environment_when_the_marker_cannot_be_judged(tmp_path):
    env = {"DMR_VAR_DIR": "/v"}
    result = resolve(Deployment(tmp_path / "m.json", problem="部署标记 m.json 不合格：不是 JSON"), env, emergency=False)
    assert result.env is env and result.refusal is None
    assert result.warnings == ("警告：部署标记 m.json 不合格：不是 JSON；判断不了部署模式，按环境变量运行。",)


# ---------------------------------------------------------------- main 什么时候探测


def run_status(env: dict[str, str], **kwargs):
    seen = []

    def factory(settings):
        seen.append(settings)
        return FakeTransport([json_response(500, {"code": "x", "message": "测试不关心答复"})])

    out, err = StringIO(), StringIO()
    code = main(["status"], env=env, transport_factory=factory, stdout=out, stderr=err, **kwargs)
    return code, seen, out.getvalue(), err.getvalue()


def write_real_marker(tmp_path: Path) -> None:
    """这份代码的 webui 根（``cli.main.WEBUI_ROOT``）写进标记，``probe`` 才认。"""
    write_marker(tmp_path, marker_doc(tmp_path, WEBUI_ROOT))
    token = tmp_path / "var-engine" / "kernel" / "local.token"
    token.parent.mkdir(parents=True)
    token.write_text("t" * 43 + "\n", encoding="utf-8")


def test_main_with_an_explicit_env_and_no_probe_never_reads_a_marker(tmp_path):
    write_real_marker(tmp_path)
    code, seen, _, err = run_status({**bridge_env(tmp_path), "DMR_VAR_DIR": str(tmp_path / "var-engine")})
    assert [s.environment.value for s in seen] == ["standin"]                 # 照环境变量：缺省是替身
    assert "部署标记" not in err


def test_main_with_a_probe_fills_the_terminal_from_the_marker_for_status(tmp_path):
    write_real_marker(tmp_path)
    code, seen, _, err = run_status(bridge_env(tmp_path), deployment_probe=deployment.probe)
    assert len(seen) == 1
    settings = seen[0]
    assert (settings.environment.value, settings.var_dir, settings.kernel_port, settings.bridge_dir) == (
        "engine", tmp_path / "var-engine", 18299, tmp_path / "bridge")
    assert "部署标记" not in err                                              # 没有不一致，不打印


def test_main_status_follows_a_terminal_that_names_another_environment(tmp_path):
    write_real_marker(tmp_path)
    code, seen, _, err = run_status({**bridge_env(tmp_path), "DMR_ENV": "standin",
                                     "DMR_VAR_DIR": str(tmp_path / "var-engine")},
                                    deployment_probe=deployment.probe)
    assert [s.environment.value for s in seen] == ["standin"]
    assert "而环境变量 DMR_ENV=standin：按环境变量运行" in err


def test_main_status_runs_on_the_environment_when_the_marker_is_broken(tmp_path):
    write_marker(tmp_path, "{坏的")
    token = tmp_path / "var" / "kernel" / "local.token"
    token.parent.mkdir(parents=True)
    token.write_text("t" * 43 + "\n", encoding="utf-8")
    code, seen, _, err = run_status({**bridge_env(tmp_path), "DMR_VAR_DIR": str(tmp_path / "var")},
                                    deployment_probe=deployment.probe)
    assert [s.var_dir for s in seen] == [tmp_path / "var"]
    assert "不合格：不是 JSON；判断不了部署模式，按环境变量运行。" in err


def test_the_probe_is_called_with_the_terminal_environment_and_this_codes_root(tmp_path):
    calls = []

    def spy(environ, root):
        calls.append((dict(environ), root))
        return None

    token = tmp_path / "var" / "kernel" / "local.token"
    token.parent.mkdir(parents=True)
    token.write_text("t" * 43 + "\n", encoding="utf-8")
    env = {"DMR_VAR_DIR": str(tmp_path / "var")}
    code, seen, _, err = run_status(env, deployment_probe=spy)
    assert calls == [(env, WEBUI_ROOT)]
    assert [s.environment.value for s in seen] == ["standin"] and err.count("部署标记") == 0


# ---------------------------------------------------------------- X1 §4：第六个变量（应急平仓通道开关；X1k 追加）

RESCUE_BAD_WARNING = "警告：部署标记里的应急平仓通道单元名不合格，按没有通道处理"


@pytest.mark.parametrize("unit", ["manual", "dmr-engine-rescue.service"])
def test_a_good_rescue_unit_in_the_marker_becomes_the_sixth_variable(tmp_path, webui, unit):
    path = write_marker(tmp_path, marker_doc(tmp_path, webui, rescue_unit=unit))
    found = probe(bridge_env(tmp_path), webui)
    assert found == Deployment(path, values={**VALUES(tmp_path), "DMR_ENGINE_RESCUE_UNIT": unit}, problem=None)
    resolution = resolve(found, {}, emergency=True)
    assert resolution.env["DMR_ENGINE_RESCUE_UNIT"] == unit and resolution.warnings == ()


@pytest.mark.parametrize("extra", [{}, {"rescue_unit": None}])
def test_no_rescue_unit_or_null_means_no_sixth_variable_and_the_marker_stays_good(tmp_path, webui, extra):
    path = write_marker(tmp_path, marker_doc(tmp_path, webui, **extra))
    found = probe(bridge_env(tmp_path), webui)
    assert found == Deployment(path, values=VALUES(tmp_path), problem=None)
    assert found.notes == ()


@pytest.mark.parametrize("bad", ["dmr-engine.service", 17, "", ["dmr-engine-rescue.service"], "MANUAL"])
def test_a_bad_rescue_unit_is_dropped_with_a_warning_and_no_problem(tmp_path, webui, bad):
    path = write_marker(tmp_path, marker_doc(tmp_path, webui, rescue_unit=bad))
    found = probe(bridge_env(tmp_path), webui)
    assert found.problem is None and found.path == path
    assert found.values == VALUES(tmp_path)
    resolution = resolve(found, {}, emergency=True)
    assert RESCUE_BAD_WARNING in resolution.warnings and resolution.refusal is None
    assert "DMR_ENGINE_RESCUE_UNIT" not in resolution.env


def test_emergency_uses_the_markers_rescue_unit_over_the_terminal_with_a_warning(tmp_path, webui):
    write_marker(tmp_path, marker_doc(tmp_path, webui, rescue_unit="dmr-engine-rescue.service"))
    found = probe(bridge_env(tmp_path), webui)
    resolution = resolve(found, {**bridge_env(tmp_path), "DMR_ENGINE_RESCUE_UNIT": "manual"}, emergency=True)
    assert resolution.env["DMR_ENGINE_RESCUE_UNIT"] == "dmr-engine-rescue.service"
    assert resolution.warnings == ("警告：环境变量 DMR_ENGINE_RESCUE_UNIT=manual 和部署标记不一致，"
                                   "按标记的 dmr-engine-rescue.service 运行。",)


def test_emergency_ignores_a_terminal_rescue_unit_when_the_marker_has_none(tmp_path, webui):
    write_marker(tmp_path, marker_doc(tmp_path, webui))
    found = probe(bridge_env(tmp_path), webui)
    resolution = resolve(found, {**bridge_env(tmp_path), "DMR_ENGINE_RESCUE_UNIT": "manual"}, emergency=True)
    assert "DMR_ENGINE_RESCUE_UNIT" not in resolution.env and resolution.warnings == ()


def test_the_command_line_settings_get_the_same_rescue_unit_as_the_kernel(tmp_path, webui):
    from dmr_kernel.settings import load_settings

    write_marker(tmp_path, marker_doc(tmp_path, webui, rescue_unit="manual"))
    resolution = resolve(probe(bridge_env(tmp_path), webui), {}, emergency=True)
    settings = load_settings(resolution.env, webui_root=webui)
    assert settings.engine_rescue_unit == "manual" and settings.engine_mode
