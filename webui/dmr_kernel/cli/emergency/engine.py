"""引擎模式的命令行应急平仓（P4 §5.3）：``python -m dmr_kernel.cli emergency close [--yes] [--wait 秒] [--send-anyway]``。

交易所密钥只在引擎进程里，命令行什么单都下不了，所以这条通路只能是**让引擎去平**：给引擎写一条 ``close_all`` 指令、
等回执、再读一次引擎账本复核。不构造 ``WriteCapability``、不建适配层、不连任何交易所和替身交易所；只读写桥接目录和
运行目录下的文件，外加对本机内核的两次 HTTP 请求（取状态、停止开仓）。

原则两条：

- **平仓不等关闸。** 闸一时关不了（内核不答、卡死、拒绝，写入锁拿不到），先把平仓指令发出去，再回头处理闸和内核。
- **退出码 0 只在「真实账户上引擎管的仓确实全平了、而且没有任何需要人再去核对的地方」时给。** 回执是 ``ok`` 不等于
  账户上没有仓了（读账户失败只加警告、交易所上的剩余只加警告、演练引擎看不到真实账户），这几种都不算成功。

``settings.json`` 平时只有内核写；这里在内核已经不在运行、并且拿到内核锁和桥接目录的写入锁之后把闸改成已停止，是唯一的
例外（P4 §0.4 第 3 条）。

退出码：0 见上；4（``EXIT_DRY``）演练引擎平完了演练账簿，真实账户没有检查；1 其余有回执的情况、操作员没确认、写不了指令；
3 引擎没在运行（指令没写），或写了指令但到时没有回执；130 被 Ctrl-C 打断（已经写出的指令不会撤回）。
意料之外的异常不直接甩出 Python 的报错：打印指令写没写出（写出了就打印操作号和到期时间、「结果未知」），退出码 1。
"""
from __future__ import annotations

import asyncio
import json
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

from dmr_kernel.bridge import ENGINE_LOST_MS, acquire_writer_lock, bridge_layout, command_op_id
from dmr_kernel.bridge import rescue as rescue_mod  # X1 §4：应急平仓通道（只在部署标记带着通道开关时用到）
from dmr_kernel.bridge.writer import CommandChannel, atomic_write_json
from dmr_kernel.cli.client import HttpTransport, KernelClient, KernelUnreachable
from dmr_kernel.cli.client import KernelError as KernelRefused
from dmr_kernel.cli.commands import TokenFileError, read_local_token
from dmr_kernel.cli.emergency import (
    EXIT_FAILED,
    EXIT_OK,
    EXIT_UNAVAILABLE,
    EmergencyDeps,
    _confirm,
    _Log,
    _stop_kernel,
    _write_marker,
)
from dmr_kernel.core.lifecycle import KernelLockError, acquire_kernel_lock
from dmr_kernel.ledger.engine_reader import EngineLedgerUnavailable, EnginePointer, EngineReader, read_pointer
from dmr_kernel.settings import Settings

__all__ = ["EXIT_DRY", "EXIT_INTERRUPTED", "OPERATOR", "run"]

EXIT_DRY = 4
EXIT_INTERRUPTED = 130
OPERATOR = "emergency-cli"
ENGINE_CMDLINE_MARK = "bit_multi_main"      # 引擎进程的命令行里一定有它（bit/bit_multi_main.py）
SETTINGS_FRESH_MS = 65_000                  # 引擎的设置有效期 60 秒 + 时钟容差 5 秒（bit_multi_config.py:44,46）
KERNEL_TIMEOUT_S = 3.0                      # 问内核：每个请求的连接、答复各最多 3 秒（不超过第 4 步剩下的时间）
GATE_POLL_TIMES = 5                         # 请内核停止之后每秒看一次设置文件，最多 5 秒
GATE_BUDGET_S = 8.0                         # 第 4 步（内核在运行时问内核、看文件）的总时限（P4 §13.0 N10 (2)）
ACK_POLL_S = 1.0
PROGRESS_EVERY_S = 10.0
ENGINE_LOG_HINT = "journalctl --user -u dmr-engine"
DRY_WARNING = "引擎是演练模式：下面平的是演练账簿，不是交易所上的真实持仓；本命令不会以 0 退出"
DRY_LAST_LINE = "演练账簿平完了，真实账户没有检查"
GATE_UNCONFIRMED = "没能确认开仓闸已关：刚平掉的币在最多 60 秒内有可能被重新开仓"
ENGINE_DEAD_HELP = (
    "引擎没在运行：本命令没有写平仓指令。怎么办：",
    "  1. 看引擎的服务单元并把它拉起来（systemctl --user status dmr-engine；它带失败自动重启，正常 10 秒后自己会回来）。"
    "引擎起来后 2 秒内开始看指令目录，这时重跑本命令。",
    "  2. 拉不起来：到 Binance 页面手动平仓。引擎下一次启动时按启动核对发现仓位已平，会清理本地记录。",
    "  3. 已经挂在交易所上的止损单不受引擎死活影响；开仓后还没挂出止损的仓没有保护。",
    "  加 --send-anyway 可以照写指令：引擎在指令过期之前起来就会执行，过期之后只回 expired、不执行。",
)
# 方案 A：部署标记说通道范围是 system 时，引擎单元在系统管理器里，提示换成系统级的写法；user 时用上面两条原文（逐字不变）
ENGINE_LOG_HINT_SYSTEM = "journalctl -u dmr-engine"
ENGINE_DEAD_HELP_SYSTEM = (
    ENGINE_DEAD_HELP[0],
    "  1. 看引擎的服务单元并把它拉起来（systemctl status dmr-engine 查看，sudo systemctl start dmr-engine 拉起；"
    "它带失败自动重启，正常 10 秒后自己会回来）。引擎起来后 2 秒内开始看指令目录，这时重跑本命令。",
    *ENGINE_DEAD_HELP[2:],
)
RESTART_HINT = "引擎可能正在被服务管理器拉起：10 到 20 秒后重跑本命令"
GATE_BUDGET_ASK = f"关闸已用满 {GATE_BUDGET_S:g} 秒的时限，不再问内核。"
GATE_BUDGET_POLL = f"关闸已用满 {GATE_BUDGET_S:g} 秒的时限，设置文件里的开仓闸仍是运行中。"
UNKNOWN_RESULT = "结果未知，请到持仓页或 Binance 页面核对。"
GATE_CTRL_C = "开仓闸没有确认关上：请到总览页按『停止』"   # X1 §11 V12 (3)：Ctrl-C 之后、指令可能已经写出而闸没确认关上
# X1 §11 V14 (5)：TS1（通道已经执行、回执没写出来）的最后一句；通道执行过的指令引擎回来也不会再执行
RESCUE_UNWRITTEN_LAST = ("应急平仓通道已经执行了这条指令，但回执没有写出来：请到持仓页核对，不要马上重跑"
                         "（内核停着时请项目总开发师看 Binance 页面）")   # 后半句是 X1 §11 V15 (2) 加的
_COMMAND_FILE_RE = re.compile(r"^\d+-(.+)$")   # 引擎从指令文件名里取操作号的规则（同 bridge/writer.py）
SIDE_TEXT = {"long": "多", "short": "空"}


def run(settings: Settings, *, yes: bool, out: TextIO, err: TextIO, deps: EmergencyDeps) -> int:
    deps.sleep = deps.sleep or time.sleep
    deps.monotonic = deps.monotonic or time.monotonic
    if deps.ask is None:
        deps.ask = input
    return _Flow(settings, deps, out, err, yes).run()


class _WallClock:
    """``CommandChannel`` 只要 ``now_ms()``：用注入的墙钟（测试里是假的）。"""

    def __init__(self, now_ms: Any) -> None:
        self.now_ms = now_ms


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _int_text(value: Any) -> int | None:
    if _is_int(value):
        return value
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _exactly_zero(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0


def _side(value: Any) -> str:
    if value is None:
        return "方向未知"
    return SIDE_TEXT.get(str(value), str(value))


def _when(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")


def _default_op_id(now_ms: int) -> str:
    stamp = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).strftime("%Y%m%d%H%M%S")
    return f"emg-{stamp}-{secrets.token_hex(4)}"


class _Flow:
    def __init__(self, settings: Settings, deps: EmergencyDeps, out: TextIO, err: TextIO, yes: bool) -> None:
        self.settings, self.deps, self.yes = settings, deps, yes
        self.sleep, self.mono = deps.sleep, deps.monotonic
        self.log = _Log(settings.log_dir / "emergency.log", out, err)
        self.layout = bridge_layout(Path(settings.bridge_dir))  # 引擎模式的设置一定有桥接目录（load_settings 给缺省值）
        self.reader = EngineReader(self.layout.root, now_ms=deps.engine_now_ms)
        self.kernel_lock: Any = None
        self.writer_lock: Any = None
        self.kernel_running = False
        self.gate_confirmed = False
        self.marker_written = False
        self.op_id: str | None = None
        self.sent: Any = None
        self.ack_unwritten = False                  # X1 §11 V15 (3)：第 9 步看到通道执行完、回执没写出来时置真
        self.final: list[tuple[str, bool]] = []     # 收尾提醒之后再打印的结论行（文字, 是不是问题）

    # ---------------------------------------------------------------- 入口

    def run(self) -> int:
        try:
            code = self._run()
        except KeyboardInterrupt:
            if self.sent is not None:
                self.log.problem(f"已中断：已经写出的平仓指令不会撤回（操作号 {self.sent.command_op_id}），引擎在 "
                                 f"{_when(self.sent.expires_ms)} 之前仍会执行它。请到 Binance 页面核对。")
                if not self.gate_confirmed:          # X1 §11 V12 (3)：Ctrl-C 不做动作，只多说一句
                    self.log.problem(GATE_CTRL_C)
            else:
                found = self._find_written()   # 中断可能落在指令文件已经写出、self.sent 还没赋值的那一刻（N10 (3)）
                if found is not None:
                    self.log.problem(f"已中断：平仓指令可能已经写出：{found[0]}，到期 {self._expiry_text(found[1])}")
                    self.log.problem("已经写出的指令不会撤回，引擎在到期之前恢复仍会执行它；请到持仓页或 Binance 页面核对。")
                    if not self.gate_confirmed:      # X1 §11 V12 (3)
                        self.log.problem(GATE_CTRL_C)
                else:
                    self.log.problem("已中断：还没有写出平仓指令。")
                    if getattr(self, "sending", False) and self.op_id is not None:   # N11 (3)：中断落在写指令途中
                        self.log.problem(f"还没有写出平仓指令（操作号 {command_op_id(self.op_id)}）；如果连按了两次 "
                                         "Ctrl-C，指令仍可能在之后写出，请到持仓页核对")
            code, self.final = EXIT_INTERRUPTED, []
        except Exception as exc:              # noqa: BLE001  N10 (4)：不甩出 Python 的报错，说清指令写没写出
            code, self.final = EXIT_FAILED, self._unexpected(exc)
        finally:
            self._release()
        self._reminders()
        for text, is_problem in self.final:
            (self.log.problem if is_problem else self.log.say)(text)
        return code

    def _find_written(self) -> tuple[str, Any] | None:
        """本次操作号的指令文件在不在 ``control/commands/``（或已被引擎归档进 ``done/``）：在就返回（指令操作号, 到期毫秒或 None）。"""
        if self.op_id is None:
            return None
        cid = command_op_id(self.op_id)
        for directory in (self.layout.commands, self.layout.commands_done):
            try:
                names = sorted(p.name for p in directory.iterdir())
            except OSError:
                continue
            for name in names:
                if name.startswith(".") or not name.endswith(".json"):
                    continue
                match = _COMMAND_FILE_RE.match(name[: -len(".json")])
                if match is None or match.group(1) != cid:
                    continue
                try:
                    data = json.loads((directory / name).read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    data = None
                expires = data.get("expires_ms") if isinstance(data, dict) else None
                return cid, expires if _is_int(expires) else None
        return None

    @staticmethod
    def _expiry_text(expires_ms: Any) -> str:
        return _when(expires_ms) if _is_int(expires_ms) else "（到期时间读不到）"

    def _unexpected(self, exc: Exception) -> list[tuple[str, bool]]:
        """意料之外的异常（N10 (4)）：返回要放在收尾提醒之后打印的结论行。"""
        detail = str(exc)
        what = type(exc).__name__ + (f"：{detail[:200]}" if detail else "")
        if self.sent is not None:
            return [(f"意外错误（{what}）：平仓指令已经写出，操作号 {self.sent.command_op_id}，"
                     f"到期 {_when(self.sent.expires_ms)}。", True), (UNKNOWN_RESULT, True)]
        found = self._find_written()
        if found is not None:
            self._force_gate_after_found()   # X1 §11 V12 (3)：指令可能已经写出、闸没确认关上：先做第 8 步再打印
            return [(f"意外错误（{what}）：平仓指令可能已经写出，操作号 {found[0]}，到期 {self._expiry_text(found[1])}。",
                     True), (UNKNOWN_RESULT, True)]
        return [(f"意外错误（{what}）：还没有写出平仓指令，本命令没有平任何仓；请重跑本命令，或到 Binance 页面处理。", True)]

    def _force_gate_after_found(self) -> None:
        """X1 §11 V12 (3)（X1k-2-S4）：写指令时出错、却找到了指令文件，而第 4 步没确认关上闸 → 做第 8 步的强制关闸。
        失败照常打印 ``GATE_UNCONFIRMED``；强制关闸自己出错（或再次 Ctrl-C）也按没关上处理，不往外抛。"""
        if self.gate_confirmed:
            return
        try:
            closed = self._hard_close()
        except (Exception, KeyboardInterrupt) as exc:   # noqa: BLE001 - 已经在收尾：说清楚闸的情况就行
            self.log.problem(f"强制关闸时出错（{type(exc).__name__}）。")
            closed = False
        if closed:
            self.gate_confirmed = True
            self.log.say("开仓闸已确认关上。")
        else:
            self.log.problem(GATE_UNCONFIRMED)

    def _release(self) -> None:
        for lock in (self.writer_lock, self.kernel_lock):
            if lock is not None:
                try:
                    lock.release()
                except OSError:
                    pass
        self.writer_lock = self.kernel_lock = None

    def _reminders(self) -> None:
        """第 12 步：三行提醒。"""
        say = self.log.say
        if self.gate_confirmed:
            say("提醒：开仓闸现在是已停止，恢复交易要项目总开发师在网页上按「启动」。")
        else:
            say("提醒：开仓闸没能确认关上（见上面的说明）；恢复交易要项目总开发师在网页上按「启动」。")
        if self.marker_written:
            marker = self.settings.var_dir / "run" / "kernel.nosupervise"   # X1 §11 V12 (4)：引擎模式写实际路径（同 _write_marker）
            say(f"提醒：停用标记仍在，确认后删除 {marker} 再启动内核。")
        say("提醒：这次操作不在内核的操作日志里，记录在应急日志和引擎账本的指令记录里。")
        if getattr(self, "via_rescue", False):   # X1 §4 第 12 步
            say("本次由应急平仓通道执行；它空闲约 3 分钟后自动退出")
            say("通道退出之后引擎不会自己回来，请项目总开发师启动引擎单元")

    # ---------------------------------------------------------------- 流程

    def _run(self) -> int:
        deps, say, problem = self.deps, self.log.say, self.log.problem
        self.op_id = (deps.op_id_factory or (lambda: _default_op_id(deps.engine_now_ms())))()
        say("应急平仓（引擎模式）开始" + ("（--yes：不再确认）" if self.yes else "") + "。")
        say(f"桥接目录：{self.layout.root}")
        say(f"运行目录：{self.settings.var_dir}")

        # 第 1 步：引擎的指向文件和账本（只读）
        pointer, pointer_problem = self._pointer()
        snap = self.reader.snapshot()
        heartbeat_age = self._heartbeat_age(snap)
        mode = pointer.mode if pointer is not None else (snap.state.get("mode") if snap.available else None)
        if pointer is not None:
            say(f"引擎：模式 {mode}，进程号 {pointer.pid}，"
                + (f"心跳 {heartbeat_age // 1000} 秒前" if heartbeat_age is not None else "心跳读不到") + "。")
        else:
            say(f"读不到引擎的指向文件（{pointer_problem}）。")
        count = self._print_positions(snap, "引擎记录的持仓")
        if mode == "dry":
            problem(DRY_WARNING)

        # 第 2 步：引擎死活，以进程为准
        engine_alive = self._engine_alive(pointer, heartbeat_age)
        # X1 §4 第 2 步：设置里有通道开关（来自部署标记）才多分出「启动中」；没有开关时下面这几行什么都不做
        self.rescue_unit = getattr(self.settings, "engine_rescue_unit", None)
        self.via_rescue = False
        rescue_state = self._rescue_engine_state(snap, announce=True) if self.rescue_unit is not None else None

        # 第 3 步：内核死活
        try:
            self.kernel_lock = acquire_kernel_lock(self.settings.kernel_lock_path)
            say("内核没在运行（拿到了内核锁，一直拿到结束）。")
        except KernelLockError:
            self.kernel_running = True
            say("内核在运行（内核锁被占着）。")
        except OSError as exc:
            self.kernel_running = True
            problem(f"取不了内核锁（{exc.strerror or exc}）：按内核可能在运行处理。")

        # 第 4 步：先试一次快的关闸
        self.gate_confirmed = self._close_gate_via_kernel() if self.kernel_running else self._close_gate_by_file()
        if self.gate_confirmed:
            say("开仓闸已确认关上。")
        else:
            problem("开仓闸还没确认关上：先发平仓指令，之后再处理闸和内核。")

        # 第 5 步：向操作员确认一次
        if not self.yes:
            what = f"全部 {count} 笔持仓" if count is not None else "全部持仓（笔数读不到）"
            if _confirm(deps, f"确认让引擎平掉它记录的{what}？输入 y 继续：") != "yes":
                self.final.append(("没有确认：什么指令都没写。", True))
                return EXIT_FAILED

        # X1 §4 第 6 步：引擎不是 alive 时先试应急平仓通道；通道就绪、引擎回来了、或 --send-anyway 才往下写指令
        # X1 §11 V13 (2)（TS2 / TI2）：开关设了时第 6 步一律重判；第 2 步判成活着的，现在仍活着就什么都不打印
        if rescue_state == "alive":
            rescue_state = self._rescue_engine_now()
        if rescue_state is not None and rescue_state != "alive":
            code = self._rescue_route()
            if code is not None:
                return code
            engine_alive = True

        # 第 6 步：引擎死了
        if not engine_alive:
            if not deps.send_anyway:
                for line in self._dead_help():
                    problem(line)
                self.final.append((RESTART_HINT, True))
                return EXIT_UNAVAILABLE
            problem("引擎没在运行，按 --send-anyway 照写指令：引擎在过期时间之前起来就会执行，过期之后只回 expired、不执行。")

        # 第 7 步：写指令
        channel = CommandChannel(layout=self.layout, clock=_WallClock(deps.engine_now_ms))
        self.sending = True       # N11 (3)：从这里起，Ctrl-C 之后找不到文件也可能是写文件的线程还没写完
        try:
            self.sent = asyncio.run(channel.send(op_id=self.op_id, kind="close_all", operator=OPERATOR,
                                                 wait_s=float(deps.wait_s)))
        except OSError as exc:
            what = f"{type(exc).__name__}：{exc.strerror or exc}"
            found = self._find_written()   # N11 (2)：文件可能已经写出（例如写完之后关目录句柄时出错），先找
            if found is not None:
                self._force_gate_after_found()   # X1 §11 V12 (3)：闸没确认关上时先做第 8 步，再打印
                self.final.append((f"写指令时出错（{what}）：平仓指令可能已经写出：{found[0]}，"
                                   f"到期 {self._expiry_text(found[1])}", True))
                self.final.append((UNKNOWN_RESULT, True))
                return EXIT_FAILED
            self.final.append((f"指令目录写不进去（{what}）：没有写出平仓指令。"
                               "请到 Binance 页面核对。", True))
            return EXIT_FAILED
        sent_at = self.mono()
        cid = self.sent.command_op_id
        say(f"已写出平仓指令：操作号 {cid}，过期时间 {_when(self.sent.expires_ms)}。")

        # 第 8 步：指令发出之后再来硬的
        if not self.gate_confirmed:
            if self._hard_close():
                self.gate_confirmed = True
                say("开仓闸已确认关上。")
            else:
                problem(GATE_UNCONFIRMED)

        # 第 9 步：等回执
        ack = self._wait_ack(cid, sent_at)
        if ack is None and self.ack_unwritten:   # X1 §11 V14 (5)：不再说「引擎恢复仍会执行它」
            self.final.append((RESCUE_UNWRITTEN_LAST, True))
            return EXIT_UNAVAILABLE
        if ack is None:
            self.final.append((f"没有等到引擎的回执，结果未知：请到 Binance 页面核对；引擎日志在 {self._log_hint()}；"
                               f"这条指令（操作号 {cid}）还在指令目录里，引擎在 {_when(self.sent.expires_ms)} 之前恢复仍会执行它，"
                               "过期之后只回 expired", True))
            return EXIT_UNAVAILABLE

        # 第 10、11 步：打印回执、复核
        problems, dry = self._judge(ack, cid)
        recheck = self.reader.snapshot()
        if not recheck.available:
            problem(f"复核读不到引擎账本（{recheck.reason}）。")
            problems.append("复核读不到引擎账本")
        else:
            left = self._print_positions(recheck, "复核：引擎账本里现在还记着的持仓")
            if left:
                problem("引擎账本里还有持仓：可能是没平掉，也可能是闸没关上时被重新开了仓。")
                problems.append(f"复核时引擎账本里还有 {left} 笔持仓")
        if not self.gate_confirmed:
            problems.append("开仓闸没有确认关上")

        if problems:
            self.final.append(("结果：没能确认引擎管的仓全部平掉，原因：", True))
            self.final.extend((f"  - {text}", True) for text in problems)
            self.final.append(("请到 Binance 页面核对。", True))
            return EXIT_FAILED
        if dry:
            self.final.append((DRY_LAST_LINE, True))
            return EXIT_DRY
        self.final.append(("结果：真实账户上引擎管的仓已经全部平掉，没有需要再核对的地方。", False))
        return EXIT_OK

    # ---------------------------------------------------------------- 第 1、2 步

    def _pointer(self) -> tuple[EnginePointer | None, str | None]:
        try:
            return read_pointer(self.layout.root), None
        except EngineLedgerUnavailable as exc:
            return None, exc.reason

    def _heartbeat_age(self, snap: Any) -> int | None:
        if not snap.available:
            return None
        heartbeat = _int_text(snap.state.get("heartbeat_ms"))
        return None if heartbeat is None else self.deps.engine_now_ms() - heartbeat

    def _print_positions(self, snap: Any, title: str) -> int | None:
        if not snap.available:
            self.log.say(f"{title}：读不到（{snap.reason}）。")
            return None
        rows = list(snap.positions)
        if not rows:
            self.log.say(f"{title}：没有。")
            return 0
        self.log.say(f"{title}：{len(rows)} 笔")
        for row in rows:
            self.log.say(f"  {row.get('symbol')} {_side(row.get('side'))} 数量 {row.get('amount')}"
                         f"（{row.get('program')}）")
        return len(rows)

    def _engine_alive(self, pointer: EnginePointer | None, heartbeat_age: int | None) -> bool:
        say, problem, deps = self.log.say, self.log.problem, self.deps
        if pointer is None:
            problem("读不到引擎的指向文件：按引擎没在运行处理。")
            return False
        pid = pointer.pid
        if pid <= 0 or not deps.pid_alive(pid):
            problem(f"引擎进程（pid {pid}）不在了：按引擎没在运行处理（不看心跳）。")
            return False
        cmdline = deps.cmdline_of(pid)
        if cmdline is None:
            if heartbeat_age is not None and heartbeat_age <= ENGINE_LOST_MS:
                say(f"读不到进程 {pid} 的命令行；引擎心跳 {heartbeat_age // 1000} 秒前，按引擎在运行处理。")
                return True
            problem(f"读不到进程 {pid} 的命令行，引擎心跳也不新：按引擎没在运行处理。")
            return False
        if ENGINE_CMDLINE_MARK not in cmdline:
            problem(f"进程号 {pid} 现在是别的程序（{cmdline[:80]}）：按引擎没在运行处理。")
            return False
        say(f"引擎进程（pid {pid}）在运行。")
        if heartbeat_age is None:
            problem("引擎进程在，但读不到心跳；指令照发。")
        elif heartbeat_age > ENGINE_LOST_MS:
            problem(f"引擎进程在，但心跳已 {heartbeat_age // 1000} 秒没有更新，可能卡住；指令照发。")
        return True

    # ---------------------------------------------------------------- 第 4、8 步：关闸

    def _settings_verdict(self) -> tuple[bool, dict | None, str]:
        """只看 ``control/settings.json``：(闸已关, 读到的内容, 说明)。闸已关 = 引擎不会再开新仓。"""
        try:
            data = json.loads(self.layout.settings.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return True, None, "设置文件不存在：引擎不会开仓"
        except (OSError, ValueError):
            return True, None, "设置文件读不懂：引擎不会开仓"
        if not isinstance(data, dict) or not _is_int(data.get("written_ms")):
            return True, None, "设置文件读不懂：引擎不会开仓"
        age = self.deps.engine_now_ms() - data["written_ms"]
        if data.get("gate") == "stopped":
            return True, data, "设置文件里的开仓闸是已停止"
        if age > SETTINGS_FRESH_MS:
            return True, data, f"设置文件已 {age // 1000} 秒没有更新：引擎已经因为设置过期不开仓"
        if data.get("gate") != "running" or not _is_int(data.get("settings_version")):
            return True, data, "设置文件读不懂：引擎不会开仓"
        return False, data, "设置文件里的开仓闸是运行中"

    def _gate_closed_now(self) -> bool:
        closed, _, text = self._settings_verdict()
        (self.log.say if closed else self.log.problem)(text + "。")
        return closed

    def _kernel_client(self, token: str, deadline: float) -> KernelClient | None:
        """问内核用的客户端；第 4 步的总时限已经用完时返回 None。每个请求的超时取 min(3 秒, 剩下的时间)（N10 (2)）。"""
        remaining = deadline - self.mono()
        if remaining <= 0:
            return None
        settings = self.settings
        if self.deps.kernel_transport is not None:
            transport = self.deps.kernel_transport(settings)
        else:
            timeout = min(KERNEL_TIMEOUT_S, remaining)
            transport = HttpTransport(settings.kernel_host, settings.kernel_port, connect_timeout_s=timeout,
                                      timeout_s=timeout)
        return KernelClient(transport, token)

    def _out_of_time(self) -> bool:
        self.log.problem(GATE_BUDGET_ASK)
        return self._gate_closed_now()

    def _close_gate_via_kernel(self) -> bool:
        say, problem, settings = self.log.say, self.log.problem, self.settings
        deadline = self.mono() + GATE_BUDGET_S
        try:
            token = read_local_token(settings.local_token_path)
        except TokenFileError as exc:
            problem(f"问不了内核：{exc.message}")
            return self._gate_closed_now()
        where = f"{settings.kernel_host}:{settings.kernel_port}"
        client = self._kernel_client(token, deadline)
        if client is None:
            return self._out_of_time()
        try:
            state = client.get("/state")
        except KernelUnreachable as exc:
            problem(f"内核（{where}）没有答复：{exc}。")
            return self._gate_closed_now()
        except KernelRefused as exc:
            problem(f"内核拒绝了取状态：{exc.message}（{exc.code}）。")
            return self._gate_closed_now()
        model = state.get("model") if isinstance(state, dict) else None
        model = model if isinstance(model, dict) else {}
        gate, version = model.get("gate"), model.get("version")
        if gate == "running":
            if not _is_int(version):
                problem("内核的状态里没有模型状态版本，发不了停止。")
                return self._gate_closed_now()
            stop_id = f"{self.op_id}-stop"
            client = self._kernel_client(token, deadline)
            if client is None:
                return self._out_of_time()
            try:
                client.post("/ops/stop", {"op_id": stop_id, "model_version": version})
            except KernelUnreachable as exc:
                if exc.kind == "connect":       # 连接都没建立：停止请求肯定没送到，不白等
                    problem(f"请内核停止开仓时连不上内核（{exc}）：停止请求没有送到。")
                    return self._gate_closed_now()
                # 连上之后等答复超时或出错：内核可能已经受理（引擎模式的停止先写设置文件再现读账本），照样看文件（N10 (1)）
                problem(f"请内核停止开仓时没有得到完整的答复：{exc}。")
                say(f"内核可能已经收到停止请求：接着每秒看一次设置文件，最多 {GATE_POLL_TIMES} 秒。")
            except KernelRefused as exc:
                problem(f"内核拒绝了停止开仓：{exc.message}（{exc.code}）。")
                return self._gate_closed_now()
            else:
                say(f"已请内核停止开仓（操作号 {stop_id}）。")
        else:
            say(f"内核说开仓闸是 {gate}。")
        for attempt in range(GATE_POLL_TIMES + 1):
            closed, _, text = self._settings_verdict()
            if closed:
                say(text + "。")
                return True
            if attempt == GATE_POLL_TIMES:
                break
            remaining = deadline - self.mono()
            if remaining <= 0:
                problem(GATE_BUDGET_POLL)
                return False
            self.sleep(min(1.0, remaining))
        problem(f"等了 {GATE_POLL_TIMES} 秒，设置文件里的开仓闸仍是运行中。")
        return False

    def _close_gate_by_file(self) -> bool:
        """内核没在运行（拿着内核锁）：设置文件新鲜且是运行中时，取写入锁、只改三个键后原子写回。"""
        say, problem = self.log.say, self.log.problem
        closed, _, text = self._settings_verdict()
        if closed:
            say(text + "。")
            return True
        if self.writer_lock is None:
            try:
                self.writer_lock = acquire_writer_lock(self.layout)
            except OSError as exc:
                problem(f"拿不到桥接目录的写入锁（{type(exc).__name__}：{exc.strerror or exc}）：改不了设置文件。")
                return False
        closed, data, text = self._settings_verdict()   # 拿到锁之后再读一次，改的是这一份
        if closed or data is None:
            say(text + "。")
            return True
        document = dict(data)
        document["gate"] = "stopped"
        document["written_ms"] = self.deps.engine_now_ms()
        document["settings_version"] = data["settings_version"] + 1
        try:
            atomic_write_json(self.layout.settings, document)
        except OSError as exc:
            problem(f"设置文件写不进去（{type(exc).__name__}：{exc.strerror or exc}）。")
            return False
        say(f"内核没在运行：已把设置文件的开仓闸改成已停止（设置版本 {document['settings_version']}）。")
        return True

    def _hard_close(self) -> bool:
        """第 8 步：内核在运行 → 写停用标记、停内核（核对命令行后 SIGTERM，不退就 SIGKILL）、取内核锁；然后照第 4 步改文件。"""
        self.log.say("开仓闸没确认关上，平仓指令已经发出：现在停内核、改设置文件。")
        if self.kernel_lock is None:
            if _write_marker(self.settings, self.log) is None:
                return False
            self.marker_written = True
            if not _stop_kernel(self.settings, self.deps, self.log, self.sleep, self.mono):
                return False
            try:
                self.kernel_lock = acquire_kernel_lock(self.settings.kernel_lock_path)
            except (KernelLockError, OSError) as exc:
                self.log.problem(f"停了内核之后仍取不到内核锁：{exc}。")
                return False
        return self._close_gate_by_file()

    # ---------------------------------------------------------------- 第 9、10 步：回执

    def _read_ack(self, cid: str) -> dict | None:
        try:
            data = json.loads((self.layout.acks / f"{cid}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _wait_ack(self, cid: str, sent_at: float) -> dict | None:
        wait_s = float(self.deps.wait_s)
        next_note = sent_at + PROGRESS_EVERY_S
        via_rescue = getattr(self, "via_rescue", False)   # X1 §4 第 9 步：走通道时每 5 秒看一次通道还在不在
        next_check, relaunched = sent_at + rescue_mod.RESCUE_ACK_SLICE_S, False
        while True:
            ack = self._read_ack(cid)
            if ack is not None:
                return ack
            now = self.mono()
            if via_rescue and now >= next_check:
                next_check += rescue_mod.RESCUE_ACK_SLICE_S
                phase, status = self._rescue_channel()
                if phase == "none" and rescue_mod.unacked(status, cid):   # X1 §11 V13 (1)：执行完、回执没写出就退出了
                    self.log.problem("应急平仓通道已经执行了这条指令，但回执没能写出来")
                    self.ack_unwritten = True
                    return None
                if not relaunched and phase == "none":
                    relaunched = True
                    self._rescue_relaunch()
            if now - sent_at >= wait_s:
                if via_rescue and rescue_mod.unacked(self._rescue_channel()[1], cid):
                    self.log.problem("应急平仓通道已经执行了这条指令，但回执没能写出来")
                    self.ack_unwritten = True
                return None
            if now >= next_note:
                who = "应急平仓通道" if via_rescue else "引擎"     # X1 §11 V12 (4)：走通道时用通道的说法
                self.log.say(f"还在等{who}的回执……（已等 {int(now - sent_at)} 秒，最多等 {wait_s:g} 秒）")
                next_note += PROGRESS_EVERY_S
            self.sleep(ACK_POLL_S)

    def _judge(self, ack: dict, cid: str) -> tuple[list[str], bool]:
        """打印回执，返回（不能算成功的原因, 回执是不是演练模式）。"""
        say, problem = self.log.say, self.log.problem
        status, reason, mode = ack.get("status"), ack.get("reason"), ack.get("mode")
        say(f"引擎的回执：状态 {status}" + (f"（{reason}）" if reason else "") + f"，模式 {mode}。")
        problems: list[str] = []
        if ack.get("op_id") != cid:             # N10 (5)：回执要和发出去的指令对得上
            problem(f"回执的操作号和发出去的不一致（{ack.get('op_id')!r}）。")
            problems.append("回执的操作号和发出去的不一致")
        if ack.get("kind") != "close_all":
            problem(f"回执的指令类型不是 close_all（{ack.get('kind')!r}）。")
            problems.append("回执的指令类型不是 close_all")
        dry = mode == "dry"
        if mode not in ("live", "dry"):
            problems.append(f"回执里的模式读不懂（{mode!r}）")
        if status != "ok":
            problems.append(f"回执状态是 {status}" + (f"（{reason}）" if reason else ""))
        rows = ack.get("per_position")
        if not isinstance(rows, list):
            problems.append("回执里的逐仓明细读不懂")
            rows = []
        for row in rows:
            if not isinstance(row, dict):
                problem("  逐仓明细里有一项读不懂。")
                problems.append("逐仓明细里有一项读不懂")
                continue
            symbol, result, why, left = row.get("symbol"), row.get("result"), row.get("reason"), row.get("remaining_amount")
            name = f"{symbol} {_side(row.get('side'))}"
            if result in ("closed", "already_flat"):
                if _exactly_zero(left):
                    say(f"  {name}：平掉（{result}）。")
                    continue
                rest = (f"交易所上还剩 {left}" if isinstance(left, (int, float)) and not isinstance(left, bool)
                        else "没读到剩余数量")
                problem(f"  {name}：下了平仓单，但{rest}：请到 Binance 页面核对。")
                problems.append(f"{name} {rest}")
            elif result == "failed":
                problem(f"  {name}：没平掉（{why or '没有说明'}）。")
                problems.append(f"{name} 没平掉")
            elif result == "skipped" and why == "no_engine_record":
                problem(f"  {name}：账户里有、引擎没有记录，数量 {left}：本命令没有动它，请到 Binance 页面处理。")
                problems.append(f"{name} 账户里有、引擎没有记录")
            elif result == "skipped" and why == "no_engine_position":   # §13 M4
                problem(f"  {symbol} {_side(row.get('side'))}：发指令时引擎已经没有这笔仓（可能刚被引擎自己平掉），"
                        "请到持仓页或交易所页面核对。")
                problems.append(f"{name} 发指令时引擎已经没有这笔仓")
            else:
                problem(f"  {name}：结果 {result}（{why or '没有说明'}）：请到 Binance 页面核对。")
                problems.append(f"{name} 结果 {result}")
        warnings = ack.get("warnings")
        if not isinstance(warnings, list):
            problems.append("回执里的警告读不懂")
            warnings = []
        for text in warnings:
            problem(f"  引擎的警告（原文）：{text}")
        if warnings:
            problems.append(f"回执带 {len(warnings)} 条警告")
        if "account_positions_unreadable" in warnings:
            problem("引擎平完之后没能读到账户持仓：账户里有没有引擎没记录的仓，不知道，请到 Binance 页面核对。")
        if getattr(self, "rescue_unit", None) is not None:   # X1 §4 第 10 步：两种止损单警告给中文
            for text in warnings:
                line = _stop_warning_text(text)
                if line is not None:
                    problem(line)
        return problems, dry

    # ---------------------------------------------------------------- X1 §4：应急平仓通道（只在设置里有通道开关时走到）

    def _rescue_engine_state(self, snap: Any, *, announce: bool = False) -> str:
        """引擎的四种状态（和内核同一个 ``engine_state``）。快照的启动编号和指向文件不一致时重读一次（§11 V3 (a)）。"""
        beat = rescue_mod.beat_of(snap)
        if beat.available and beat.boot_id != rescue_mod.pointer_boot_id(self.layout.root):
            beat = rescue_mod.beat_of(self.reader.snapshot())
        state = rescue_mod.engine_state(self.layout.root, beat, self.deps.engine_now_ms(), pid_alive=self.deps.pid_alive,
                                        cmdline_of=self.deps.cmdline_of)
        if announce and state == "starting":
            self.log.problem("引擎进程在，但还没有开始执行指令（正在启动）")
        return state


    def _rescue_engine_now(self) -> str:
        return self._rescue_engine_state(self.reader.snapshot())


    def _rescue_channel(self) -> tuple[str, dict | None]:
        status = rescue_mod.read_rescue_status(self.layout.root)
        phase = rescue_mod.rescue_phase(status, self.deps.engine_now_ms(), pid_alive=self.deps.pid_alive,
                                        cmdline_of=self.deps.cmdline_of)
        return phase, status


    def _rescue_run(self) -> Any:
        """启动命令：注入的优先；没注入时只有 ``allow_real_commands`` 为真（真的入口）才用真的。"""
        if self.deps.run_command is not None:
            return self.deps.run_command
        if self.deps.allow_real_commands:
            return rescue_mod.real_systemctl_run
        return None


    def _system_scope(self) -> bool:
        return getattr(self.settings, "engine_rescue_scope", "user") == "system"

    def _dead_help(self) -> tuple[str, ...]:
        return ENGINE_DEAD_HELP_SYSTEM if self._system_scope() else ENGINE_DEAD_HELP

    def _log_hint(self) -> str:
        return ENGINE_LOG_HINT_SYSTEM if self._system_scope() else ENGINE_LOG_HINT

    def _rescue_start_once(self) -> tuple[bool, str]:
        run = self._rescue_run()
        if run is None:
            return False, rescue_mod.NO_RUN_LINE
        return rescue_mod.start_unit(self.rescue_unit, run, scope=getattr(self.settings, "engine_rescue_scope", "user"))


    def _rescue_refuse(self, reason: str) -> int | None:
        """通道用不了：打印原因和 5.5 的办法，退出码 3；加了 --send-anyway 照写指令（返回 None）。"""
        problem = self.log.problem
        problem(reason)
        if self.deps.send_anyway:
            problem("引擎没在运行，按 --send-anyway 照写指令：引擎在过期时间之前起来就会执行，过期之后只回 expired、不执行。")
            return None
        for line in self._dead_help():
            problem(line)
        self.final.append((RESTART_HINT, True))
        return EXIT_UNAVAILABLE


    def _rescue_ready(self, status: dict | None) -> None:
        status = status if isinstance(status, dict) else {}
        mode = MODE_TEXT.get(str(status.get("mode")), "模式未知")
        self.log.say(f"引擎没在运行：由应急平仓通道执行（{mode}，进程 {status.get('pid')}）")
        self.via_rescue = True
        return None


    def _rescue_route(self) -> int | None:
        """X1 §4 第 6 步 (0)–(d)：返回 None = 往下写指令（交给通道或引擎），否则是退出码。

        开头重读快照、重判引擎（§11 V11 (9)）：第 2 步到这里中间隔着交互确认，可能已经过了几分钟。"""
        say = self.log.say
        snap = self.reader.snapshot()
        state = self._rescue_engine_state(snap)
        if state == "alive":
            say("引擎已恢复，指令交给引擎")
            return None
        if state == "unknown":                                                   # (0)
            return self._rescue_refuse("读不到引擎的指向文件，应急平仓通道也用不了")
        phase, status = self._rescue_channel()
        if phase == "ready":                                                     # (a)
            return self._rescue_ready(status)
        if phase == "stuck":
            return self._rescue_refuse(rescue_mod.R5_TEXT)
        if phase != "starting":
            beat = rescue_mod.beat_of(snap)
            just_died = state == "dead" and rescue_mod.recently_beat(beat, self.deps.engine_now_ms())
            if state == "starting" or just_died:                                 # (b)
                limit = rescue_mod.RESCUE_ENGINE_SETTLE_S
                say(f"引擎{'正在启动' if state == 'starting' else '刚停止'}：先等它最多 {limit:g} 秒")
                began = self.mono()
                next_note = began + PROGRESS_EVERY_S
                while True:
                    self.sleep(1.0)
                    phase, status = self._rescue_channel()
                    if phase == "ready":
                        return self._rescue_ready(status)
                    if phase == "starting":     # X1 §11 V13 (3)（TI3）：有人起了通道：等它就绪，不判 R3、不再启动
                        return self._rescue_start(launch=False)
                    snap = self.reader.snapshot()
                    state = self._rescue_engine_state(snap)
                    if state == "alive":
                        say("引擎已恢复，指令交给引擎")
                        return None
                    if state == "unknown":
                        return self._rescue_refuse("读不到引擎的指向文件，应急平仓通道也用不了")
                    if state == "dead" and not rescue_mod.recently_beat(rescue_mod.beat_of(snap),
                                                                        self.deps.engine_now_ms()):
                        break
                    elapsed = self.mono() - began
                    if elapsed >= limit:
                        break
                    if self.mono() >= next_note:
                        say(RESCUE_WAIT_NOTE.format(elapsed=int(elapsed), limit=f"{limit:g}"))
                        next_note += PROGRESS_EVERY_S
            if self.rescue_unit == rescue_mod.RESCUE_UNIT_MANUAL:               # (d) 手动方式、通道不在
                return self._rescue_refuse(rescue_mod.R3_TEXT)
        return self._rescue_start(launch=phase != "starting")                    # (c)


    def _rescue_start(self, *, launch: bool) -> int | None:
        """X1 §4 第 6 步 (c)：照内核 §3.3 第 5 步的规则启动并等通道。"""
        say = self.log.say
        t0_ms = self.deps.engine_now_ms()
        began = self.mono()
        launches, last_launch = 0, None
        limit = rescue_mod.RESCUE_START_TIMEOUT_S
        if launch:
            say(f"引擎没在运行：启动应急平仓通道 {self.rescue_unit}（只平仓）……")
            ok, line = self._rescue_start_once()
            launches, last_launch = 1, self.mono()
            if not ok:
                return self._rescue_refuse(rescue_mod.R1_TEXT.format(line=line or "没有输出"))
        next_note = began + PROGRESS_EVERY_S
        status: dict | None = None
        while True:
            self.sleep(1.0)
            if self._rescue_engine_now() == "alive":
                say("引擎已被拉起，指令交给引擎")
                return None
            phase, status = self._rescue_channel()
            reason = rescue_mod.failed_since(status, t0_ms)
            if reason is not None:
                if rescue_mod.is_lock_failure(status):
                    settle_began = self.mono()
                    while self.mono() - settle_began < rescue_mod.RESCUE_LOCK_SETTLE_S:
                        self.sleep(1.0)
                        if self._rescue_engine_now() == "alive":
                            say("引擎已被拉起，指令交给引擎")
                            return None
                    return self._rescue_refuse(rescue_mod.R6_TEXT)
                return self._rescue_refuse(rescue_mod.R4_TEXT.format(reason=rescue_mod.reason_text(reason)))
            if phase == "stuck":
                return self._rescue_refuse(rescue_mod.R5_TEXT)
            if phase == "ready":
                return self._rescue_ready(status)
            now = self.mono()
            if (phase == "none" and self.rescue_unit != rescue_mod.RESCUE_UNIT_MANUAL
                    and launches < rescue_mod.RESCUE_LAUNCH_MAX
                    and (last_launch is None or now - last_launch >= rescue_mod.RESCUE_RELAUNCH_S)):
                launches += 1
                say(f"还看不到应急平仓通道，再启动一次（第 {launches} 次）……")
                ok, line = self._rescue_start_once()
                last_launch = self.mono()
                if not ok:
                    return self._rescue_refuse(rescue_mod.R1_TEXT.format(line=line or "没有输出"))
            elapsed = self.mono() - began
            if elapsed >= limit:
                return self._rescue_refuse(rescue_mod.R2_TEXT.format(seconds=f"{limit:g}",
                                                                     last=rescue_mod.status_brief(status)))
            if self.mono() >= next_note:
                say(RESCUE_START_NOTE.format(elapsed=int(elapsed), limit=f"{limit:g}"))
                next_note += PROGRESS_EVERY_S


    def _rescue_relaunch(self) -> None:
        """X1 §4 第 9 步：等回执时通道已经不在了 → 打印一行、再启动一次（整个等待里最多 1 次；手动方式不启动）。"""
        self.log.problem("应急平仓通道已退出")
        if self.rescue_unit == rescue_mod.RESCUE_UNIT_MANUAL:
            return
        ok, line = self._rescue_start_once()
        if ok:
            self.log.say(f"已再启动一次应急平仓通道 {self.rescue_unit}，接着等回执。")
        else:
            self.log.problem(f"应急平仓通道再启动失败（{line or '没有输出'}），接着等回执。")


# ---------------------------------------------------------------- X1 §4：应急平仓通道用的文字和帮手
#
# 只有部署标记带着通道开关（settings.engine_rescue_unit 不是 None）时才用到。判法、文字和内核共用 ``bridge.rescue``：
# 引擎的四种状态、通道的状态、R1–R6、唯一的启动命令。

RESCUE_WAIT_NOTE = "还在等引擎恢复……（已等 {elapsed} 秒，最多等 {limit} 秒）"
RESCUE_START_NOTE = "还在等应急平仓通道就绪……（已等 {elapsed} 秒，最多等 {limit} 秒）"
MODE_TEXT = {"dry": "演练", "live": "真实"}
_STOP_NOT_REPLACED_RE = re.compile(r"^\s*(\S+?):\s*stop_order_not_replaced\s+old_id=(\S+)")
_STOP_CANCEL_PENDING_RE = re.compile(r"^\s*(\S+?):\s*stop_cancel_pending\s+(\S+)")


def _stop_warning_text(text: Any) -> str | None:
    """回执里两种止损单警告 → 中文（X1 §4 第 10 步，评审 B5）；别的警告 → None。"""
    text = str(text)
    match = _STOP_NOT_REPLACED_RE.match(text)
    if match is not None:
        return (f"{match.group(1)} 剩余的仓可能没有交易所止损单（旧单号 {match.group(2)}）："
                "引擎不在，没有程序会补挂，请尽快处理")
    match = _STOP_CANCEL_PENDING_RE.match(text)
    if match is not None:
        return f"{match.group(1)} 的旧止损单没撤掉，单号 {match.group(2)}"
    return None
