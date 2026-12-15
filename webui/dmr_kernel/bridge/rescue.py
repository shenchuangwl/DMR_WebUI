"""应急平仓通道的内核一侧（第 4 层 bridge；引擎模式专用，P4 补充约定 X1 §3）。

引擎进程不在时，平掉此仓、部分平仓、一键全平三种平仓指令改由「应急平仓通道」执行：它是引擎入口之外的另一个进程
（``bit/bit_multi_rescue.py``，跑在自己的服务单元里：用户级或系统级，见 ``DMR_ENGINE_RESCUE_SCOPE``），复用引擎的 ``CommandRunner``，只收这三种指令、只减仓，
和引擎抢同一把进程锁。内核仍然不持密钥、不下单；这里只做四件事：

1. 判断引擎的四种状态（``engine_state``：alive / starting / dead / unknown）和通道的状态（``rescue_phase``：读通道自己写的
   ``<桥接目录>/rescue_current.json``）；
2. 引擎不在时按 §3.3 的步骤决定指令交给谁（``RescueChannel.prepare``）、等回执时看执行方还在不在（``wait_ack``）；
3. 需要时执行**唯一一条**外部命令，两种写死的形态之一（由部署的 ``DMR_ENGINE_RESCUE_SCOPE`` 决定，运行期不变）：
   ``systemctl --user start --no-block <通道单元>``，或系统级时 ``systemctl --no-ask-password start --no-block <通道单元>``
   （``start_unit``）；
4. 给 ``/state`` 一份通道的视图（``view``），给启动、切换一句拒绝文字（``blocking``）。

本文件是整个内核里唯一导入 ``subprocess`` 的地方。测试里执行不了真的启动命令，三道（§3.2）：

- ``RescueChannel`` 的 ``run``、``start_unit`` 的 ``run`` 没有缺省值；真的那个只由装配层经模块名传入
  （``rescue.real_systemctl_run``）；
- ``real_systemctl_run`` 自己先看进程环境：``DMR_WEBUI_NO_NETWORK`` 或 ``DMR_WEBUI_E2E`` 是 ``"1"`` 就抛 ``RuntimeError``；
- ``tests/conftest.py`` 末尾的自动夹具把 ``real_systemctl_run`` 换成一调就让测试失败的函数。

不导入引擎的任何模块；通道状态文件的形状照 X1 §2.7。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from dmr_kernel.bridge import ENGINE_LOST_MS
from dmr_kernel.core.types import AlertLevel
from dmr_kernel.ledger import repo_audit
from dmr_kernel.ledger.engine_reader import EngineLedgerUnavailable, read_pointer
from dmr_kernel.settings import RESCUE_SCOPES, RESCUE_UNIT_MANUAL, RESCUE_UNIT_RE

log = logging.getLogger(__name__)

__all__ = [
    "ENGINE_CMD_MARK", "RESCUE_CMD_MARK", "RESCUE_REASONS", "RESCUE_STATUS_FILE", "EngineBeat", "RescueChannel",
    "RescuePlan", "beat_of", "cmdline_of", "engine_state", "pid_alive", "pointer_boot_id", "read_rescue_status",
    "real_systemctl_run", "recently_beat", "rescue_phase", "start_unit",
]

RESCUE_STATUS_FILE, ENGINE_CMD_MARK, RESCUE_CMD_MARK = "rescue_current.json", "bit_multi_main", "bit_multi_rescue"
RESCUE_FRESH_MS = 20_000            # 状态文件的心跳超过这么久：通道不算在运行（通道从拿锁之前起就每 5 秒写一次）
RESCUE_LOOP_STALE_MS = 30_000       # state 是 ready 而 loop_ms 超过这么久：通道卡住了，不往里写指令
RESCUE_BUSY_STALE_MS = 300_000      # state 是 busy 而 loop_ms 超过这么久：也算卡住（§11 V5 (a)）
RESCUE_ENGINE_GRACE_MS = 45_000     # 引擎进程不在、账本心跳却在这么久之内：「刚死」，先等服务管理器把它拉回来
RESCUE_ENGINE_SETTLE_S = 45.0       # 一次准备里等「启动中 / 刚死」的引擎，最多这么久
RESCUE_ENGINE_STARTING_MAX_MS = 120_000   # 进程在、心跳一直没动超过这么久：不再算「启动中」，照 P4 当作活着（卡住的引擎）
RESCUE_START_TIMEOUT_S = 90.0       # 从启动通道到通道就绪，最多等这么久（含通道等锁的 30 秒）
RESCUE_RELAUNCH_S, RESCUE_LAUNCH_MAX = 45.0, 2      # 这么久还看不到通道的状态文件才再启动一次；一次准备里最多 2 次
RESCUE_ACK_SLICE_S, SYSTEMCTL_TIMEOUT_S = 5.0, 10.0  # 等回执时每隔这么久看一眼执行方还在不在；启动命令的时限
RESCUE_LOCK_SETTLE_S = 5.0          # 通道报 lock_busy / engine_running 之后，再等这么久看引擎是不是活了
RESCUE_VIEW_CACHE_MS = 1000         # view 的结果缓存这么久
RESCUE_LINE_MAX = 200               # R1 里 systemctl 输出的第一行最多这么多字
SYSTEMCTL_SEARCH_PATH = "/usr/bin:/bin"
RUNNING_STATES = ("starting", "ready", "busy")
LOCK_REASONS = ("lock_busy", "engine_running")
EXIT_INTERRUPTED = 130

# §3.4 R4 的原因中文；lock_file_error、interrupted 是 §11 V8、V9 补的（都当作「通道没起来」）。不认识的码原样显示
RESCUE_REASONS: dict[str, str] = {
    "lock_busy": "引擎的进程锁一直被占着（引擎正在启动或卡住）",
    "engine_running": "引擎正在运行",
    "pointer_unreadable": "读不到引擎的指向文件",
    "legacy_entry_running": "旧的交易入口正在运行",
    "bridge_unwritable": "桥接目录写不了",
    "ledger_missing": "引擎账本读不到或写不了",
    "ledger_unavailable": "引擎账本读不到或写不了",
    "exchange_unreachable": "连不上交易所",
    "no_exchange_client": "建不出交易所客户端（请检查密钥）",
    "internal_error": "内部错误，见引擎日志",
    "lock_file_error": "引擎的进程锁文件或它所在的目录打不开，通道没有起来",
    "interrupted": "通道在准备就绪之前被要求停止，没有起来",
}

_TAIL = "需要马上平仓请在 Binance 页面上操作"
R1_TEXT = "引擎没在运行，应急平仓通道启动失败（{line}），指令没有发出。请联系项目总开发师；" + _TAIL
R2_TEXT = "引擎没在运行，应急平仓通道 {seconds} 秒内没有就绪（{last}），指令没有发出。请稍后重试或联系项目总开发师；" + _TAIL
R3_TEXT = ("引擎没在运行，应急平仓通道也没有在运行（本机设为手动启动），指令没有发出。"
           "请项目总开发师在主机上启动应急平仓通道后重试；" + _TAIL)
R4_TEXT = "引擎没在运行，应急平仓通道启动后退出：{reason}，指令没有发出。" + _TAIL
R5_TEXT = "引擎没在运行，应急平仓通道在运行但没有响应，指令没有发出。请联系项目总开发师（停掉通道单元后重试）；" + _TAIL
R6_TEXT = ("引擎进程占着锁，但还没有开始执行指令（正在启动或卡住），应急平仓通道拿不到锁，指令没有发出。"
           "请一两分钟后重试；一直这样请联系项目总开发师，" + _TAIL)
NO_RUN_LINE = "没有可用的启动命令"
NO_SYSTEMCTL_LINE = "找不到 systemctl"
SCOPE_BAD_LINE = "通道范围不合格，没有执行启动命令"
# §11 V11 (1)（改 V3 (b)）：执行方在等回执期间没了、指令已经过期：内核读不到引擎账本的 command_log，断定不了执行没执行
EXPIRED_ENGINE_TEXT = "指令已经过期；引擎在等回执期间停止，这条指令可能已经执行了一部分：请到持仓页和 Binance 页面核对"
EXPIRED_CHANNEL_TEXT = ("指令已经过期；应急平仓通道在等回执期间退出，这条指令可能已经执行了一部分："
                        "请到持仓页和 Binance 页面核对")
# §11 V11 (3)：prepare 自己出异常时退回 P4 的路，另发这条告警
PREPARE_ERROR_TEXT = ("应急平仓通道的判断出错（{kind}），平仓指令已照原路交给引擎；引擎不在时这条指令不会执行，"
                      "请联系项目总开发师")
# §11 V15 (1)（FR2-K-S3）：引擎那条路在等回执期间回退、通道没能就绪时，engine_rescue_failed 用这一句，不用以「指令没有发出」
# 结尾的 R 句子（这时指令已经在目录里）。{reason} 是下面几句短的原因之一
FALLBACK_FAILED_TEXT = "平仓指令已经写出、交给引擎；应急平仓通道没能起来（{reason}），结果以操作记录为准，请先看持仓页"
LAUNCH_FAILED_REASON = "启动失败：{line}"           # R1
NOT_READY_REASON = "{seconds} 秒内没有就绪：{last}"   # R2
EXITED_REASON = "启动后退出：{reason}"              # R4
STUCK_REASON = "在运行但没有响应"                   # R5
LOCK_REASON = "拿不到引擎的进程锁"                   # R6
# §11 V17 (1)（FR3-K-S1 / R2）：走通道、通道在等回执期间退出、再启动没能就绪时，engine_rescue_failed 用这一句（这时指令也已经
# 在目录里）。{reason} 同上面几句短的原因
CHANNEL_RELAUNCH_FAILED_TEXT = ("平仓指令已经写出、交给应急平仓通道；通道退出后再启动没能起来（{reason}），结果以操作记录为准，"
                                "请先看持仓页")
RESCUE_PROOF_TRIES = 2              # V11 (6)：回执到了而通道在运行、状态文件还没记上这条指令：隔 1 秒再看，最多这么多次

# 给 /state 的 phase → message（§3.10）
PHASE_MESSAGES = {
    "active": "应急平仓通道运行中",
    "starting": "应急平仓通道启动中",
    "stuck": "应急平仓通道在运行但没有响应",
    "unavailable": "读不到引擎的指向文件，应急平仓通道用不了",
    "engine": "",
    "engine_starting": "引擎正在启动，还没有开始执行指令",
    "available": "引擎没在运行：平仓时会启动应急平仓通道",
    "manual": "引擎没在运行：应急平仓通道需要在主机上手动启动",
}
BLOCKING_TEXT = "应急平仓通道正在运行"


def _seconds(value: float) -> str:
    return format(value, "g")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _int_text(value: Any) -> int | None:
    """账本 ``engine_state`` 的值是文本：能换成整数就换，换不了是 None。"""
    if _is_int(value):
        return value
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def reason_text(code: Any) -> str:
    """通道状态文件里的原因码 → R4 用的中文；不认识的码原样显示。"""
    return RESCUE_REASONS.get(str(code), str(code))


def status_brief(status: dict | None) -> str:
    """R2 里「最后看到的状态」。"""
    if status is None:
        return "没有看到通道的状态文件"
    parts = [str(status.get("state"))]
    for key in ("step", "reason"):
        if status.get(key):
            parts.append(str(status.get(key)))
    return "状态 " + " / ".join(parts)


# ---------------------------------------------------------------- 引擎的四种状态


@dataclass(frozen=True)
class EngineBeat:
    """从引擎账本快照里取的几样（``beat_of(snap)`` 给出）。``boot_id`` 是 §11 V3 (a) 加的。"""

    available: bool
    started_ms: int | None
    heartbeat_ms: int | None
    boot_id: str | None = None


UNAVAILABLE_BEAT = EngineBeat(False, None, None, None)


def beat_of(snap: Any) -> EngineBeat:
    """引擎账本快照 → ``EngineBeat``。快照读不到 → ``available`` 为假。"""
    if snap is None or not getattr(snap, "available", False):
        return UNAVAILABLE_BEAT
    state = snap.state or {}
    boot_id = state.get("boot_id")
    if not isinstance(boot_id, str) or not boot_id:
        pointer = getattr(snap, "pointer", None)
        boot_id = pointer.boot_id if pointer is not None else None
    return EngineBeat(True, _int_text(state.get("started_ms")), _int_text(state.get("heartbeat_ms")), boot_id)


def pointer_boot_id(root: Path) -> str | None:
    """现读指向文件里的启动编号；读不到是 None。"""
    try:
        return read_pointer(Path(root)).boot_id
    except EngineLedgerUnavailable:
        return None


def pid_alive(pid: int) -> bool:
    """进程还在运行（僵尸不算：它已经退出，只是还没被回收）。写法同 ``cli/emergency``。"""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OverflowError, ValueError, OSError):
        return False
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return True
    return state != "Z"


def cmdline_of(pid: int) -> str | None:
    """进程的命令行（读 ``/proc/<pid>/cmdline``）；读不到是 None。"""
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace").strip()
    except OSError:
        return None


def engine_state(root: Path, beat: EngineBeat, now_ms: int, *, pid_alive: Callable[[int], bool],
                 cmdline_of: Callable[[int], str | None]) -> str:
    """``"alive"`` | ``"starting"`` | ``"dead"`` | ``"unknown"``（X1 §3.2；内核和命令行共用）。

    指向文件读不到 → unknown。进程不在、或命令行读得到而不含 ``bit_multi_main`` → dead（不看心跳）。进程在而读不到命令行 →
    心跳在 60 秒内算 alive，否则 dead。进程在、命令行是引擎：账本可用、心跳不大于启动时刻、启动不到 120 秒 → starting；
    其余 → alive（含账本读不到、含启动两分钟心跳还没动过：判断不了或已经卡住，就照 P4 的路走）。

    快照的启动编号和现读的指向文件不一致时按「快照不可用」判（§11 V3 (a)；先重读一次快照由调用方做）。"""
    try:
        pointer = read_pointer(Path(root))
    except EngineLedgerUnavailable:
        return "unknown"
    if beat.available and beat.boot_id is not None and beat.boot_id != pointer.boot_id:
        beat = UNAVAILABLE_BEAT
    pid = pointer.pid
    if pid <= 0 or not pid_alive(pid):
        return "dead"
    cmdline = cmdline_of(pid)
    if cmdline is None:
        fresh = beat.available and beat.heartbeat_ms is not None and now_ms - beat.heartbeat_ms <= ENGINE_LOST_MS
        return "alive" if fresh else "dead"
    if ENGINE_CMD_MARK not in cmdline:
        return "dead"
    if (beat.available and beat.heartbeat_ms is not None and beat.started_ms is not None
            and beat.heartbeat_ms <= beat.started_ms and now_ms - beat.started_ms <= RESCUE_ENGINE_STARTING_MAX_MS):
        return "starting"
    return "alive"


def recently_beat(beat: EngineBeat, now_ms: int) -> bool:
    """「刚死」用：账本可用并且最后一次心跳在 45 秒之内。"""
    return beat.available and beat.heartbeat_ms is not None and now_ms - beat.heartbeat_ms < RESCUE_ENGINE_GRACE_MS


# ---------------------------------------------------------------- 通道的状态


def read_rescue_status(root: Path) -> dict | None:
    """读 ``<桥接目录>/rescue_current.json``。读不到、不是 JSON 对象、``schema`` 不是 1 → None。"""
    try:
        data = json.loads((Path(root) / RESCUE_STATUS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not _is_int(data.get("schema")) or data.get("schema") != 1:
        return None
    return data


def rescue_phase(status: dict | None, now_ms: int, *, pid_alive: Callable[[int], bool],
                 cmdline_of: Callable[[int], str | None]) -> str:
    """``"none"`` | ``"starting"`` | ``"ready"`` | ``"stuck"``（X1 §3.2，§11 V5 (a)、V8）。

    在运行 = ``state`` 是 starting / ready / busy、心跳不超过 20 秒、进程号活着、命令行含 ``bit_multi_rescue``（读不到命令行
    时只看前面几条）。在运行时：starting → starting；ready 而 ``loop_ms`` 超过 30 秒、或 busy 而 ``loop_ms`` 超过 300 秒 →
    stuck；``loop_ms`` 是空的（旧通道）不判卡住；其余 → ready。"""
    if not isinstance(status, dict):
        return "none"
    state = status.get("state")
    if state not in RUNNING_STATES:
        return "none"
    heartbeat = status.get("heartbeat_ms")
    if not _is_int(heartbeat) or now_ms - heartbeat > RESCUE_FRESH_MS:
        return "none"
    pid = status.get("pid")
    if not _is_int(pid) or pid <= 0 or not pid_alive(pid):
        return "none"
    cmdline = cmdline_of(pid)
    if cmdline is not None and RESCUE_CMD_MARK not in cmdline:
        return "none"
    if state == "starting":
        return "starting"
    loop_ms = status.get("loop_ms")
    if _is_int(loop_ms):
        if state == "ready" and now_ms - loop_ms > RESCUE_LOOP_STALE_MS:
            return "stuck"
        if state == "busy" and now_ms - loop_ms > RESCUE_BUSY_STALE_MS:
            return "stuck"
    return "ready"


def failed_since(status: dict | None, t0_ms: int) -> str | None:
    """状态文件是 ``failed``、而且是 ``t0_ms`` 之后写的（这一次启动报的失败）→ 原因码（空的给 ``internal_error``）；否则 None。"""
    if not isinstance(status, dict) or status.get("state") != "failed":
        return None
    heartbeat = status.get("heartbeat_ms")
    if not _is_int(heartbeat) or heartbeat < t0_ms:
        return None
    return str(status.get("reason") or "internal_error")


def is_lock_failure(status: dict | None) -> bool:
    """通道报的失败是「锁被引擎占着」那一类（lock_busy / engine_running，退出码不是 130）。"""
    return (isinstance(status, dict) and status.get("reason") in LOCK_REASONS
            and status.get("exit_code") != EXIT_INTERRUPTED)


def unacked(status: dict | None, cid: str) -> bool:
    """通道状态文件的 ``unacked_ops`` 里有这条指令：执行完了，回执没写出来。"""
    ops = status.get("unacked_ops") if isinstance(status, dict) else None
    return isinstance(ops, list) and cid in [str(item) for item in ops]


# ---------------------------------------------------------------- 唯一的外部命令


def real_systemctl_run(argv: list[str], *, env: dict[str, str], timeout: float) -> subprocess.CompletedProcess:
    """全内核唯一调 ``subprocess.run`` 的地方。测试环境里一调就抛（§3.2 第二道）。"""
    if os.environ.get("DMR_WEBUI_NO_NETWORK") == "1" or os.environ.get("DMR_WEBUI_E2E") == "1":
        raise RuntimeError("测试环境里不许执行 systemctl")
    return subprocess.run(argv, env=env, timeout=timeout, shell=False, check=False, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL)


def find_systemctl() -> str | None:
    """``systemctl`` 的绝对路径（只在 ``/usr/bin``、``/bin`` 里找）；找不到是 None。"""
    found = shutil.which("systemctl", path=SYSTEMCTL_SEARCH_PATH)
    return found if found and os.path.isabs(found) else None


def _argv(systemctl: str, unit: str, scope: str) -> list[str]:
    """唯一的启动命令：两种写死的形态之一（方案 A）。范围只认这两个字面值，别的一律抛 ValueError（_start 先挡住，走不到这里）。"""
    if scope == "system":
        return [systemctl, "--no-ask-password", "start", "--no-block", unit]
    if scope == "user":
        return [systemctl, "--user", "start", "--no-block", unit]
    raise ValueError("通道范围只能是 user 或 system")


def _command_env(scope: str = "user") -> dict[str, str]:
    """启动命令的环境只给三样：PATH、XDG_RUNTIME_DIR、DBUS_SESSION_BUS_ADDRESS（有才给）。内核的其它变量一个都不传。
    系统级（方案 A）只给 PATH：系统总线用缺省地址。"""
    if scope == "system":
        return {"PATH": SYSTEMCTL_SEARCH_PATH}
    env = {"PATH": SYSTEMCTL_SEARCH_PATH,
           "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"}
    bus = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    if bus:
        env["DBUS_SESSION_BUS_ADDRESS"] = bus
    return env


def _first_line(*texts: Any) -> str:
    for text in texts:
        if isinstance(text, bytes):
            text = text.decode("utf-8", "replace")
        if isinstance(text, str):
            for line in text.splitlines():
                if line.strip():
                    return line.strip()[:RESCUE_LINE_MAX]
    return ""


def _start(unit: str, run: Callable[..., Any], systemctl: str | None,
           scope: str = "user") -> tuple[bool, str, int | None]:
    """执行一次启动命令：(成功, 输出的第一行, 退出码或 None)。不抛 ``Exception``。"""
    if unit == RESCUE_UNIT_MANUAL or not isinstance(unit, str) or not RESCUE_UNIT_RE.fullmatch(unit):
        return False, "单元名不合格，没有执行启动命令", None
    if scope not in RESCUE_SCOPES:
        return False, SCOPE_BAD_LINE, None
    if run is None:
        return False, NO_RUN_LINE, None
    if systemctl is None:
        return False, NO_SYSTEMCTL_LINE, None
    argv = _argv(systemctl, unit, scope)
    try:
        done = run(argv, env=_command_env(scope), timeout=SYSTEMCTL_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return False, f"systemctl {_seconds(SYSTEMCTL_TIMEOUT_S)} 秒没有返回", None
    except Exception as exc:  # noqa: BLE001 - 启动命令出任何错都按启动失败（R1）处理
        detail = str(exc)
        return False, (type(exc).__name__ + (f"：{detail}" if detail else ""))[:RESCUE_LINE_MAX], None
    code = getattr(done, "returncode", None)
    line = _first_line(getattr(done, "stderr", None), getattr(done, "stdout", None))
    if code == 0:
        return True, line, 0
    return False, line or f"退出码 {code}", code if _is_int(code) else None


def start_unit(unit: str, run: Callable[..., Any], *, scope: str = "user") -> tuple[bool, str]:
    """同步执行一次启动命令：(成功, 输出的第一行)。``run`` 必须给，没有缺省值；``unit == "manual"`` 时永远不调 ``run``。
    ``scope`` 见 ``_argv``。"""
    ok, line, _code = _start(unit, run, find_systemctl(), scope)
    return ok, line


# ---------------------------------------------------------------- 内核的通道对象


@dataclass(frozen=True)
class RescuePlan:
    """``via``："engine" 照原来的路走 / "rescue" 走通道。``ok``：通道已就绪、可以写指令。``message``：``ok`` 为假时给人看的
    原因（R1–R6）。``detail``：写进操作结果的 ``result["rescue"]``（九个键，§3.3）。"""

    via: str
    ok: bool
    message: str
    detail: dict = field(default_factory=dict)
    # §11 V11 (2)：等回执的终点因为再启动被推后、到时仍没有回执时，实际等了多少秒（整数）；没推后是 None
    waited_s: int | None = None


class _GateOnce:
    """``on_dead``（关闸并落盘）最多调一次；出任何异常只记日志，结果记进 ``detail["gate_closed"]``。"""

    def __init__(self, on_dead: Callable[[], Any] | None, detail: dict) -> None:
        self._on_dead = on_dead
        self._detail = detail
        self.called = False

    async def __call__(self) -> None:
        if self.called:
            return
        self.called = True
        if self._on_dead is None:
            return
        try:
            result = self._on_dead()
            if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                result = await result
            self._detail["gate_closed"] = bool(result)
        except Exception:  # noqa: BLE001 - 关闸失败不拦平仓（P4-D27）
            log.exception("应急平仓通道：关闸出错，平仓照常进行")
            self._detail["gate_closed"] = False


class RescueChannel:
    """内核里的通道对象：装配层在开关设了时造一个，挂在 ``EngineBridge.rescue``。不留任何要持久的状态。"""

    def __init__(self, *, root: Path, clock: Any, unit: str, snapshot: Callable[..., Any], ledger: Any, notifier: Any,
                 run: Callable[..., Any], pid_alive: Callable[[int], bool] = pid_alive,
                 cmdline_of: Callable[[int], str | None] = cmdline_of,
                 sleep: Callable[[float], Any] = asyncio.sleep, scope: str = "user") -> None:
        self.root = Path(root)
        self.clock = clock
        self.unit = unit
        self._snapshot = snapshot
        self._ledger = ledger
        self._notifier = notifier
        self._run = run
        self._pid_alive = pid_alive
        self._cmdline_of = cmdline_of
        self._sleep = sleep
        self.scope = scope  # 方案 A：通道单元的 systemd 管理器，决定启动命令是两种形态中的哪一种
        self._systemctl = find_systemctl() if unit != RESCUE_UNIT_MANUAL else None
        self.stage: str | None = None            # None / "wait_engine" / "start_channel"：只给 /state 的页面提示用
        self._lock = asyncio.Lock()
        self._inflight: asyncio.Future | None = None
        self._view_cache: tuple[int, dict] | None = None

    @property
    def manual(self) -> bool:
        return self.unit == RESCUE_UNIT_MANUAL

    def _now(self) -> int:
        return int(self.clock.now_ms())

    # ---- 现读

    async def _engine(self, *, max_age_ms: int = 0) -> tuple[str, EngineBeat]:
        """引擎的状态和心跳。快照的启动编号和指向文件不一致时现读一次快照再判（§11 V3 (a)）。"""
        snap = await self._snapshot(max_age_ms=max_age_ms)
        beat = beat_of(snap)
        if beat.available:
            current = await asyncio.to_thread(pointer_boot_id, self.root)
            if current is not None and beat.boot_id != current:
                beat = beat_of(await self._snapshot(max_age_ms=0))
        state = await asyncio.to_thread(engine_state, self.root, beat, self._now(), pid_alive=self._pid_alive,
                                        cmdline_of=self._cmdline_of)
        return state, beat

    async def _channel(self) -> tuple[str, dict | None]:
        status = await asyncio.to_thread(read_rescue_status, self.root)
        phase = await asyncio.to_thread(rescue_phase, status, self._now(), pid_alive=self._pid_alive,
                                        cmdline_of=self._cmdline_of)
        return phase, status

    # ---- 留痕

    def _alert(self, level: AlertLevel, kind: str, message: str, op_id: str) -> None:
        try:
            self._notifier.raise_alert(level, kind, message, dedupe_key=f"{kind}:{op_id}")
        except Exception:  # noqa: BLE001
            log.exception("应急平仓通道的告警没有发出：%s", kind)

    async def _audit_start(self, op_id: str, operator: str, exit_code: int | None, attempt: int) -> None:
        try:
            await self._ledger.write(repo_audit.append, at_ms=self._now(), operator=operator, action="rescue.start",
                                     target=self.unit, before=None,
                                     after={"op_id": op_id, "exit_code": exit_code, "attempt": attempt})
        except Exception:  # noqa: BLE001
            log.exception("应急平仓通道：启动命令的审计没有写成（操作 %s）", op_id)

    async def _launch(self, op_id: str, operator: str, attempt: int) -> tuple[bool, str]:
        """执行一次启动命令（在线程里），记审计；成功时发 ``engine_rescue_started``。"""
        ok, line, code = await asyncio.to_thread(_start, self.unit, self._run, self._systemctl, self.scope)
        await self._audit_start(op_id, operator, code, attempt)
        if ok:
            log.warning("引擎没在运行，已为操作 %s（%s）启动应急平仓通道 %s（第 %d 次）", op_id, operator, self.unit, attempt)
            self._alert(AlertLevel.WARNING, "engine_rescue_started",
                        f"引擎没在运行，已为操作 {op_id}（{operator}）启动应急平仓通道", op_id)
        else:
            log.error("应急平仓通道 %s 启动失败（操作 %s）：%s", self.unit, op_id, line)
        return ok, line

    def _fail(self, detail: dict, problem: str, message: str, op_id: str, *, reason: str = "",
              fallback: bool | str = False) -> RescuePlan:
        """记下没就绪的原因；R1、R2、R4、R5、R6 发 ``engine_rescue_failed``。``fallback`` 为真（引擎那条路在等回执期间的回退）时
        告警用 ``FALLBACK_FAILED_TEXT`` 填上 ``reason``（§11 V15 (1)）；``fallback`` 是字符串时用它做模板填上 ``reason``（走通道时
        的再启动传 ``CHANNEL_RELAUNCH_FAILED_TEXT``，§11 V17 (1)）；返回的计划里仍是 R 句子。"""
        detail["problem"] = problem
        if problem != "manual" and problem != "command_expired":
            template = fallback if isinstance(fallback, str) else FALLBACK_FAILED_TEXT
            alert = template.format(reason=reason) if fallback else message
            self._alert(AlertLevel.CRITICAL, "engine_rescue_failed", alert, op_id)
        log.error("操作 %s：%s", op_id, message)
        return RescuePlan("rescue", False, message, detail)

    def _ready(self, detail: dict, status: dict | None) -> RescuePlan:
        if isinstance(status, dict):
            mode, pid = status.get("mode"), status.get("pid")
            detail["mode"] = mode if mode in ("dry", "live") else None
            detail["pid"] = pid if _is_int(pid) else None
        return RescuePlan("rescue", True, "", detail)

    def _new_detail(self) -> dict:
        return {"unit": self.unit, "launched": False, "launches": 0, "engine_waited_ms": 0, "start_waited_ms": 0,
                "mode": None, "pid": None, "gate_closed": None, "problem": None}

    # ---- §3.3 第 1–5 步

    async def prepare(self, *, op_id: str, operator: str, on_dead: Callable[[], Any],
                      expires_ms: int | None = None, fallback: bool = False) -> RescuePlan:
        """§3.3 第 1–5 步。绝不抛异常（被取消除外）。两个操作同时走到这里时只做一次，后来的拿同一个结果。

        ``expires_ms`` 只由 ``wait_ack`` 的回退传（§11 V11 (7)：回退也经这把锁）：指令已经写出，要启动通道时它已过期就不再
        启动。另一个操作因为它自己的指令过期而得到的结果（``command_expired``）不拿来共用。``fallback`` 也只由那里传（为真时
        没就绪的告警用回退专用的文字，§11 V15 (1)）。"""
        running = self._inflight
        if running is not None and not running.done():
            try:
                plan = await asyncio.shield(running)
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if not running.cancelled() or (task is not None and task.cancelling()):
                    raise                                        # 是自己被取消：照常往外抛
                plan = None                                      # 先来的那个被取消了：自己做一遍
            except Exception:  # noqa: BLE001
                plan = None
            if plan is not None and plan.detail.get("problem") != "command_expired":
                detail = dict(plan.detail)
                detail["launched"], detail["launches"] = False, 0
                return RescuePlan(plan.via, plan.ok, plan.message, detail)
        async with self._lock:
            future: asyncio.Future = asyncio.get_running_loop().create_future()
            self._inflight = future
            try:
                plan = await self._prepare(op_id=op_id, operator=operator, on_dead=on_dead, expires_ms=expires_ms,
                                           fallback=fallback)
            except asyncio.CancelledError:
                future.cancel()
                raise
            except Exception as exc:  # noqa: BLE001 - 判断本身出错：照 P4 的路走（指令交给引擎），不让 X1 把平仓挡住
                # §11 V11 (3)：§9.4 第 6 条压过第 7 条的唯一例外；另发一条 CRITICAL 告警，让人知道这条指令可能没人执行
                log.exception("操作 %s：应急平仓通道的判断出错，按原来的路发指令", op_id)
                self._alert(AlertLevel.CRITICAL, "engine_rescue_failed",
                            PREPARE_ERROR_TEXT.format(kind=type(exc).__name__), op_id)
                plan = RescuePlan("engine", True, "", self._new_detail())
            finally:
                self.stage = None
            if not future.done():
                future.set_result(plan)
            return plan

    async def _prepare(self, *, op_id: str, operator: str, on_dead: Callable[[], Any],
                       expires_ms: int | None = None, fallback: bool = False) -> RescuePlan:
        detail = self._new_detail()
        gate = _GateOnce(on_dead, detail)
        # 第 1 步：先看通道
        phase, status = await self._channel()
        if phase == "ready":
            await gate()
            return self._ready(detail, status)
        if phase == "stuck":
            await gate()
            return self._fail(detail, "stuck", R5_TEXT, op_id, reason=STUCK_REASON, fallback=fallback)
        if phase == "starting":   # 别人（或上一次）起的通道还在启动：先判引擎（§11 V11 (4)）
            state, _beat = await self._engine()
            if state == "alive":                                 # 引擎好好的（通道多半在等它的锁）：交给引擎，不碰闸
                return RescuePlan("engine", True, "", detail)
            await gate()                                         # 引擎不是 alive：关闸，再等这个通道就绪（不再启动）
            return await self._start_and_wait(op_id, operator, detail, launch=False, expires_ms=expires_ms,
                                              fallback=fallback)
        # 第 2 步：引擎
        state, beat = await self._engine()
        if state in ("alive", "unknown"):
            return RescuePlan("engine", True, "", detail)
        if state == "starting" or (state == "dead" and recently_beat(beat, self._now())):
            await gate()
            self.stage = "wait_engine"
            began = self._now()
            while True:
                await self._sleep(1.0)
                detail["engine_waited_ms"] = self._now() - began
                phase, status = await self._channel()
                if phase == "ready":
                    return self._ready(detail, status)
                if phase == "starting":                          # §11 V11 (5)：有人起了通道：等它就绪，不判 R3、不再启动
                    return await self._start_and_wait(op_id, operator, detail, launch=False, expires_ms=expires_ms,
                                                      fallback=fallback)
                state, beat = await self._engine()
                if state in ("alive", "unknown"):
                    return RescuePlan("engine", True, "", detail)
                if state == "dead" and not recently_beat(beat, self._now()):
                    break
                if self._now() - began >= RESCUE_ENGINE_SETTLE_S * 1000:
                    break
        # 第 3 步：关闸并落盘（已调过就不再调）
        await gate()
        # 第 4 步：手动方式、通道不在
        if self.manual:
            return self._fail(detail, "manual", R3_TEXT, op_id)
        # 第 5 步：启动通道
        return await self._start_and_wait(op_id, operator, detail, launch=True, expires_ms=expires_ms,
                                          fallback=fallback)

    async def _start_and_wait(self, op_id: str, operator: str, detail: dict, *, launch: bool,
                              expires_ms: int | None, expired_text: str = EXPIRED_ENGINE_TEXT,
                              fallback: bool | str = False) -> RescuePlan:
        """第 5 步：（需要时）执行启动命令，每秒看一次，直到通道就绪或满 90 秒。

        ``expires_ms`` 不是 None（指令已经写出）时，要执行启动命令那一刻指令已过期 → 不启动，``problem`` 记
        ``command_expired``、文字 ``expired_text``（§11 V11 (1)）。"""
        self.stage = "start_channel"
        t0 = self._now()
        last_launch: int | None = None
        if launch:
            if expires_ms is not None and self._now() > expires_ms:   # §11 V11 (1)：指令已过期就不再启动通道
                return self._fail(detail, "command_expired", expired_text, op_id)
            ok, line = await self._launch(op_id, operator, 1)
            detail["launched"], detail["launches"] = True, 1
            last_launch = self._now()
            if not ok:
                return self._fail(detail, "launch_failed", R1_TEXT.format(line=line or "没有输出"), op_id,
                                  reason=LAUNCH_FAILED_REASON.format(line=line or "没有输出"), fallback=fallback)
        status: dict | None = None
        while True:
            await self._sleep(1.0)
            detail["start_waited_ms"] = self._now() - t0
            state, _beat = await self._engine()
            if state == "alive":                                   # ① 引擎抢先回来了
                return RescuePlan("engine", True, "", detail)
            phase, status = await self._channel()
            reason = failed_since(status, t0)
            if reason is not None:                                 # ② 这一次启动报的失败
                if is_lock_failure(status):
                    settle_began = self._now()
                    while self._now() - settle_began < RESCUE_LOCK_SETTLE_S * 1000:
                        await self._sleep(1.0)
                        state, _beat = await self._engine()
                        if state == "alive":
                            return RescuePlan("engine", True, "", detail)
                    return self._fail(detail, f"channel_failed:{reason}", R6_TEXT, op_id, reason=LOCK_REASON,
                                      fallback=fallback)
                return self._fail(detail, f"channel_failed:{reason}", R4_TEXT.format(reason=reason_text(reason)),
                                  op_id, reason=EXITED_REASON.format(reason=reason_text(reason)), fallback=fallback)
            if phase == "stuck":                                   # ③
                return self._fail(detail, "stuck", R5_TEXT, op_id, reason=STUCK_REASON, fallback=fallback)
            if phase == "ready":
                return self._ready(detail, status)
            now = self._now()
            if (phase == "none" and not self.manual and detail["launches"] < RESCUE_LAUNCH_MAX
                    and (last_launch is None or now - last_launch >= RESCUE_RELAUNCH_S * 1000)):   # ④ 再启动一次
                if expires_ms is not None and now > expires_ms:
                    return self._fail(detail, "command_expired", expired_text, op_id)
                attempt = detail["launches"] + 1
                ok, line = await self._launch(op_id, operator, attempt)
                detail["launched"], detail["launches"] = True, attempt
                last_launch = self._now()
                if not ok:
                    return self._fail(detail, "launch_failed", R1_TEXT.format(line=line or "没有输出"), op_id,
                                      reason=LAUNCH_FAILED_REASON.format(line=line or "没有输出"), fallback=fallback)
            if self._now() - t0 >= RESCUE_START_TIMEOUT_S * 1000:
                return self._fail(detail, "not_ready", R2_TEXT.format(seconds=_seconds(RESCUE_START_TIMEOUT_S),
                                                                      last=status_brief(status)), op_id,
                                  reason=NOT_READY_REASON.format(seconds=_seconds(RESCUE_START_TIMEOUT_S),
                                                                 last=status_brief(status)), fallback=fallback)

    # ---- §3.3 第 8 步

    async def wait_ack(self, commands: Any, cid: str, *, wait_s: float, op_id: str, operator: str, plan: RescuePlan,
                       on_dead: Callable[[], Any], expires_ms: int | None = None) -> tuple[dict | None, RescuePlan]:
        """等回执：每 ``RESCUE_ACK_SLICE_S`` 秒调一次原来的 ``commands.wait_ack``，总时长不超过 ``wait_s``（再启动之后另算，
        见下）。返回（回执或 None, 最后实际走的那条路）。

        - 走通道：通道不在了 → 状态文件的 ``unacked_ops`` 里有这条就不再启动，记 ``ack_unwritten``（§11 V13 (1)）；指令已过期
          就不再启动，记 ``command_expired``（§11 V11 (1)；再启动过一次之后第二次退出也是这样，V12 (1)）；否则再启动一次（整个
          等待里最多 1 次）。
        - 走引擎：引擎不再是 alive → 经 ``prepare``（同一把锁，V11 (7)）再做一次第 1–5 步（最多 1 次）；要启动通道时指令已过期
          就不启动，记 ``command_expired``；回退没有就绪（R1–R6 或手动档 R3）而指令已过期也这样记（V12 (1)、V14 (6)）；
          通道起来了就交给通道。
        - 两种再启动之后执行方就绪了：终点改为 ``max(原终点, 就绪时刻 + wait_s)``（V11 (2)），按新执行方的回执记结果；
          ``plan.via`` 用新计划的；到时仍没有回执，``waited_s`` 是实际等了的秒数。走引擎的回退没能就绪、指令还没过期时
          照旧多等 ``wait_s``（谁先起来谁执行）。
        - 到时没有回执而通道的 ``unacked_ops`` 里有这条指令 → ``detail["problem"] = "ack_unwritten"``。"""
        loop = asyncio.get_running_loop()
        waited = max(float(wait_s), 0.0)
        deadline = loop.time() + waited
        began_ms = self._now()
        extended = False
        relaunched = False
        fallback = False
        fallback_detail: dict | None = None

        def push_deadline() -> None:
            nonlocal deadline, extended
            later = loop.time() + waited
            if later > deadline:
                deadline, extended = later, True

        try:
            while True:
                remaining = max(deadline - loop.time(), 0.0)
                ack = await commands.wait_ack(cid, wait_s=min(RESCUE_ACK_SLICE_S, remaining))
                if ack is not None:
                    if plan.via == "engine" and fallback:
                        plan = await self._ran_since(plan, cid, fallback_detail)
                    return ack, plan
                if loop.time() >= deadline:
                    break
                if plan.via == "rescue":
                    phase, status = await self._channel()
                    if phase != "none":
                        continue
                    if unacked(status, cid):              # §11 V13 (1)：执行完、回执没写出来就退出了：不再启动，照那一句结束
                        return await self._unwritten_end(commands, cid, plan, op_id)
                    if expires_ms is not None and self._now() > expires_ms:          # V11 (1)：不再启动通道
                        # §11 V12 (1)：再启动过一次之后通道第二次退出、指令已过期，也走这里（不用通用的超时句子）
                        return await self._expired_end(commands, cid, plan, status, EXPIRED_CHANNEL_TEXT, op_id)
                    if relaunched or self.manual:
                        continue
                    relaunched = True
                    log.warning("操作 %s：等回执期间应急平仓通道已退出，再启动一次", op_id)
                    detail = dict(plan.detail)
                    old_launches = int(detail.get("launches") or 0)
                    detail["launches"] = 0                       # 下面数的是这一次再启动发了几次启动命令
                    again = await self._start_and_wait(op_id, operator, detail, launch=True, expires_ms=expires_ms,
                                                       expired_text=EXPIRED_CHANNEL_TEXT,
                                                       fallback=CHANNEL_RELAUNCH_FAILED_TEXT)   # §11 V17 (1)
                    self.stage = None
                    detail = dict(again.detail)
                    new_launches = int(detail.get("launches") or 0)
                    detail["launches"] = old_launches + new_launches
                    detail["launched"] = bool(plan.detail.get("launched") or new_launches)
                    if detail.get("problem") == "command_expired":
                        return await self._expired_end(commands, cid, plan, None, EXPIRED_CHANNEL_TEXT, op_id)
                    if again.ok:                                 # 执行方就绪（通道，或回来了的引擎）
                        plan = RescuePlan(again.via, True, "", detail)
                        push_deadline()
                    else:                                        # 再启动没成：接着等原来的终点
                        plan = RescuePlan("rescue", plan.ok, plan.message, detail)
                elif not fallback:
                    state, _beat = await self._engine()
                    if state != "alive":
                        fallback = True
                        log.warning("操作 %s：等回执期间引擎不再是活着（%s），转入等引擎 / 起通道", op_id, state)
                        again = await self.prepare(op_id=op_id, operator=operator, on_dead=on_dead,
                                                   expires_ms=expires_ms, fallback=True)
                        self.stage = None
                        if (again.via == "rescue" and not again.ok
                                and again.detail.get("problem") != "command_expired"
                                and expires_ms is not None and self._now() > expires_ms):
                            # §11 V12 (1)（X1k-2-R8）、V14 (6)（FR-K-S8）：回退没有就绪（R1–R6 或手动档）而指令已经过期：
                            # 不再多等，照 V11 (1) 引擎那一句结束
                            detail = dict(again.detail)
                            detail["problem"] = "command_expired"
                            log.warning("操作 %s：%s", op_id, EXPIRED_ENGINE_TEXT)
                            again = RescuePlan("rescue", False, EXPIRED_ENGINE_TEXT, detail)
                        if again.detail.get("problem") == "command_expired":
                            last = await commands.wait_ack(cid, wait_s=0.0)   # 最后看一眼：回执已经到了就照回执记
                            if last is not None:
                                return last, plan
                            return None, again
                        if again.via == "rescue" and again.ok:
                            plan = again
                        elif again.via == "rescue":
                            fallback_detail = dict(again.detail)
                        # 回退里第 4–6 步失败时操作结果不另记：指令已经在目录里，接着等（谁先起来谁执行）
                        push_deadline()
        finally:
            self.stage = None
        if plan.via == "rescue":
            _phase, status = await self._channel()
            if unacked(status, cid):
                detail = dict(plan.detail)
                detail["problem"] = "ack_unwritten"
                plan = RescuePlan(plan.via, plan.ok, plan.message, detail)
        if extended:
            plan = RescuePlan(plan.via, plan.ok, plan.message, plan.detail,
                              waited_s=int(round(max(self._now() - began_ms, 0) / 1000)))
        return None, plan

    async def _expired_end(self, commands: Any, cid: str, plan: RescuePlan, status: dict | None, text: str,
                           op_id: str) -> tuple[dict | None, RescuePlan]:
        """执行方在等回执期间没了、指令已经过期（§11 V11 (1)）：最后看一眼回执；没有的话，通道把它列进了 ``unacked_ops``
        就照「回执没写出来」记，否则记 ``command_expired``（结果未知，不发告警，不再启动通道）。"""
        last = await commands.wait_ack(cid, wait_s=0.0)
        if last is not None:
            return last, plan
        if status is None:
            _phase, status = await self._channel()
        detail = dict(plan.detail)
        if unacked(status, cid):
            detail["problem"] = "ack_unwritten"
            return None, RescuePlan(plan.via, plan.ok, plan.message, detail)
        detail["problem"] = "command_expired"
        log.warning("操作 %s：%s", op_id, text)
        return None, RescuePlan("rescue", False, text, detail)

    async def _unwritten_end(self, commands: Any, cid: str, plan: RescuePlan, op_id: str) -> tuple[dict | None,
                                                                                                    RescuePlan]:
        """走通道、通道在等回执期间退出，退出前把这条指令列进了 ``unacked_ops``（执行完、回执写不出来；§11 V13 (1)）：
        最后看一眼回执；没有的话不再启动通道，记 ``ack_unwritten``（结果未知）。"""
        last = await commands.wait_ack(cid, wait_s=0.0)
        if last is not None:
            return last, plan
        detail = dict(plan.detail)
        detail["problem"] = "ack_unwritten"
        log.warning("操作 %s：应急平仓通道已经执行了这条指令、回执没写出来就退出了，不再启动通道", op_id)
        return None, RescuePlan(plan.via, plan.ok, plan.message, detail)

    async def _ran_since(self, plan: RescuePlan, cid: str, fallback_detail: dict | None) -> RescuePlan:
        """引擎那条路回退过、回执到了：只有通道状态文件能证明它处理过这条指令（``last_op_id == cid``，或 ``cid`` 在
        ``unacked_ops`` 里），并且状态不是 ``failed``，才改记成走通道；否则保持走引擎（§11 V11 (6)）。

        通道写回执在前、在状态文件里记 ``last_op_id`` 在后：通道还在运行而状态文件还没记上时，隔 1 秒再看，最多两次。"""
        tries = 0
        while True:
            phase, status = await self._channel()
            if isinstance(status, dict) and status.get("state") != "failed" and (
                    status.get("last_op_id") == cid or unacked(status, cid)):
                detail = dict(fallback_detail) if fallback_detail else dict(plan.detail or self._new_detail())
                detail["problem"] = None
                return self._ready(detail, status)
            if phase == "none" or tries >= RESCUE_PROOF_TRIES:
                return plan
            tries += 1
            await self._sleep(1.0)

    # ---- §3.8、§3.10

    async def blocking(self) -> str | None:
        """通道在运行（starting / ready / stuck）→ 一句拒绝文字；否则 None。读不了状态文件按不在运行。"""
        try:
            phase, _status = await self._channel()
        except Exception:  # noqa: BLE001
            log.exception("应急平仓通道：读状态文件出错，按通道不在运行处理")
            return None
        return BLOCKING_TEXT if phase in ("starting", "ready", "stuck") else None

    async def view(self) -> dict:
        """给 ``/state.engine.rescue`` 的 13 个键（§3.10）。结果缓存 1 秒；出任何异常给 ``phase="unavailable"``。"""
        now = self._now()
        cached = self._view_cache
        if cached is not None and 0 <= now - cached[0] < RESCUE_VIEW_CACHE_MS:
            return dict(cached[1], stage=self.stage)
        try:
            result = await self._view()
        except Exception as exc:  # noqa: BLE001 - 不让 /state 失败
            log.exception("应急平仓通道：给 /state 的视图出错")
            result = self._view_shell("unknown", "unavailable", type(exc).__name__)
        self._view_cache = (now, result)
        return dict(result)

    def _view_shell(self, engine_state_value: str, phase: str, message: str) -> dict:
        return {"configured": "manual" if self.manual else "unit", "unit": None if self.manual else self.unit,
                "engine_state": engine_state_value, "phase": phase, "stage": self.stage, "mode": None, "pid": None,
                "started_ms": None, "heartbeat_ms": None, "commands_done": None, "idle_deadline_ms": None,
                "last": None, "message": message}

    async def _view(self) -> dict:
        channel_phase, status = await self._channel()
        state, _beat = await self._engine(max_age_ms=1000)
        if channel_phase in ("ready", "starting", "stuck"):
            phase = {"ready": "active", "starting": "starting", "stuck": "stuck"}[channel_phase]
        elif state == "unknown":
            phase = "unavailable"
        elif state == "alive":
            phase = "engine"
        elif state == "starting":
            phase = "engine_starting"
        else:
            phase = "manual" if self.manual else "available"
        result = self._view_shell(state, phase, PHASE_MESSAGES[phase])
        if isinstance(status, dict):
            if channel_phase != "none":
                for key in ("started_ms", "heartbeat_ms", "commands_done", "idle_deadline_ms", "pid"):
                    value = status.get(key)
                    result[key] = value if _is_int(value) else None
                mode = status.get("mode")
                result["mode"] = mode if mode in ("dry", "live") else None
            else:
                ops = status.get("unacked_ops")
                heartbeat = status.get("heartbeat_ms")
                exit_code = status.get("exit_code")
                result["last"] = {"state": status.get("state"), "reason": status.get("reason"),
                                  "exit_code": exit_code if _is_int(exit_code) else None,
                                  "heartbeat_ms": heartbeat if _is_int(heartbeat) else None,
                                  "unacked_ops": [str(item) for item in ops] if isinstance(ops, list) else []}
        return result
