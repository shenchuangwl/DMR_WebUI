"""部署标记 ``control/kernel_current.json``（P4 §5.2、§13 M1）：内核一侧的写法。

内容恰好九个键（不放内核的启动编号）；同目录临时文件 + 改名的原子写；写不成时把异常交给调用方、原来的文件不动。
最后一条拿命令行一侧的 ``cli.deployment.probe`` 读内核写出的标记：两边的键名各写一份，这一条钉住它们对得上。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from bridge_kit import make_bridge_dirs
from dmr_kernel import bridge
from dmr_kernel.bridge import KERNEL_POINTER_FILE, bridge_layout, kernel_pointer_path, write_kernel_pointer
from dmr_kernel.bridge import writer as writer_module
from dmr_kernel.cli import deployment
from dmr_kernel.settings import load_settings

NOW = 1_796_241_605_000
KEYS = ["schema", "env", "pid", "started_ms", "webui_root", "var_dir", "kernel_host", "kernel_port", "bridge_dir"]


def engine_settings(tmp_path: Path, **env: str):
    values = {"DMR_ENV": "engine", "DMR_VAR_DIR": str(tmp_path / "var-engine"), "DMR_BRIDGE_DIR": str(tmp_path / "bridge"),
              "DMR_KERNEL_PORT": "18299"}
    values.update(env)
    return load_settings(values, webui_root=tmp_path / "webui")


def test_the_marker_path_is_under_control(tmp_path):
    layout = bridge_layout(tmp_path / "bridge")
    assert KERNEL_POINTER_FILE == "kernel_current.json"
    assert kernel_pointer_path(layout) == tmp_path / "bridge" / "control" / "kernel_current.json"
    assert not kernel_pointer_path(layout).exists()          # 纯函数：不建任何东西


def test_the_marker_holds_exactly_nine_keys_without_a_boot_id(tmp_path):
    layout = bridge_layout(make_bridge_dirs(tmp_path / "bridge"))
    path = write_kernel_pointer(layout, engine_settings(tmp_path), 4321, NOW)

    assert path == tmp_path / "bridge" / "control" / "kernel_current.json"
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    assert list(data) == KEYS
    assert "kernel_boot_id" not in raw                        # §13 M1
    assert data == {"schema": 1, "env": "engine", "pid": 4321, "started_ms": NOW,
                    "webui_root": str(tmp_path / "webui"), "var_dir": str(tmp_path / "var-engine"),
                    "kernel_host": "127.0.0.1", "kernel_port": 18299, "bridge_dir": str(tmp_path / "bridge")}


def test_a_relative_var_dir_is_written_as_the_absolute_path_the_kernel_uses(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    layout = bridge_layout(make_bridge_dirs(tmp_path / "bridge"))
    write_kernel_pointer(layout, engine_settings(tmp_path, DMR_VAR_DIR="rel/var"), 1, NOW)
    data = json.loads(kernel_pointer_path(layout).read_text(encoding="utf-8"))
    assert data["var_dir"] == str(tmp_path / "rel" / "var")


def test_a_later_start_replaces_the_marker_and_leaves_no_temporary_file(tmp_path):
    layout = bridge_layout(make_bridge_dirs(tmp_path / "bridge"))
    write_kernel_pointer(layout, engine_settings(tmp_path), 1, NOW)
    write_kernel_pointer(layout, engine_settings(tmp_path, DMR_KERNEL_PORT="18300"), 2, NOW + 60_000)

    data = json.loads(kernel_pointer_path(layout).read_text(encoding="utf-8"))
    assert (data["pid"], data["started_ms"], data["kernel_port"]) == (2, NOW + 60_000, 18300)
    assert sorted(os.listdir(layout.control)) == ["acks", "commands", "kernel_current.json"]


def test_the_write_is_atomic_so_a_failed_rename_keeps_the_previous_marker(tmp_path, monkeypatch):
    layout = bridge_layout(make_bridge_dirs(tmp_path / "bridge"))
    write_kernel_pointer(layout, engine_settings(tmp_path), 1, NOW)
    before = kernel_pointer_path(layout).read_bytes()

    def refuse(src, dst):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(writer_module.os, "replace", refuse)
    with pytest.raises(OSError, match="No space left on device"):
        write_kernel_pointer(layout, engine_settings(tmp_path), 2, NOW + 1)
    assert kernel_pointer_path(layout).read_bytes() == before                   # 原来的标记一个字节没变
    assert sorted(os.listdir(layout.control)) == ["acks", "commands", "kernel_current.json"]   # 临时文件已删


def test_a_marker_path_that_cannot_be_replaced_is_reported_to_the_caller(tmp_path):
    layout = bridge_layout(make_bridge_dirs(tmp_path / "bridge"))
    kernel_pointer_path(layout).mkdir()                                         # 同名的目录占着：改名一定失败
    with pytest.raises(OSError):
        write_kernel_pointer(layout, engine_settings(tmp_path), 1, NOW)
    assert kernel_pointer_path(layout).is_dir()
    assert sorted(os.listdir(layout.control)) == ["acks", "commands", "kernel_current.json"]


def test_the_command_line_probe_accepts_what_the_kernel_writes(tmp_path):
    """两边的键名各写一份：内核写的标记，命令行读出来是合格的，五个变量的值就是内核的设置。"""
    settings = engine_settings(tmp_path)
    layout = bridge_layout(make_bridge_dirs(tmp_path / "bridge"))
    write_kernel_pointer(layout, settings, 1, NOW)

    found = deployment.probe({"DMR_BRIDGE_DIR": str(tmp_path / "bridge")}, tmp_path / "webui")
    assert found is not None and found.problem is None
    assert found.path == kernel_pointer_path(layout)
    assert found.values == {"DMR_ENV": "engine", "DMR_VAR_DIR": str(tmp_path / "var-engine"),
                            "DMR_KERNEL_HOST": "127.0.0.1", "DMR_KERNEL_PORT": "18299",
                            "DMR_BRIDGE_DIR": str(tmp_path / "bridge")}
    again = load_settings(found.values, webui_root=tmp_path / "webui")
    assert (again.var_dir, again.kernel_port, again.bridge_dir, again.engine_mode) == (
        settings.var_dir, settings.kernel_port, settings.bridge_dir, True)
    assert deployment.KERNEL_POINTER_FILE == bridge.KERNEL_POINTER_FILE


# ---------------------------------------------------------------- X1 §4：开关设了时标记多一个键（X1k 追加）


@pytest.mark.parametrize("unit", ["manual", "dmr-engine-rescue.service"])
def test_with_the_rescue_switch_the_marker_carries_rescue_unit_and_the_probe_reads_it(tmp_path, unit):
    bridge_dir = tmp_path / "data" / "bit_multi"                      # 单元名档只认缺省的桥接目录
    layout = bridge_layout(make_bridge_dirs(bridge_dir))
    settings = engine_settings(tmp_path, DMR_BRIDGE_DIR=str(bridge_dir), DMR_ENGINE_RESCUE_UNIT=unit)
    write_kernel_pointer(layout, settings, 1, NOW)

    data = json.loads(kernel_pointer_path(layout).read_text(encoding="utf-8"))
    assert list(data) == KEYS + ["rescue_unit"] and data["rescue_unit"] == unit
    found = deployment.probe({"DMR_BRIDGE_DIR": str(bridge_dir)}, tmp_path / "webui")
    assert found is not None and found.problem is None
    assert found.values["DMR_ENGINE_RESCUE_UNIT"] == unit
    assert load_settings(found.values, webui_root=tmp_path / "webui").engine_rescue_unit == unit


def test_without_the_rescue_switch_the_marker_keeps_exactly_nine_keys(tmp_path):
    layout = bridge_layout(make_bridge_dirs(tmp_path / "bridge"))
    write_kernel_pointer(layout, engine_settings(tmp_path), 1, NOW)
    assert list(json.loads(kernel_pointer_path(layout).read_text(encoding="utf-8"))) == KEYS
