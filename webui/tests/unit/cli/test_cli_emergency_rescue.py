"""命令行应急平仓在引擎不在时先试应急平仓通道（P4 补充约定 X1 §4：第 2、6、9、10、12 步）。

搭法照 ``test_cli_emergency_engine.py`` 的 ``Harness``：桥接目录、引擎账本、运行目录都在 ``tmp_path``，进程表、时钟、
提问是替身，「执行方」（引擎或通道）由 ``bridge_kit.FakeEngine`` 充当，在每次 ``sleep`` 时看一次指令目录。
启动命令一律是注入的假 ``run_command``；真的 ``real_systemctl_run`` 被公共夹具换掉，``allow_real_commands`` 缺省为假。
单元名档要求桥接目录是缺省的，而这里的桥接目录在 ``tmp_path``：所以单元名的用例直接调引擎流程（设置里填上单元名），
``manual`` 的用例经 ``main`` 和环境变量走完整的入口。不开套接字、不起子进程、不发真信号。
"""
from __future__ import annotations

import dataclasses
import subprocess
from io import StringIO
from typing import Any, Callable

import pytest

from cli_kit import Result
from dmr_kernel.bridge import rescue
from dmr_kernel.cli import deployment
from dmr_kernel.cli.emergency import EmergencyDeps
from dmr_kernel.cli.emergency import engine as engine_flow
from dmr_kernel.cli.main import WEBUI_ROOT
from dmr_kernel.settings import load_settings
from test_cli_emergency_engine import ENGINE_PID, NOW, OP_ID, Harness, closed, write_deployment_marker
from tests.unit.bridge.bridge_kit import read_json, write_json, write_pointer

RESCUE_PID = 6161
RESCUE_CMD = "/venv/bin/python -B bit/bit_multi_rescue.py"
UNIT = "dmr-engine-rescue.service"
HELP = list(engine_flow.ENGINE_DEAD_HELP)
TAIL = "需要马上平仓请在 Binance 页面上操作"


def lines(text: str) -> list[str]:
    return text.splitlines()


class RescueHarness(Harness):
    """``Harness`` 加上通道：状态文件、进程表里的通道进程、假的启动命令、按时刻改世界的剧本。"""

    def __init__(self, tmp_path, **kwargs: Any) -> None:
        kwargs.setdefault("mode", "dry")
        kwargs.setdefault("heartbeat_age_s", 120.0)               # 缺省：引擎早就不在了（不是刚死）
        super().__init__(tmp_path, **kwargs)
        self.world.alive.discard(ENGINE_PID)
        self.ticks: list[Callable[[], None]] = []
        self.launches: list[dict[str, Any]] = []
        self.launch_returncode = 0
        self.launch_stderr = ""
        self.ready_after_s: float | None = 3.0

    def sleep(self, seconds: float) -> None:
        self.world.sleep(seconds)
        for tick in list(self.ticks):
            tick()
        if self.plan is not None:
            self.engine.poll_once()

    def status(self, **fields: Any) -> None:
        now = self.now_ms()
        doc = {"schema": 1, "pid": RESCUE_PID, "started_ms": now, "heartbeat_ms": now, "loop_ms": now, "mode": "dry",
               "program": "short", "state": "ready", "step": None, "reason": None, "exit_code": None,
               "engine_boot_id": "boot-a", "commands_done": 0, "last_op_id": None, "unacked_ops": [],
               "idle_deadline_ms": now + 180_000, "rss_kb": 300_000}
        doc.update(fields)
        write_json(self.bridge / "rescue_current.json", doc)

    def channel_up(self, **fields: Any) -> None:
        self.world.alive.add(RESCUE_PID)
        self.world.cmdlines[RESCUE_PID] = RESCUE_CMD
        self.status(**fields)
        if not any(getattr(t, "keeps_channel", False) for t in self.ticks):
            def keep() -> None:                                   # 通道的状态线程：每次都更新心跳
                if RESCUE_PID in self.world.alive:
                    self.status(**fields)
            keep.keeps_channel = True
            self.ticks.append(keep)

    def run_command(self, argv, **kwargs):
        self.launches.append({"argv": list(argv), **kwargs, "gate": self.settings()["gate"], "at": self.world.now})
        self.events.append("launch")
        if self.launch_returncode == 0 and self.ready_after_s is not None:
            due = self.world.now + self.ready_after_s
            self.ticks.append(lambda: self.channel_up() if self.world.now >= due
                              and RESCUE_PID not in self.world.alive else None)
        return subprocess.CompletedProcess(argv, self.launch_returncode, "", self.launch_stderr)

    def deps(self, **overrides: Any) -> EmergencyDeps:
        fields = dict(adapter_factory=self.em.factory, send_signal=self.world.send_signal,
                      pid_alive=self.world.pid_alive, cmdline_of=self.world.cmdline_of, sleep=self.sleep,
                      monotonic=self.world.monotonic, now_ms=self.now_ms, ask=self.ask,
                      kernel_transport=lambda settings: self.kernel, op_id_factory=lambda: OP_ID,
                      engine_now_ms=self.now_ms, run_command=self.run_command)
        fields.update(overrides)
        return EmergencyDeps(**fields)

    def run_unit(self, unit: str = UNIT, **overrides: Any) -> Result:
        """单元名档：设置里直接填上单元名（桥接目录在 tmp_path，过不了 load_settings 的缺省目录校验）。"""
        settings = dataclasses.replace(load_settings(self.env(), webui_root=WEBUI_ROOT), engine_rescue_unit=unit)
        out, err = StringIO(), StringIO()
        code = engine_flow.run(settings, yes=True, out=out, err=err, deps=self.deps(**overrides))
        return Result(code, out.getvalue(), err.getvalue())


@pytest.fixture
def h(tmp_path):
    harness = RescueHarness(tmp_path)
    yield harness
    harness.close()


@pytest.fixture
def make(tmp_path):
    made: list[RescueHarness] = []

    def factory(**kwargs: Any) -> RescueHarness:
        harness = RescueHarness(tmp_path, **kwargs)
        made.append(harness)
        return harness

    yield factory
    for harness in made:
        harness.close()


def assert_rescue_reminders(result: Result) -> None:
    out = lines(result.out)
    assert "本次由应急平仓通道执行；它空闲约 3 分钟后自动退出" in out
    assert "通道退出之后引擎不会自己回来，请项目总开发师启动引擎单元" in out


# ================================================================ 通道就绪 / 启动后就绪


def test_a_dead_engine_and_a_ready_channel_writes_the_command_for_the_channel(h):
    h.channel_up()
    result = h.run(env=h.env(DMR_ENGINE_RESCUE_UNIT="manual"))     # manual 经 main 和环境变量走完整入口

    assert result.code == 4, result.text                         # 演练：4
    assert f"引擎没在运行：由应急平仓通道执行（演练，进程 {RESCUE_PID}）" in lines(result.out)
    assert h.engine.executed == [OP_ID] and h.launches == []
    assert_rescue_reminders(result)
    h.assert_no_trading()


def test_a_dead_engine_and_a_started_channel_writes_the_command_after_it_is_ready(h):
    result = h.run_unit()

    assert result.code == 4, result.text
    out = lines(result.out)
    assert f"引擎没在运行：启动应急平仓通道 {UNIT}（只平仓）……" in out
    assert f"引擎没在运行：由应急平仓通道执行（演练，进程 {RESCUE_PID}）" in out
    assert len(h.launches) == 1
    launch = h.launches[0]
    assert launch["argv"][1:] == ["--user", "start", "--no-block", UNIT] and launch["argv"][0].endswith("systemctl")
    assert set(launch["env"]) <= {"PATH", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"}
    assert launch["gate"] == "stopped"                            # 先后：关闸在启动通道之前
    assert h.engine.executed == [OP_ID]
    assert_rescue_reminders(result)


# ================================================================ 不启动、不写


def test_without_a_pointer_the_channel_is_not_started_and_nothing_is_written(h):
    (h.bridge / "engine_current.json").unlink()
    result = h.run_unit()

    assert result.code == 3
    err = lines(result.err)
    assert "读不到引擎的指向文件，应急平仓通道也用不了" in err
    start = err.index(HELP[0])
    assert err[start:start + len(HELP)] == HELP
    assert h.launches == [] and h.commands() == [] and h.archived() == []


def test_a_starting_engine_that_gets_alive_after_15_seconds_takes_the_command_itself(h):
    started = NOW - 2_000
    h.kit.start(boot_id="boot-s", pid=ENGINE_PID, mode="dry", started_ms=started, heartbeat_ms=started)
    write_pointer(h.bridge, mode="dry", boot_id="boot-s", pid=ENGINE_PID, started_ms=started)
    h.world.alive.add(ENGINE_PID)
    h.ticks.append(lambda: h.kit.heartbeat(h.now_ms()) if h.world.now >= 15 else None)

    result = h.run_unit()

    assert result.code == 4, result.text
    err, out = lines(result.err), lines(result.out)
    assert "引擎进程在，但还没有开始执行指令（正在启动）" in err
    assert "引擎正在启动：先等它最多 45 秒" in out
    assert "引擎已恢复，指令交给引擎" in out
    assert h.launches == [] and h.engine.executed == [OP_ID]
    assert "本次由应急平仓通道执行；它空闲约 3 分钟后自动退出" not in out


@pytest.mark.parametrize("case", ["start_failed", "not_ready", "manual"])
def test_start_failure_timeout_and_manual_end_with_3_and_an_empty_command_dir(h, case):
    if case == "start_failed":
        h.launch_returncode, h.launch_stderr = 1, "Failed to start dmr-engine-rescue.service: Unit not found."
        result = h.run_unit()
        reason = ("引擎没在运行，应急平仓通道启动失败（Failed to start dmr-engine-rescue.service: Unit not found.），"
                  f"指令没有发出。请联系项目总开发师；{TAIL}")
    elif case == "not_ready":
        h.ready_after_s = None
        result = h.run_unit()
        reason = ("引擎没在运行，应急平仓通道 90 秒内没有就绪（没有看到通道的状态文件），指令没有发出。"
                  f"请稍后重试或联系项目总开发师；{TAIL}")
        assert [launch["at"] for launch in h.launches] == [0.0, 45.0]
    else:
        result = h.run(env=h.env(DMR_ENGINE_RESCUE_UNIT="manual"))
        reason = ("引擎没在运行，应急平仓通道也没有在运行（本机设为手动启动），指令没有发出。"
                  f"请项目总开发师在主机上启动应急平仓通道后重试；{TAIL}")
        assert h.launches == []

    assert result.code == 3
    err = lines(result.err)
    assert reason in err
    start = err.index(HELP[0])
    assert err[start:start + len(HELP)] == HELP                   # 5.5 的办法
    assert h.commands() == [] and h.archived() == []


def test_a_stuck_channel_is_r5_and_3(h):
    h.channel_up(loop_ms=NOW - 60_000)
    result = h.run_unit()
    assert result.code == 3
    assert (f"引擎没在运行，应急平仓通道在运行但没有响应，指令没有发出。请联系项目总开发师（停掉通道单元后重试）；{TAIL}"
            in lines(result.err))
    assert h.commands() == [] and h.launches == []


def test_send_anyway_still_writes_when_the_channel_cannot_start(h):
    h.launch_returncode, h.launch_stderr = 1, "boom"
    h.plan = None                                                  # 没有执行方：没有回执
    result = h.run_unit(send_anyway=True, wait_s=30.0)

    assert result.code == 3
    assert ("引擎没在运行，按 --send-anyway 照写指令：引擎在过期时间之前起来就会执行，过期之后只回 expired、不执行。"
            in lines(result.err))
    [command] = h.commands()
    assert read_json(command)["kind"] == "close_all"


def test_without_an_injected_command_and_without_permission_the_start_fails(h, monkeypatch):
    monkeypatch.setattr(rescue.subprocess, "run", lambda *a, **k: pytest.fail("subprocess.run 被调到了"))
    result = h.run_unit(run_command=None)                          # allow_real_commands 缺省为假

    assert result.code == 3
    assert (f"引擎没在运行，应急平仓通道启动失败（没有可用的启动命令），指令没有发出。请联系项目总开发师；{TAIL}"
            in lines(result.err))
    assert h.commands() == []


# ================================================================ 第 9、10 步


def test_a_stop_order_not_replaced_warning_gets_the_chinese_line_and_exit_1(h):
    h.channel_up()
    h.plan = {"status": "ok", "per_position": [closed("EULUSDT"), closed("ADAUSDT", "short")],
              "warnings": ["EULUSDT: stop_order_not_replaced old_id=123 (old order may still be live with the old "
                           "quantity, or no stop order exists)", "ADAUSDT: stop_cancel_pending 55,56"]}
    result = h.run_unit()

    assert result.code == 1
    err = lines(result.err)
    assert "EULUSDT 剩余的仓可能没有交易所止损单（旧单号 123）：引擎不在，没有程序会补挂，请尽快处理" in err
    assert "ADAUSDT 的旧止损单没撤掉，单号 55,56" in err


def test_a_channel_that_exits_while_waiting_is_started_once_more(h):
    h.channel_up()
    h.plan = None                                                  # 先不执行

    def vanish() -> None:
        if h.world.now >= 2 and not h.launches and RESCUE_PID in h.world.alive:
            h.world.alive.discard(RESCUE_PID)
            h.status(state="exited", reason="signal", exit_code=0)
    h.ticks.insert(0, vanish)

    def execute_after_relaunch() -> None:
        if h.launches and RESCUE_PID in h.world.alive:
            h.plan = {"status": "ok", "per_position": [closed("EULUSDT"), closed("ADAUSDT", "short")]}
    h.ticks.append(execute_after_relaunch)
    result = h.run_unit()

    assert result.code == 4, result.text
    assert "应急平仓通道已退出" in lines(result.err)
    assert len(h.launches) == 1 and h.engine.executed == [OP_ID]


def test_a_timeout_with_the_command_in_unacked_ops_says_so(h):
    h.channel_up(unacked_ops=[OP_ID])
    h.plan = None
    result = h.run_unit(wait_s=6.0)

    assert result.code == 3
    assert "应急平仓通道已经执行了这条指令，但回执没能写出来" in lines(result.err)


# ================================================================ 标记里没有开关：和 P4 逐行相同


def test_a_marker_without_the_switch_behaves_exactly_as_p4_even_with_a_terminal_variable(h):
    write_deployment_marker(h)
    plain = h.run(env={"DMR_BRIDGE_DIR": str(h.bridge)}, probe=deployment.probe)
    h.write_settings(gate="running", age_s=2.0)                    # 第一遍把闸关了：放回原样再跑第二遍
    with_var = h.run(env={"DMR_BRIDGE_DIR": str(h.bridge), "DMR_ENGINE_RESCUE_UNIT": "manual"}, probe=deployment.probe)

    assert (plain.code, with_var.code) == (3, 3)
    assert lines(plain.out) == lines(with_var.out) and lines(plain.err) == lines(with_var.err)
    err = lines(plain.err)
    assert f"引擎进程（pid {ENGINE_PID}）不在了：按引擎没在运行处理（不看心跳）。" in err
    start = err.index(HELP[0])
    assert err[start:start + len(HELP)] == HELP
    assert err[-1] == "引擎可能正在被服务管理器拉起：10 到 20 秒后重跑本命令"
    assert not any("应急平仓通道" in line for line in lines(plain.out) + err)
    assert h.launches == [] and h.commands() == []


# ================================================================ X1k-2（X1 §11 V11 (9)、(10)）


def test_v11_9_an_engine_alive_again_at_step_6_takes_the_command_and_no_channel_is_started(h):
    """第 2 步判成死了（进程不在、心跳 120 秒前）；操作员想了一会儿才输入 y，这时引擎已经回来：第 6 步重判，交给引擎。"""
    def ask(question: str) -> str:
        h.asked.append(question)
        h.world.alive.add(ENGINE_PID)                             # 确认期间引擎被拉了起来
        h.kit.heartbeat(h.now_ms())
        return "y"

    settings = dataclasses.replace(load_settings(h.env(), webui_root=WEBUI_ROOT), engine_rescue_unit=UNIT)
    out, err = StringIO(), StringIO()
    code = engine_flow.run(settings, yes=False, out=out, err=err, deps=h.deps(ask=ask))
    result = Result(code, out.getvalue(), err.getvalue())

    assert result.code == 4, result.text
    assert f"引擎进程（pid {ENGINE_PID}）不在了：按引擎没在运行处理（不看心跳）。" in lines(result.err)   # 第 2 步
    assert "引擎已恢复，指令交给引擎" in lines(result.out)
    assert h.launches == [] and h.engine.executed == [OP_ID]
    assert not any("启动应急平仓通道" in line for line in lines(result.out))
    assert "本次由应急平仓通道执行；它空闲约 3 分钟后自动退出" not in lines(result.out)


def test_v11_9_an_engine_still_dead_at_step_6_goes_on_to_the_channel(h):
    def ask(question: str) -> str:
        h.asked.append(question)
        return "y"

    settings = dataclasses.replace(load_settings(h.env(), webui_root=WEBUI_ROOT), engine_rescue_unit=UNIT)
    out, err = StringIO(), StringIO()
    code = engine_flow.run(settings, yes=False, out=out, err=err, deps=h.deps(ask=ask))

    assert code == 4
    assert len(h.launches) == 1 and h.engine.executed == [OP_ID]
    assert "引擎已恢复，指令交给引擎" not in lines(out.getvalue())


def test_v11_10_main_with_an_explicit_env_never_allows_the_real_start_command(h, monkeypatch):
    """``main()`` 给了 ``env``（不是真的进程环境）又有单元名：``allow_real_commands`` 仍是假 → 「没有可用的启动命令」。"""
    from dmr_kernel.cli import main as main_mod

    real_load = main_mod.load_settings
    monkeypatch.setattr(main_mod, "load_settings",
                        lambda environ, *, webui_root: dataclasses.replace(real_load(environ, webui_root=webui_root),
                                                                           engine_rescue_unit=UNIT))
    seen: list[bool] = []
    real_run = main_mod.run_emergency_close

    def spy(settings, *, yes, out, err, deps):
        seen.append(deps.allow_real_commands)
        return real_run(settings, yes=yes, out=out, err=err, deps=deps)

    monkeypatch.setattr(main_mod, "run_emergency_close", spy)
    monkeypatch.setattr(rescue.subprocess, "run", lambda *a, **k: pytest.fail("subprocess.run 被调到了"))
    out, err = StringIO(), StringIO()

    code = main_mod.main(["emergency", "close", "--yes"], env=h.env(), stdout=out, stderr=err,
                         emergency_deps=h.deps(run_command=None))

    assert seen == [False]
    assert code == 3
    assert (f"引擎没在运行，应急平仓通道启动失败（没有可用的启动命令），指令没有发出。请联系项目总开发师；{TAIL}"
            in lines(err.getvalue()))
    assert h.commands() == [] and h.archived() == []


# ================================================================ 修补轮 FR-K（X1 §11 V12 (4)、V13 (1)–(3)）


def run_confirmed(h: RescueHarness, ask) -> Result:
    """单元名档、不带 --yes（第 5 步要问）：``ask`` 在操作员回答的那一刻改世界。"""
    settings = dataclasses.replace(load_settings(h.env(), webui_root=WEBUI_ROOT), engine_rescue_unit=UNIT)
    out, err = StringIO(), StringIO()
    code = engine_flow.run(settings, yes=False, out=out, err=err, deps=h.deps(ask=ask))
    return Result(code, out.getvalue(), err.getvalue())


def test_frk_v13_1_a_channel_that_exits_with_the_command_unacked_is_not_relaunched(h):
    """TS1：走通道、等回执时通道退出，退出前把这条指令列进了 unacked_ops（指令还没过期）：不再启动，打印那一句，退出码 3。"""
    h.channel_up()
    h.plan = None                                                  # 通道不回执

    def vanish() -> None:
        if h.world.now >= 2 and RESCUE_PID in h.world.alive:
            h.world.alive.discard(RESCUE_PID)
            h.status(state="exited", reason="bridge_unwritable", exit_code=1, unacked_ops=[OP_ID])
    h.ticks.insert(0, vanish)
    result = h.run_unit(wait_s=60.0)

    assert result.code == 3
    assert "应急平仓通道已经执行了这条指令，但回执没能写出来" in lines(result.err)
    assert h.launches == []                                        # 没有再启动
    assert h.world.now < 30                                        # 看到就结束，不等满 60 秒


def test_frk_v13_2_an_engine_alive_at_step_2_that_dies_during_the_confirmation_goes_to_the_channel(h):
    """TS2 / TI2：第 2 步引擎活着；操作员确认期间引擎死了 → 第 6 步重判，走通道（不把指令写给死掉的引擎）。"""
    h.world.alive.add(ENGINE_PID)
    h.world.cmdlines[ENGINE_PID] = "/data/venv/bin/python -B bit/bit_multi_main.py --mode dry"

    def ask(question: str) -> str:
        h.asked.append(question)
        h.world.alive.discard(ENGINE_PID)                          # 确认期间引擎死了（心跳 120 秒前，不是刚死）
        return "y"
    result = run_confirmed(h, ask)

    assert result.code == 4, result.text
    assert f"引擎进程（pid {ENGINE_PID}）在运行。" in lines(result.out)            # 第 2 步判成活着
    assert f"引擎没在运行：由应急平仓通道执行（演练，进程 {RESCUE_PID}）" in lines(result.out)
    assert len(h.launches) == 1 and h.engine.executed == [OP_ID]
    assert "引擎已恢复，指令交给引擎" not in lines(result.out)
    assert_rescue_reminders(result)


def test_frk_v13_2_an_engine_alive_at_step_2_and_still_alive_at_step_6_adds_nothing(h):
    h.world.alive.add(ENGINE_PID)
    h.world.cmdlines[ENGINE_PID] = "/data/venv/bin/python -B bit/bit_multi_main.py --mode dry"
    h.kit.heartbeat(h.now_ms())

    def ask(question: str) -> str:
        h.asked.append(question)
        return "y"
    result = run_confirmed(h, ask)

    assert result.code == 4, result.text
    assert h.launches == [] and h.engine.executed == [OP_ID]
    assert not any("应急平仓通道" in line or "引擎已恢复" in line for line in lines(result.out) + lines(result.err))


def test_frk_v13_3_manual_and_a_channel_seen_starting_while_waiting_for_the_engine_is_waited_for(make):
    """TI3：手动档、引擎刚死：等引擎的第 5 秒看到通道 starting，第 50 秒才就绪（等引擎只到第 43 秒）→ 不报 R3，交给通道。"""
    h = make(heartbeat_age_s=2.0)

    def script() -> None:
        if h.world.now >= 5:
            h.world.alive.add(RESCUE_PID)
            h.world.cmdlines[RESCUE_PID] = RESCUE_CMD
            if h.world.now >= 50:
                h.status()
            else:
                h.status(state="starting", step="lock")
    h.ticks.append(script)
    result = h.run_unit("manual")

    assert result.code == 4, result.text
    assert "引擎刚停止：先等它最多 45 秒" in lines(result.out)
    assert f"引擎没在运行：由应急平仓通道执行（演练，进程 {RESCUE_PID}）" in lines(result.out)
    assert h.launches == [] and h.engine.executed == [OP_ID]
    assert not any("本机设为手动启动" in line for line in lines(result.err))


def test_frk_v12_4_the_progress_line_names_the_channel_when_it_runs_the_command(h):
    """X1d 关切 (3)：走通道时第 9 步的进度句用通道的说法。"""
    h.channel_up()
    h.plan = None
    result = h.run_unit(wait_s=30.0)

    assert result.code == 3
    out = lines(result.out)
    assert "还在等应急平仓通道的回执……（已等 10 秒，最多等 30 秒）" in out
    assert "还在等应急平仓通道的回执……（已等 20 秒，最多等 30 秒）" in out
    assert not any(line.startswith("还在等引擎的回执") for line in out)


# ================================================================ 修补轮二 FR2-K（X1 §11 V14 (5)）
#
# 全部是追加的用例，上面的用例一个字没动。

# §11 V15 (2)（FR2-K-S2）在 V14 (5) 那句后面加了半句
TS1_LAST = "应急平仓通道已经执行了这条指令，但回执没有写出来：请到持仓页核对，不要马上重跑（内核停着时请项目总开发师看 Binance 页面）"


def test_fr2_5_a_channel_that_exits_with_the_command_unacked_ends_with_the_channel_sentence(h):
    """FR-K-S5 / R5：TS1（通道已经执行、回执没写出来就退出了）最后一句用通道专用的话，不再说「引擎恢复仍会执行它」。"""
    h.channel_up()
    h.plan = None

    def vanish() -> None:
        if h.world.now >= 2 and RESCUE_PID in h.world.alive:
            h.world.alive.discard(RESCUE_PID)
            h.status(state="exited", reason="bridge_unwritable", exit_code=1, unacked_ops=[OP_ID])
    h.ticks.insert(0, vanish)
    result = h.run_unit(wait_s=60.0)

    assert result.code == 3, result.text
    err = lines(result.err)
    assert err[-1] == TS1_LAST
    assert "应急平仓通道已经执行了这条指令，但回执没能写出来" in err
    assert not any("恢复仍会执行它" in line or line.startswith("没有等到引擎的回执") for line in err)
    assert h.launches == []


def test_fr2_5_a_timeout_with_the_command_unacked_ends_with_the_channel_sentence(h):
    """等满时限时通道（还在）把这条列进了 unacked_ops：同样以通道专用的话结束。"""
    h.channel_up(unacked_ops=[OP_ID])
    h.plan = None
    result = h.run_unit(wait_s=6.0)

    assert result.code == 3, result.text
    err = lines(result.err)
    assert err[-1] == TS1_LAST
    assert not any("恢复仍会执行它" in line for line in err)


def test_fr2_5_a_plain_timeout_through_the_channel_keeps_the_old_last_line(h):
    h.channel_up()
    h.plan = None
    result = h.run_unit(wait_s=6.0)

    assert result.code == 3, result.text
    err = lines(result.err)
    assert err[-1].startswith("没有等到引擎的回执，结果未知：请到 Binance 页面核对；")
    assert TS1_LAST not in err


# ================================================================ 修补轮三 FR3-K（X1 §11 V15 (2)(3)）
#
# 追加的用例；上面只改了 TS1_LAST 一行（V15 (2) 给那句加了半句）。


def test_fr3_2_the_ts1_last_line_is_the_v14_sentence_plus_the_binance_half_sentence():
    assert engine_flow.RESCUE_UNWRITTEN_LAST == ("应急平仓通道已经执行了这条指令，但回执没有写出来：请到持仓页核对，不要马上重跑"
                                               "（内核停着时请项目总开发师看 Binance 页面）")


def test_fr3_3_ack_unwritten_is_false_from_the_start_and_step_9_reads_it_directly(h):
    """FR2-K-R1：``ack_unwritten`` 在构造时置假；第 9 步直接读属性，不再用 ``getattr`` 兜底。"""
    import inspect

    settings = dataclasses.replace(load_settings(h.env(), webui_root=WEBUI_ROOT), engine_rescue_unit=UNIT)
    flow = engine_flow._Flow(settings, h.deps(), StringIO(), StringIO(), True)
    assert flow.ack_unwritten is False
    source = inspect.getsource(engine_flow._Flow)
    assert 'getattr(self, "ack_unwritten"' not in source
    assert "if ack is None and self.ack_unwritten:" in source
