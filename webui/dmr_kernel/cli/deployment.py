"""部署标记的探测（第 7 层 cli；P4 §5.2）：不靠环境变量认出「这台机器上的这套代码是按引擎模式部署的」。

引擎模式的内核每次启动时在桥接目录里写 ``control/kernel_current.json``（内核一侧是 ``bridge`` 包的
``write_kernel_pointer``）。操作员在普通终端里直接敲命令行时没有 ``DMR_ENV``，环境会按替身算；这里读那个文件，
把运行目录、内核地址、桥接目录交给 ``load_settings``，终端里一个 ``DMR_*`` 变量都不用设。

本模块受 ``tests/unit/cli/test_cli_entry.py`` 对 ``cli/*.py`` 的两条规则管：只导入标准库和 ``dmr_kernel.settings``
（所以不导入 ``bridge`` 包，自己读 JSON、自己拼路径，键名和内核一侧各写一份）；源文件里不提引擎的数据文件的名字。

- ``probe(environ, webui_root)``：返回 ``None``（没有标记，不是引擎模式的部署，一切照旧）或 ``Deployment``
  （``problem`` 非空 = 标记在但判断不了；否则 ``values`` 是五个环境变量（标记带通道开关时多第六、第七个））。
- ``resolve(deployment, environ, emergency=…)``：按 P4 §5.2 的表决定用哪份环境变量、打印哪些警告、要不要拒绝。
  纯函数，不读文件、不打印。
"""
from __future__ import annotations

import ipaddress
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from dmr_kernel.settings import RESCUE_SCOPES, RESCUE_UNIT_MANUAL, RESCUE_UNIT_RE  # X1 §4：和内核共用单元名的规则

__all__ = ["KERNEL_POINTER_FILE", "VARIABLES", "Deployment", "Resolution", "candidate_bridge_dir", "probe", "resolve"]

KERNEL_POINTER_FILE = "kernel_current.json"   # 和内核一侧 bridge.KERNEL_POINTER_FILE 相同
SCHEMA = 1
VARIABLES = ("DMR_ENV", "DMR_VAR_DIR", "DMR_KERNEL_HOST", "DMR_KERNEL_PORT", "DMR_BRIDGE_DIR")
_PATH_VARIABLES = ("DMR_VAR_DIR", "DMR_BRIDGE_DIR")
REFUSE_TAIL_PROBLEM = "判断不了部署模式，本命令什么都没有做；需要马上平仓请到 Binance 页面"


@dataclass(frozen=True)
class Deployment:
    """探测到的部署标记。``path`` 是标记文件；``problem`` 非空时 ``values`` 是空的。"""

    path: Path
    values: dict[str, str] = field(default_factory=dict)
    problem: str | None = None
    notes: tuple[str, ...] = ()   # X1 §4：标记合格、但有一项要警告（应急平仓通道单元名不合格）；resolve 把它放进 warnings


@dataclass(frozen=True)
class Resolution:
    """``resolve`` 的结论：``env`` 交给 ``load_settings``；``warnings``、``notice`` 打到标准错误；``refusal`` 非空 = 拒绝执行。"""

    env: Mapping[str, str]
    warnings: tuple[str, ...] = ()
    notice: str | None = None
    refusal: str | None = None


def candidate_bridge_dir(environ: Mapping[str, str], webui_root: Path) -> Path:
    """候选桥接目录：环境里的 ``DMR_BRIDGE_DIR``（是绝对路径才用），否则 ``<webui 根的上一级>/data/bit_multi``
    （引擎的缺省桥接目录，也是 ``load_settings`` 在引擎模式下的缺省）。"""
    raw = str(environ.get("DMR_BRIDGE_DIR", "") or "").strip()
    if raw and os.path.isabs(raw):
        return Path(raw)
    return Path(webui_root).parent / "data" / "bit_multi"


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _same_dir(a: str | os.PathLike[str], b: str | os.PathLike[str]) -> bool:
    return os.path.realpath(os.fspath(a)) == os.path.realpath(os.fspath(b))


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def probe(environ: Mapping[str, str], webui_root: Path) -> Deployment | None:
    """读候选桥接目录下的 ``control/kernel_current.json``。不抛异常。"""
    bridge = candidate_bridge_dir(environ, webui_root)
    path = bridge / "control" / KERNEL_POINTER_FILE
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return Deployment(path, problem=f"部署标记 {path} 读不了（{type(exc).__name__}：{exc.strerror or exc}）")
    try:
        return _with_rescue_unit(_check(path, bridge, Path(webui_root), raw), raw)
    except Exception as exc:  # noqa: BLE001 - 探测本身出错也只是「判断不了」，不让它变成别的错误
        return Deployment(path, problem=f"部署标记 {path} 检查时出错（{type(exc).__name__}）")


def _check(path: Path, bridge: Path, webui_root: Path, raw: bytes) -> Deployment:
    def bad(why: str) -> Deployment:
        return Deployment(path, problem=f"部署标记 {path} 不合格：{why}")

    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return bad("不是 JSON")
    if not isinstance(data, dict):
        return bad("内容不是 JSON 对象")
    if not _is_int(data.get("schema")) or data.get("schema") != SCHEMA:
        return bad(f"schema 是 {data.get('schema')!r}，应当是 {SCHEMA}")
    if data.get("env") != "engine":
        return bad(f"env 是 {data.get('env')!r}，应当是 'engine'")
    var_dir = data.get("var_dir")
    if not isinstance(var_dir, str) or not os.path.isabs(var_dir):
        return bad(f"var_dir 不是绝对路径（{var_dir!r}）")
    host, port = data.get("kernel_host"), data.get("kernel_port")
    if not isinstance(host, str) or not _is_loopback(host):
        return bad(f"kernel_host 不是回环地址（{host!r}）")
    if not _is_int(port) or not 0 < port < 65536:
        return bad(f"kernel_port 不是端口号（{port!r}）")
    bridge_dir = data.get("bridge_dir")
    if not isinstance(bridge_dir, str) or not os.path.isabs(bridge_dir) or not _same_dir(bridge_dir, bridge):
        return bad(f"bridge_dir（{bridge_dir!r}）和找到标记的桥接目录 {bridge} 不是同一个")
    root = data.get("webui_root")
    if not isinstance(root, str) or not os.path.isabs(root) or not _same_dir(root, webui_root):
        return bad(f"webui_root（{root!r}）和这份代码所在的 {webui_root} 不是同一个")
    return Deployment(path, values={"DMR_ENV": "engine", "DMR_VAR_DIR": var_dir, "DMR_KERNEL_HOST": host,
                                    "DMR_KERNEL_PORT": str(port), "DMR_BRIDGE_DIR": bridge_dir})


RESCUE_VARIABLE = "DMR_ENGINE_RESCUE_UNIT"   # X1 §4：第六个变量
RESCUE_UNIT_KEY = "rescue_unit"
RESCUE_UNIT_BAD = "警告：部署标记里的应急平仓通道单元名不合格，按没有通道处理"
RESCUE_SCOPE_VARIABLE = "DMR_ENGINE_RESCUE_SCOPE"   # 方案 A：第七个变量
RESCUE_SCOPE_KEY = "rescue_scope"
RESCUE_SCOPE_BAD = "警告：部署标记里的应急平仓通道范围不合格，按没有通道处理"


def _with_rescue_unit(found: Deployment, raw: bytes) -> Deployment:
    """X1 §4：标记合格时再看 ``rescue_unit``。没有这个键（X1 之前写的标记）或是 null → 没设，标记照样合格；值是 manual
    或匹配 ``RESCUE_UNIT_RE`` → 第六个变量；别的值 → 当没设，加一行警告（不让它变成启动配置错误把应急命令挡住）。"""
    if found.problem:
        return found
    data = json.loads(raw.decode("utf-8"))
    unit = data.get(RESCUE_UNIT_KEY)
    if unit is None:
        return found
    if isinstance(unit, str) and (unit == RESCUE_UNIT_MANUAL or RESCUE_UNIT_RE.fullmatch(unit)):
        scope = data.get(RESCUE_SCOPE_KEY)
        if scope is None:
            return Deployment(found.path, values={**found.values, RESCUE_VARIABLE: unit})
        if isinstance(scope, str) and scope in RESCUE_SCOPES:
            return Deployment(found.path, values={**found.values, RESCUE_VARIABLE: unit, RESCUE_SCOPE_VARIABLE: scope})
        return Deployment(found.path, values=dict(found.values), notes=(RESCUE_SCOPE_BAD,))
    return Deployment(found.path, values=dict(found.values), notes=(RESCUE_UNIT_BAD,))


def _given(environ: Mapping[str, str], name: str) -> str | None:
    """环境里给了这个变量（去掉首尾空白后非空）就是它的值，否则 None（和 ``load_settings`` 一样，空值等于没给）。"""
    value = str(environ.get(name, "") or "").strip()
    return value or None


def _differs(name: str, given: str, marked: str) -> bool:
    if name in _PATH_VARIABLES:
        return os.path.normpath(given) != os.path.normpath(marked)
    return given != marked


def resolve(deployment: Deployment | None, environ: Mapping[str, str], *, emergency: bool) -> Resolution:
    """P4 §5.2 的表。``emergency`` 为真 = 子命令是 ``emergency close``。"""
    if deployment is None:
        return Resolution(environ)
    if deployment.problem:
        if emergency:
            return Resolution(environ, refusal=f"{deployment.problem}\n{REFUSE_TAIL_PROBLEM}")
        return Resolution(environ, warnings=(f"警告：{deployment.problem}；判断不了部署模式，按环境变量运行。",))
    values = deployment.values
    env_given = _given(environ, "DMR_ENV")
    if env_given is not None and env_given != "engine":
        if emergency:
            return Resolution(environ, refusal=(
                f"部署标记说这里是引擎模式（标记文件 {deployment.path}），而环境变量 DMR_ENV={env_given}。"
                "本命令什么都没有做。确实已经退回替身环境的话，先删掉这个标记文件"))
        return Resolution(environ, warnings=(
            f"警告：部署标记说这里是引擎模式（标记文件 {deployment.path}），而环境变量 DMR_ENV={env_given}：按环境变量运行。",))
    merged = dict(environ)
    warnings: list[str] = []
    for name in VARIABLES:
        marked, given = values[name], _given(environ, name)
        if emergency:  # P4-D28：应急时五个变量一律用标记里的
            if given is not None and _differs(name, given, marked):
                warnings.append(f"警告：环境变量 {name}={given} 和部署标记不一致，按标记的 {marked} 运行。")
            merged[name] = marked
        elif given is None:
            merged[name] = marked
        elif _differs(name, given, marked):
            warnings.append(f"警告：环境变量 {name}={given} 和部署标记不一致（标记是 {marked}），按环境变量运行。")
    # X1 §4：第六个变量（应急平仓通道开关）。标记里没有它时，应急命令不用终端环境里的值（和 P4 做完时一样不带开关）
    warnings.extend(deployment.notes)
    rescue_marked, rescue_given = values.get(RESCUE_VARIABLE), _given(environ, RESCUE_VARIABLE)
    if emergency and rescue_marked is None:
        merged.pop(RESCUE_VARIABLE, None)
    elif emergency:
        if rescue_given is not None and rescue_given != rescue_marked:
            warnings.append(f"警告：环境变量 {RESCUE_VARIABLE}={rescue_given} 和部署标记不一致，按标记的 {rescue_marked} 运行。")
        merged[RESCUE_VARIABLE] = rescue_marked
    elif rescue_marked is not None and rescue_given is None:
        merged[RESCUE_VARIABLE] = rescue_marked
    elif rescue_marked is not None and rescue_given != rescue_marked:
        warnings.append(f"警告：环境变量 {RESCUE_VARIABLE}={rescue_given} 和部署标记不一致（标记是 {rescue_marked}），"
                        "按环境变量运行。")
    scope_marked, scope_given = values.get(RESCUE_SCOPE_VARIABLE), _given(environ, RESCUE_SCOPE_VARIABLE)
    if emergency and scope_marked is None:
        merged.pop(RESCUE_SCOPE_VARIABLE, None)
    elif emergency:
        if scope_given is not None and scope_given != scope_marked:
            warnings.append(f"警告：环境变量 {RESCUE_SCOPE_VARIABLE}={scope_given} 和部署标记不一致，按标记的 {scope_marked} 运行。")
        merged[RESCUE_SCOPE_VARIABLE] = scope_marked
    elif scope_marked is not None and scope_given is None:
        merged[RESCUE_SCOPE_VARIABLE] = scope_marked
    elif scope_marked is not None and scope_given != scope_marked:
        warnings.append(f"警告：环境变量 {RESCUE_SCOPE_VARIABLE}={scope_given} 和部署标记不一致（标记是 {scope_marked}），"
                        "按环境变量运行。")
    notice = None
    if emergency:
        notice = (f"按引擎模式的部署标记运行：运行目录 {values['DMR_VAR_DIR']}，"
                  f"内核 {values['DMR_KERNEL_HOST']}:{values['DMR_KERNEL_PORT']}")
    return Resolution(merged, warnings=tuple(warnings), notice=notice)
