"""``emergency close`` 在引擎模式下（P4 §5、§13 M2、M4）：让引擎去平，命令行自己不下单、不碰替身交易所。

P3 的两条「引擎模式下拒绝」用例按 P4 §5.4 改写成下面「认模式」「内核在运行」里的对应用例；两条缺省模式用例原样保留
（文件末尾）。

全部状态在 ``tmp_path``：桥接目录、引擎账本（``bridge_kit`` 的假账本）、运行目录。进程表、信号、时钟、提问用
``emergency_kit`` 的替身；内核接口用 ``cli_kit`` 的假传输（预设用完再来请求就报错，所以绝不会连到真的端口）；
「引擎」由注入的 ``sleep`` 充当：每次等待时用 ``bridge_kit.FakeEngine`` 看一次 ``control/commands/``，按脚本写回执
（它对指令的校验照引擎的写法：操作号规则、``expires_ms``、指令类型）。不开套接字、不起子进程、不发真信号。
探测部署标记时一律给 ``DMR_BRIDGE_DIR`` 指到 ``tmp_path``，绝不读真实的桥接目录。
"""
from __future__ import annotations

import asyncio
import re
import shutil
import signal
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path

import pytest

from cli_kit import UNREACHABLE, Result, Rig, error_response, json_response, transport
from dmr_kernel.bridge import acquire_writer_lock, bridge_layout
from dmr_kernel.bridge.writer import CommandChannel
from dmr_kernel.cli import deployment
from dmr_kernel.cli.client import API_PREFIX
from dmr_kernel.cli.emergency import EmergencyDeps
from dmr_kernel.cli.emergency import engine as engine_flow
from dmr_kernel.cli.main import WEBUI_ROOT, main
from dmr_kernel.core.lifecycle import acquire_kernel_lock
from emergency_kit import KERNEL_PID, Emergency, FakeExchange, World, pos
from tests.unit.bridge.bridge_kit import T0, FakeEngine, make_engine, read_json, write_json

NOW = T0 + 600_000                  # 引擎时钟的「现在」（测试开始时）
ENGINE_PID = 5151
ENGINE_CMDLINE = "/data/venv/bin/python -B bit/bit_multi_main.py --mode live"
KERNEL_CMDLINE = "/venv/bin/python -m dmr_kernel"
PORT = "18299"                      # 不是现行服务的端口；内核接口一律是假传输，这里只是多一道保险
COMMAND_KEYS = ["op_id", "kind", "symbol", "side", "fraction", "model", "operator", "created_ms", "expires_ms"]
SETTINGS_KEYS = ["written_ms", "settings_version", "gate", "model", "trade_notional_usdt", "capital_usdt",
                 "timeframe_short", "timeframe_long", "max_symbols", "leverage_cap", "live_confirm", "long_program",
                 "kernel_boot_id"]
OP_ID = "emg-20261202203000-0a1b2c3d"
REMINDER_GATE = "提醒：开仓闸现在是已停止，恢复交易要项目总开发师在网页上按「启动」。"
REMINDER_AUDIT = "提醒：这次操作不在内核的操作日志里，记录在应急日志和引擎账本的指令记录里。"
SUCCESS = "结果：真实账户上引擎管的仓已经全部平掉，没有需要再核对的地方。"


class Procs(World):
    """``emergency_kit.World`` 加上「每个进程号各有自己的命令行」：内核和引擎是两个进程。"""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.cmdlines: dict[int, str | None] = {KERNEL_PID: KERNEL_CMDLINE}

    def cmdline_of(self, pid: int) -> str | None:
        return self.cmdlines.get(pid) if pid in self.alive else None


def closed(symbol: str, side: str = "long", remaining=0.0, result: str = "closed", reason=None) -> dict:
    return {"symbol": symbol, "side": side, "result": result, "order_id": "9001", "reason": reason,
            "remaining_amount": remaining}


class Harness:
    """一套引擎模式的部署：运行目录、桥接目录、引擎账本、设置文件、假进程表、假引擎。"""

    def __init__(self, tmp_path: Path, *, mode: str = "live", heartbeat_age_s: float = 5.0,
                 positions=(("EULUSDT", "long", 10.0), ("ADAUSDT", "short", 200.0))) -> None:
        self.tmp_path = tmp_path
        self.rig = Rig(tmp_path)
        self.var = self.rig.var
        self.bridge = tmp_path / "bridge"
        self.layout = bridge_layout(self.bridge)
        self.mode = mode
        self.world = Procs(kernel_alive=False)
        self.world.alive.add(ENGINE_PID)
        self.world.cmdlines[ENGINE_PID] = ENGINE_CMDLINE
        self.world.on_signal = self._on_signal
        self.kit = make_engine(self.bridge, mode=mode, pid=ENGINE_PID, started_ms=NOW - 3_600_000,
                               heartbeat_ms=NOW - int(heartbeat_age_s * 1000))
        for symbol, side, amount in positions:
            self.kit.add_position(symbol, side, amount=amount)
        self.write_settings(gate="running", age_s=2.0)
        self.plan: dict | None = {"status": "ok", "per_position": [closed(s, d) for s, d, _ in positions]}
        self.flatten = True                 # 引擎执行时把账本里的持仓删掉
        self.engine = FakeEngine(self.bridge, now_ms=self.now_ms, script={"close_all": self._execute}, mode=mode)
        self.exchange = FakeExchange([pos("BTCUSDT", "LONG", "1.5")])
        self.em = Emergency(self.rig, self.exchange, self.world)     # 用它的适配层工厂计数：引擎模式一次都不许调
        self.answers: list[str] = []
        self.asked: list[str] = []
        self.kernel = transport()           # 没有预设答复：只要问了内核就报错
        self.kernel_lock = None             # 测试替「内核」拿着的内核锁
        self.events: list[str] = []
        self.signal_seen: list[dict] = []
        self.op_id: str | None = OP_ID
        self.interrupt_on_sleep = False
        self.poll_when_silent = False

    # ---- 时钟和「引擎」

    def now_ms(self) -> int:
        return NOW + int(round(self.world.now * 1000))

    def sleep(self, seconds: float) -> None:
        self.world.sleep(seconds)
        if self.interrupt_on_sleep and self.commands():
            raise KeyboardInterrupt
        if self.plan is not None or self.poll_when_silent:     # plan 是 None = 引擎不在：没人看指令目录
            self.engine.poll_once()

    def _execute(self, command: dict) -> dict:
        self.events.append("engine:close_all")
        if self.plan is None:
            return {"silent": True}
        if self.flatten:
            for row in list(self.kit.conn.execute("SELECT symbol, side, program FROM position")):
                self.kit.remove_position(*row)
        return self.plan

    # ---- 文件

    def write_settings(self, *, gate: str, age_s: float, version: int = 7) -> dict:
        doc = {"written_ms": NOW - int(age_s * 1000), "settings_version": version, "gate": gate, "model": "m1",
               "trade_notional_usdt": 10.0, "capital_usdt": 1000.0, "timeframe_short": "30m",
               "timeframe_long": "2h", "max_symbols": 10, "leverage_cap": 3.0, "live_confirm": True,
               "long_program": False, "kernel_boot_id": "k-boot-1"}
        write_json(self.layout.settings, doc)
        return doc

    def settings(self) -> dict:
        return read_json(self.layout.settings)

    def commands(self) -> list[Path]:
        try:
            return sorted(p for p in self.layout.commands.iterdir() if p.suffix == ".json")
        except (FileNotFoundError, NotADirectoryError):
            return []

    def archived(self) -> list[Path]:
        try:
            return sorted(self.layout.commands_done.iterdir())
        except (FileNotFoundError, NotADirectoryError):
            return []

    @property
    def log_file(self) -> Path:
        return self.var / "log" / "emergency.log"

    # ---- 内核

    def kernel_running(self) -> None:
        """内核在运行：测试替它拿着内核锁；进程表里有它（SIGTERM 能让它退出，退出时放锁）。"""
        self.kernel_lock = acquire_kernel_lock(self.var / "kernel.lock")
        self.world.alive.add(KERNEL_PID)
        self.rig.write_token()
        self.em.write_pid()

    def _on_signal(self, pid: int, sig: int) -> None:
        self.events.append(f"signal:{pid}:{sig}")
        self.signal_seen.append({"commands": [p.name for p in self.commands()], "settings": self.settings(),
                                 "now_ms": self.now_ms()})
        self.world.now += 1.0                                  # 内核退出要一点时间
        if pid == KERNEL_PID and sig == signal.SIGTERM and self.kernel_lock is not None:
            self.kernel_lock.release()
            self.kernel_lock = None

    # ---- 运行

    def env(self, **extra: str) -> dict[str, str]:
        return {"DMR_ENV": "engine", "DMR_VAR_DIR": str(self.var), "DMR_BRIDGE_DIR": str(self.bridge),
                "DMR_KERNEL_PORT": PORT, **extra}

    def ask(self, question: str) -> str:
        self.asked.append(question)
        if not self.answers:
            raise EOFError
        return self.answers.pop(0)

    def run(self, argv: list[str] | None = None, *, env: dict[str, str] | None = None, probe=None) -> Result:
        deps = EmergencyDeps(adapter_factory=self.em.factory, send_signal=self.world.send_signal,
                             pid_alive=self.world.pid_alive, cmdline_of=self.world.cmdline_of, sleep=self.sleep,
                             monotonic=self.world.monotonic, now_ms=self.now_ms, ask=self.ask,
                             kernel_transport=lambda settings: self.kernel,
                             op_id_factory=(lambda: self.op_id) if self.op_id is not None else None,
                             engine_now_ms=self.now_ms)
        out, err = StringIO(), StringIO()
        code = main(["emergency", "close", *(["--yes"] if argv is None else argv)],
                    env=self.env() if env is None else env, stdout=out, stderr=err, emergency_deps=deps,
                    deployment_probe=probe)
        return Result(code, out.getvalue(), err.getvalue())

    def close(self) -> None:
        if self.kernel_lock is not None:
            self.kernel_lock.release()
        self.kit.close()

    def assert_no_trading(self) -> None:
        """不下单：没建适配层、没造写权限令牌、替身交易所一次都没被读写。"""
        assert self.em.factory_calls == 0 and self.em.capabilities == []
        assert self.exchange.writes == [] and self.exchange.read_calls == []


@pytest.fixture
def h(tmp_path):
    harness = Harness(tmp_path)
    yield harness
    harness.close()


@pytest.fixture
def make(tmp_path):
    made: list[Harness] = []

    def factory(**kwargs) -> Harness:
        harness = Harness(tmp_path, **kwargs)
        made.append(harness)
        return harness

    yield factory
    for harness in made:
        harness.close()


def lines(text: str) -> list[str]:
    return text.splitlines()


# ================================================================ 认模式


def write_deployment_marker(h: Harness, **overrides) -> Path:
    doc = {"schema": 1, "env": "engine", "pid": 777, "started_ms": NOW - 60_000, "webui_root": str(WEBUI_ROOT),
           "var_dir": str(h.var), "kernel_host": "127.0.0.1", "kernel_port": int(PORT), "bridge_dir": str(h.bridge)}
    doc.update(overrides)
    path = h.layout.control / "kernel_current.json"
    write_json(path, doc)
    return path


def test_no_dmr_env_and_a_good_marker_runs_the_engine_flow_and_nothing_of_the_standin_one(h):
    write_deployment_marker(h)
    result = h.run(env={"DMR_BRIDGE_DIR": str(h.bridge)}, probe=deployment.probe)      # 终端里没有 DMR_ENV

    assert result.code == 0, result.text
    assert f"按引擎模式的部署标记运行：运行目录 {h.var}，内核 127.0.0.1:{PORT}" in lines(result.err)
    assert "应急平仓（引擎模式）开始（--yes：不再确认）。" in lines(result.out)
    assert h.engine.executed == [OP_ID]
    h.assert_no_trading()                                      # 替身那一套一步都没走（没建适配层）
    assert not (h.var / "standin").exists()                    # 没去找替身的令牌
    assert h.world.signals == [] and not (h.var / "run" / "kernel.nosupervise").exists()
    assert h.log_file.exists()                                 # 写的是标记里那个运行目录下的应急日志


def test_with_the_probe_but_no_marker_the_default_flow_runs_unchanged(h):
    result = h.run(env={"DMR_VAR_DIR": str(h.var), "DMR_BRIDGE_DIR": str(h.bridge)}, probe=deployment.probe)

    assert result.code == 0, result.text
    assert h.em.factory_calls == 1                             # 缺省流程：建了适配层、平了替身交易所上的仓
    assert len(h.exchange.write_calls("create_market_order")) == 1 and h.exchange.positions == []
    assert h.commands() == [] and h.engine.seen == []
    assert "引擎模式" not in result.text


def test_a_broken_marker_refuses_with_1_and_does_nothing(h):
    path = write_deployment_marker(h, kernel_host="10.0.0.5")
    h.kernel_running()
    result = h.run(env={"DMR_BRIDGE_DIR": str(h.bridge)}, probe=deployment.probe)

    assert result.code == 1
    assert result.out == ""
    assert lines(result.err) == [f"部署标记 {path} 不合格：kernel_host 不是回环地址（'10.0.0.5'）",
                                 "判断不了部署模式，本命令什么都没有做；需要马上平仓请到 Binance 页面"]
    assert h.commands() == [] and not h.log_file.exists() and h.world.signals == []
    assert h.settings()["gate"] == "running"
    h.assert_no_trading()


def test_a_good_marker_with_dmr_env_standin_refuses_with_1_and_does_nothing(h):
    path = write_deployment_marker(h)
    result = h.run(env={"DMR_ENV": "standin", "DMR_VAR_DIR": str(h.var), "DMR_BRIDGE_DIR": str(h.bridge)},
                   probe=deployment.probe)

    assert result.code == 1
    assert result.out == ""
    assert lines(result.err) == [f"部署标记说这里是引擎模式（标记文件 {path}），而环境变量 DMR_ENV=standin。"
                                 "本命令什么都没有做。确实已经退回替身环境的话，先删掉这个标记文件"]
    assert h.commands() == [] and not h.log_file.exists() and not (h.var / "kernel.lock").exists()
    h.assert_no_trading()


def test_a_good_marker_wins_over_a_stale_var_dir_and_takes_the_kernel_lock_there(h, tmp_path):
    write_deployment_marker(h)
    stale = tmp_path / "old-var"
    result = h.run(env={"DMR_ENV": "engine", "DMR_VAR_DIR": str(stale), "DMR_BRIDGE_DIR": str(h.bridge)},
                   probe=deployment.probe)

    assert result.code == 0, result.text
    assert f"警告：环境变量 DMR_VAR_DIR={stale} 和部署标记不一致，按标记的 {h.var} 运行。" in lines(result.err)
    assert (h.var / "kernel.lock").exists() and not stale.exists()     # 内核锁、应急日志都在标记的运行目录里
    assert h.log_file.exists()
    assert f"运行目录：{h.var}" in lines(result.out)


def test_a_good_marker_with_a_stale_var_dir_finds_the_kernel_running_in_the_marked_one(h, tmp_path):
    """终端里残留的旧 ``DMR_VAR_DIR`` 不会让命令误判「内核没在运行」：内核锁按标记的运行目录取。"""
    write_deployment_marker(h)
    h.kernel_running()
    h.write_settings(gate="stopped", age_s=1.0)
    h.kernel = transport(json_response(200, {"model": {"gate": "stopped", "version": 3}}))
    result = h.run(env={"DMR_ENV": "engine", "DMR_VAR_DIR": str(tmp_path / "old-var"),
                        "DMR_BRIDGE_DIR": str(h.bridge)}, probe=deployment.probe)

    assert result.code == 0, result.text
    assert "内核在运行（内核锁被占着）。" in lines(result.out)
    assert "内核说开仓闸是 stopped。" in lines(result.out)
    assert [s.path for s in h.kernel.sent] == [f"{API_PREFIX}/state"]
    assert h.world.signals == []


def test_main_with_an_explicit_env_and_no_probe_reads_no_marker(h, monkeypatch):
    write_deployment_marker(h)
    calls: list = []
    monkeypatch.setattr(deployment, "probe", lambda *a: calls.append(a))
    result = h.run(env={"DMR_VAR_DIR": str(h.var), "DMR_BRIDGE_DIR": str(h.bridge)})     # 不传探测函数

    assert calls == []
    assert result.code == 0, result.text
    assert h.em.factory_calls == 1 and h.commands() == []      # 缺省流程：标记没有被读
    assert "按引擎模式的部署标记运行" not in result.text


# ================================================================ 引擎死活（以进程为准）


def test_engine_process_alive_with_the_right_command_line_is_alive(h):
    result = h.run()

    assert result.code == 0, result.text
    out = lines(result.out)
    assert f"引擎：模式 live，进程号 {ENGINE_PID}，心跳 5 秒前。" in out
    assert f"引擎进程（pid {ENGINE_PID}）在运行。" in out
    assert "引擎记录的持仓：2 笔" in out
    assert "  ADAUSDT 空 数量 200.0（short）" in out and "  EULUSDT 多 数量 10.0（short）" in out
    assert len(h.engine.seen) == 1


def test_engine_process_gone_with_a_heartbeat_5_s_old_is_dead_and_nothing_is_written(h):
    h.world.alive.discard(ENGINE_PID)
    result = h.run()

    assert result.code == 3
    assert h.commands() == [] and h.archived() == []           # 指令目录是空的
    err = lines(result.err)
    assert f"引擎进程（pid {ENGINE_PID}）不在了：按引擎没在运行处理（不看心跳）。" in err
    start = err.index(engine_flow.ENGINE_DEAD_HELP[0])
    assert err[start:start + len(engine_flow.ENGINE_DEAD_HELP)] == list(engine_flow.ENGINE_DEAD_HELP)
    assert err[-1] == "引擎可能正在被服务管理器拉起：10 到 20 秒后重跑本命令"
    h.assert_no_trading()


def test_a_reused_pid_whose_command_line_is_not_the_engine_is_dead(h):
    h.world.cmdlines[ENGINE_PID] = "/usr/bin/vim notes.txt"
    result = h.run()

    assert result.code == 3
    assert f"进程号 {ENGINE_PID} 现在是别的程序（/usr/bin/vim notes.txt）：按引擎没在运行处理。" in lines(result.err)
    assert h.commands() == []


def test_alive_process_with_an_unreadable_command_line_and_a_fresh_heartbeat_is_alive(h):
    h.world.cmdlines[ENGINE_PID] = None
    result = h.run()

    assert result.code == 0, result.text
    assert f"读不到进程 {ENGINE_PID} 的命令行；引擎心跳 5 秒前，按引擎在运行处理。" in lines(result.out)
    assert h.engine.executed == [OP_ID]


def test_alive_process_with_an_unreadable_command_line_and_a_stale_heartbeat_is_dead(make):
    h = make(heartbeat_age_s=61)
    h.world.cmdlines[ENGINE_PID] = None
    result = h.run()

    assert result.code == 3
    assert f"读不到进程 {ENGINE_PID} 的命令行，引擎心跳也不新：按引擎没在运行处理。" in lines(result.err)
    assert h.commands() == []


def test_alive_engine_with_a_heartbeat_90_s_old_is_alive_but_maybe_stuck(make):
    h = make(heartbeat_age_s=90)
    result = h.run()

    assert result.code == 0, result.text
    assert "引擎进程在，但心跳已 90 秒没有更新，可能卡住；指令照发。" in lines(result.err)
    assert h.engine.executed == [OP_ID]


def test_no_engine_pointer_means_dead(h):
    (h.bridge / "engine_current.json").unlink()
    result = h.run()

    assert result.code == 3
    assert "读不到引擎的指向文件（pointer_missing）。" in lines(result.out)
    assert "引擎记录的持仓：读不到（pointer_missing）。" in lines(result.out)
    assert "读不到引擎的指向文件：按引擎没在运行处理。" in lines(result.err)
    assert h.commands() == []


def test_send_anyway_writes_the_command_for_a_dead_engine(h):
    h.world.alive.discard(ENGINE_PID)
    h.plan = None                                              # 引擎没起来：没有回执
    result = h.run(["--yes", "--send-anyway", "--wait", "30"])

    assert result.code == 3
    assert ("引擎没在运行，按 --send-anyway 照写指令：引擎在过期时间之前起来就会执行，过期之后只回 expired、不执行。"
            in lines(result.err))
    [command] = h.commands()
    assert read_json(command)["kind"] == "close_all"


# ================================================================ 内核在运行


def test_kernel_answers_and_its_gate_is_running_so_the_cli_asks_it_to_stop(h):
    h.kernel_running()

    def stop(sent):
        h.events.append("kernel:stop")
        h.write_settings(gate="stopped", age_s=0.0, version=8)        # 内核关闸时把设置文件写成已停止
        return json_response(200, {"op_id": f"{OP_ID}-stop", "status": "succeeded"})

    h.kernel = transport(json_response(200, {"model": {"gate": "running", "version": 12}}), stop)
    result = h.run()

    assert result.code == 0, result.text
    assert [(s.method, s.path) for s in h.kernel.sent] == [("GET", f"{API_PREFIX}/state"),
                                                           ("POST", f"{API_PREFIX}/ops/stop")]
    assert h.kernel.sent[1].json() == {"op_id": f"{OP_ID}-stop", "model_version": 12}
    assert h.kernel.sent[0].headers["Authorization"] == f"Bearer {h.rig.token}"
    assert h.world.signals == []                               # 没给内核发信号
    assert not (h.var / "run" / "kernel.nosupervise").exists()
    assert h.events == ["kernel:stop", "engine:close_all"]     # 先关闸，再平仓
    assert h.engine.executed == [OP_ID]
    assert f"已请内核停止开仓（操作号 {OP_ID}-stop）。" in lines(result.out)


def test_kernel_does_not_answer_so_the_command_goes_out_first_and_then_the_kernel_is_stopped(h):
    h.kernel_running()
    h.kernel = transport(UNREACHABLE("connect"))
    result = h.run()

    assert h.world.signals == [(KERNEL_PID, signal.SIGTERM)]
    [seen] = h.signal_seen
    assert len(seen["commands"]) == 1                          # 发 SIGTERM 的时候指令已经写出了
    assert seen["settings"]["gate"] == "running"               # 设置文件还没改
    assert (h.var / "run" / "kernel.nosupervise").exists()     # 停用标记
    after = h.settings()
    assert after["gate"] == "stopped" and after["settings_version"] == 8
    written = read_json((h.commands() or h.archived())[0])
    assert written["created_ms"] <= seen["now_ms"] < after["written_ms"]     # 假时钟：先写指令、再发信号、再改设置
    assert result.code == 0, result.text                      # 闸最后确认关上了，回执也全对
    assert "开仓闸还没确认关上：先发平仓指令，之后再处理闸和内核。" in lines(result.err)
    assert f"提醒：停用标记仍在，确认后删除 {h.var / 'run' / 'kernel.nosupervise'} 再启动内核。" in lines(result.out)


def test_kernel_refuses_to_stop_but_the_file_is_already_stopped_so_it_is_left_running(h):
    h.kernel_running()
    h.write_settings(gate="stopped", age_s=1.0)                # 切换中：内核已经把闸落盘成已停止
    h.kernel = transport(json_response(200, {"model": {"gate": "running", "version": 12}}),
                         error_response(409, "switching", "模型切换中，稍后再试"))
    result = h.run()

    assert result.code == 0, result.text
    assert "内核拒绝了停止开仓：模型切换中，稍后再试（switching）。" in lines(result.err)
    assert "设置文件里的开仓闸是已停止。" in lines(result.out)
    assert h.world.signals == [] and not (h.var / "run" / "kernel.nosupervise").exists()
    assert h.engine.executed == [OP_ID]


def test_kernel_stop_that_never_reaches_the_file_is_followed_by_stopping_the_kernel(h):
    h.kernel_running()
    h.kernel = transport(json_response(200, {"model": {"gate": "running", "version": 12}}),
                         json_response(200, {"status": "succeeded"}))       # 答应了，但文件一直是运行中
    result = h.run()

    assert f"等了 {engine_flow.GATE_POLL_TIMES} 秒，设置文件里的开仓闸仍是运行中。" in lines(result.err)
    assert h.world.signals == [(KERNEL_PID, signal.SIGTERM)]
    assert len(h.signal_seen[0]["commands"]) == 1
    assert h.settings()["gate"] == "stopped"
    assert result.code == 0, result.text


# ================================================================ 内核没在运行


def test_kernel_down_and_a_fresh_running_settings_file_is_rewritten_to_stopped(h):
    before = h.settings()
    result = h.run()

    assert result.code == 0, result.text
    after = h.settings()
    assert list(after) == SETTINGS_KEYS
    assert after["gate"] == "stopped"
    assert after["settings_version"] == before["settings_version"] + 1
    assert after["written_ms"] == NOW                          # 是「现在」
    rest = [k for k in SETTINGS_KEYS if k not in ("gate", "written_ms", "settings_version")]
    assert len(rest) == 10 and {k: after[k] for k in rest} == {k: before[k] for k in rest}     # 另十个键原样
    assert "内核没在运行：已把设置文件的开仓闸改成已停止（设置版本 8）。" in lines(result.out)
    assert h.kernel.sent == []                                 # 内核没在运行：没去问它


def test_kernel_down_and_an_expired_settings_file_is_left_alone(h):
    h.write_settings(gate="running", age_s=66)
    before = h.layout.settings.read_bytes()
    result = h.run()

    assert result.code == 0, result.text
    assert h.layout.settings.read_bytes() == before            # 没改写
    assert "设置文件已 66 秒没有更新：引擎已经因为设置过期不开仓。" in lines(result.out)


def test_kernel_down_and_no_settings_file_counts_as_closed(h):
    h.layout.settings.unlink()
    result = h.run()

    assert result.code == 0, result.text
    assert not h.layout.settings.exists()
    assert "设置文件不存在：引擎不会开仓。" in lines(result.out)


def test_kernel_down_and_the_writer_lock_taken_still_sends_but_ends_non_zero(h):
    held = acquire_writer_lock(h.layout)
    try:
        result = h.run()
    finally:
        held.release()

    assert result.code == 1
    err = lines(result.err)
    assert any(line.startswith("拿不到桥接目录的写入锁（") for line in err)
    assert "没能确认开仓闸已关：刚平掉的币在最多 60 秒内有可能被重新开仓" in err
    assert h.engine.executed == [OP_ID]                        # 指令照发
    assert h.settings()["gate"] == "running"
    assert "  - 开仓闸没有确认关上" in err


# ================================================================ 退出码


def test_live_ok_without_warnings_all_zero_and_an_empty_recheck_exits_0(h):
    result = h.run()

    assert result.code == 0, result.text
    out = lines(result.out)
    assert "引擎的回执：状态 ok，模式 live。" in out
    assert "  EULUSDT 多：平掉（closed）。" in out and "  ADAUSDT 空：平掉（closed）。" in out
    assert "复核：引擎账本里现在还记着的持仓：没有。" in out
    assert out[-3:] == [REMINDER_GATE, REMINDER_AUDIT, SUCCESS]
    assert result.err == ""
    h.assert_no_trading()
    log = h.log_file.read_text(encoding="utf-8")
    assert SUCCESS in log and f"已写出平仓指令：操作号 {OP_ID}" in log


def test_the_same_ack_from_a_dry_engine_exits_4(make):
    h = make(mode="dry")
    result = h.run()

    assert result.code == 4
    assert "引擎是演练模式：下面平的是演练账簿，不是交易所上的真实持仓；本命令不会以 0 退出" in lines(result.err)
    assert lines(result.err)[-1] == "演练账簿平完了，真实账户没有检查"
    assert "引擎的回执：状态 ok，模式 dry。" in lines(result.out)


def test_ok_with_account_positions_unreadable_exits_1(h):
    h.plan["warnings"] = ["account_positions_unreadable"]
    result = h.run()

    assert result.code == 1
    err = lines(result.err)
    assert "  引擎的警告（原文）：account_positions_unreadable" in err
    assert "引擎平完之后没能读到账户持仓：账户里有没有引擎没记录的仓，不知道，请到 Binance 页面核对。" in err
    assert err[-1] == "请到 Binance 页面核对。"


def test_ok_with_a_closed_row_that_left_half_a_coin_exits_1_and_prints_the_remainder(h):
    h.plan["per_position"][0] = closed("EULUSDT", remaining=0.5)
    h.plan["warnings"] = ["EULUSDT long: exchange_remainder_untracked 0.5"]
    result = h.run()

    assert result.code == 1
    assert "  EULUSDT 多：下了平仓单，但交易所上还剩 0.5：请到 Binance 页面核对。" in lines(result.err)
    assert "  - EULUSDT 多 交易所上还剩 0.5" in lines(result.err)


def test_a_closed_row_without_a_remaining_amount_exits_1(h):
    h.plan["per_position"][1] = closed("ADAUSDT", "short", remaining=None)
    result = h.run()

    assert result.code == 1
    assert "  ADAUSDT 空：下了平仓单，但没读到剩余数量：请到 Binance 页面核对。" in lines(result.err)


def test_a_partial_ack_exits_1(h):
    h.plan = {"status": "partial", "reason": "some_positions_not_closed",
              "per_position": [closed("EULUSDT"), closed("ADAUSDT", "short", remaining=200.0, result="failed",
                                                          reason="order_rejected")]}
    result = h.run()

    assert result.code == 1
    assert "引擎的回执：状态 partial（some_positions_not_closed），模式 live。" in lines(result.out)
    assert "  ADAUSDT 空：没平掉（order_rejected）。" in lines(result.err)
    assert "  - 回执状态是 partial（some_positions_not_closed）" in lines(result.err)


def test_a_position_the_engine_has_no_record_of_exits_1_and_is_named(h):
    h.plan["per_position"].append({"symbol": "BTCUSDT", "side": "long", "result": "skipped", "order_id": None,
                                   "reason": "no_engine_record", "remaining_amount": 3.0})
    result = h.run()

    assert result.code == 1
    assert "  BTCUSDT 多：账户里有、引擎没有记录，数量 3.0：本命令没有动它，请到 Binance 页面处理。" in lines(result.err)


def test_a_position_already_gone_when_the_command_arrived_exits_1_with_the_m4_line(h):
    h.plan["per_position"][0] = {"symbol": "EULUSDT", "side": "long", "result": "skipped", "order_id": None,
                                 "reason": "no_engine_position", "remaining_amount": None}
    result = h.run()

    assert result.code == 1                                    # §13 M4
    assert ("  EULUSDT 多：发指令时引擎已经没有这笔仓（可能刚被引擎自己平掉），请到持仓页或交易所页面核对。"
            in lines(result.err))


def test_positions_still_in_the_ledger_at_the_recheck_exit_1(h):
    h.flatten = False                                          # 回执说全平了，账本里却还记着
    result = h.run()

    assert result.code == 1
    assert "复核：引擎账本里现在还记着的持仓：2 笔" in lines(result.out)
    assert "引擎账本里还有持仓：可能是没平掉，也可能是闸没关上时被重新开了仓。" in lines(result.err)
    assert "  - 复核时引擎账本里还有 2 笔持仓" in lines(result.err)


def test_no_ack_within_the_wait_exits_3_and_leaves_the_command_in_place(h):
    h.plan = None
    result = h.run(["--yes", "--wait", "30"])

    assert result.code == 3
    [command] = h.commands()                                   # 指令文件还在指令目录里，没有被删
    sent = read_json(command)
    expires = datetime.fromtimestamp(sent["expires_ms"] / 1000, tz=timezone.utc).astimezone().strftime(
        "%Y-%m-%d %H:%M:%S %z")
    assert lines(result.err)[-1] == (
        f"没有等到引擎的回执，结果未知：请到 Binance 页面核对；引擎日志在 journalctl --user -u dmr-engine；"
        f"这条指令（操作号 {OP_ID}）还在指令目录里，引擎在 {expires} 之前恢复仍会执行它，过期之后只回 expired")
    assert h.world.now == 30.0                                 # 从写出指令起等满 --wait
    assert "还在等引擎的回执……（已等 10 秒，最多等 30 秒）" in lines(result.out)
    assert "还在等引擎的回执……（已等 20 秒，最多等 30 秒）" in lines(result.out)


def test_an_expired_ack_exits_1(h):
    """引擎在过期之后才看到指令：只回 ``expired``、不执行。"""
    h.plan = None
    h.poll_when_silent = True
    result = h.run(["--yes", "--wait", "30"])

    assert result.code == 1
    assert "引擎的回执：状态 expired（expired），模式 live。" in lines(result.out)
    assert "  - 回执状态是 expired（expired）" in lines(result.err)
    assert h.engine.executed == []


def test_the_operator_answering_n_exits_1_and_writes_no_command(h):
    h.answers = ["n"]
    result = h.run([])

    assert result.code == 1
    assert h.asked == ["确认让引擎平掉它记录的全部 2 笔持仓？输入 y 继续："]
    assert h.commands() == [] and h.archived() == []
    assert "没有确认：什么指令都没写。" in lines(result.err)
    assert h.settings()["gate"] == "stopped"                   # 第 4 步已经关上的闸不恢复


def test_the_operator_answering_y_goes_on(h):
    h.answers = ["y"]
    result = h.run([])

    assert result.code == 0, result.text
    assert h.engine.executed == [OP_ID]


def test_ctrl_c_after_the_command_went_out_exits_130_and_prints_the_op_id(h):
    h.plan = None
    h.interrupt_on_sleep = True
    result = h.run()

    assert result.code == 130
    assert any(line.startswith(f"已中断：已经写出的平仓指令不会撤回（操作号 {OP_ID}），引擎在 ")
               for line in lines(result.err))
    assert len(h.commands()) == 1


def test_a_command_directory_that_cannot_be_written_exits_1(h):
    shutil.rmtree(h.layout.commands)
    h.layout.commands.write_text("not a directory", encoding="utf-8")
    result = h.run()

    assert result.code == 1
    assert any(line.startswith("指令目录写不进去（") and line.endswith("没有写出平仓指令。请到 Binance 页面核对。")
               for line in lines(result.err))


def test_wait_outside_30_to_600_is_a_usage_error(h):
    assert h.run(["--yes", "--wait", "29"]).code == 2
    assert h.run(["--yes", "--wait", "601"]).code == 2
    assert h.run(["--yes", "--wait", "abc"]).code == 2
    assert h.commands() == [] and not h.log_file.exists()


# ================================================================ 指令文件


def test_the_command_file_has_the_kernels_nine_keys_and_the_expiry_follows_wait(h):
    h.op_id = None                                             # 用真的操作号生成办法
    h.plan = None
    result = h.run(["--yes", "--wait", "45"])

    assert result.code == 3
    [path] = h.commands()
    command = read_json(path)
    assert list(command) == COMMAND_KEYS
    assert command["kind"] == "close_all" and command["operator"] == "emergency-cli"
    assert (command["symbol"], command["side"], command["fraction"], command["model"]) == (None, None, None, None)
    assert command["created_ms"] == NOW
    assert command["expires_ms"] - command["created_ms"] == (45 - 5) * 1000
    stamp = datetime.fromtimestamp(NOW / 1000, tz=timezone.utc).strftime("%Y%m%d%H%M%S")
    assert re.fullmatch(rf"emg-{stamp}-[0-9a-f]{{8}}", command["op_id"])
    assert re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}", command["op_id"])     # 引擎的操作号规则
    assert path.name == f"000001-{command['op_id']}.json"

    # 内核写同一种指令（同一段代码 CommandChannel.send）：键和顺序逐个相同
    other = bridge_layout(h.tmp_path / "other-bridge")
    other.control.mkdir(parents=True)

    class Clock:
        def now_ms(self) -> int:
            return NOW

    sent = asyncio.run(CommandChannel(layout=other, clock=Clock()).send(op_id="op-1", kind="close_all",
                                                                        operator="kernel", wait_s=45.0))
    assert list(read_json(sent.path)) == list(command)


def test_the_fake_engine_accepts_the_command_as_well_formed(h):
    h.op_id = None
    result = h.run(["--yes", "--wait", "120"])

    assert result.code == 0, result.text
    [ack] = h.engine.acks.values()
    assert ack["status"] == "ok" and ack["kind"] == "close_all" and ack["reason"] is None
    [done] = h.archived()
    assert read_json(done)["expires_ms"] - read_json(done)["created_ms"] == 115_000


# ================================================================ 不下单


def test_no_write_capability_is_ever_built_in_engine_mode(h):
    h.kernel_running()
    h.kernel = transport(UNREACHABLE("connect"))               # 连最「硬」的那条路也走一遍：停内核、改设置文件
    result = h.run()

    assert result.code == 0, result.text
    h.assert_no_trading()
    assert not (h.var / "standin").exists()


# ================================================================ 缺省模式（P3 的两条，原样保留）


@pytest.fixture
def em(tmp_path):
    rig = Rig(tmp_path)
    exchange = FakeExchange([pos("BTCUSDT", "LONG", "1.5"), pos("ETHUSDT", "SHORT", "20")])
    return Emergency(rig, exchange, World())


def test_default_mode_still_runs_the_emergency_close(em):
    """缺省模式（``DMR_ENV=standin``）不受影响：停内核、取锁、逐仓平掉。"""
    em.write_pid()
    result = em.run(["--yes"], env={"DMR_ENV": "standin"})

    assert result.code == 0, result.text
    assert em.nosupervise.exists() and em.log_file.exists()
    assert em.world.signals == [(KERNEL_PID, 15)]
    assert em.factory_calls == 1
    assert len(em.exchange.write_calls("create_market_order")) == 2
    assert em.exchange.positions == []


def test_default_mode_ignores_a_bridge_dir_left_in_the_environment(em, tmp_path):
    """没有 ``DMR_ENV`` 而只有 ``DMR_BRIDGE_DIR``：仍是缺省模式，照常执行（设置层只在引擎模式下读这个变量）。"""
    result = em.run(["--yes"], env={"DMR_BRIDGE_DIR": "relative/path"})

    assert result.code == 0, result.text
    assert em.factory_calls == 1 and em.exchange.positions == []


# ================================================================ K4-2（P4 约定 §13.0 N10 的补做）
#
# 下面全部是追加的用例，上面的用例一个字没动。写法同上：假进程表、假时钟、假传输、假引擎，不开套接字、不起进程。

GATE_BUDGET_TEXT_POLL = "关闸已用满 8 秒的时限，设置文件里的开仓闸仍是运行中。"
GATE_BUDGET_TEXT_ASK = "关闸已用满 8 秒的时限，不再问内核。"
UNKNOWN_RESULT = "结果未知，请到持仓页或 Binance 页面核对。"


def when_text(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")


def after_seconds(h: Harness, seconds: float, action) -> None:
    """假时钟走到 ``seconds`` 秒（从测试开始算）时做一次 ``action``：包一层 ``h.sleep``（``run`` 取的是实例属性）。"""
    original = h.sleep
    done: list[bool] = []

    def sleep(step: float) -> None:
        original(step)
        if not done and h.world.now >= seconds:
            done.append(True)
            action()

    h.sleep = sleep


def tamper_ack(h: Harness, **fields) -> None:
    """假引擎写出回执之后，把回执文件里的几个键改掉（模拟格式不对、对不上号的回执）。"""
    original = h.sleep

    def sleep(step: float) -> None:
        original(step)
        path = h.layout.acks / f"{OP_ID}.json"
        if path.exists():
            ack = read_json(path)
            if any(ack.get(k) != v for k, v in fields.items()):
                ack.update(fields)
                write_json(path, ack)

    h.sleep = sleep


def run_with_real_transport_class(h: Harness, monkeypatch, *steps) -> tuple[Result, list[tuple]]:
    """``kernel_transport`` 不注入，走 ``engine.py`` 自己建 ``HttpTransport`` 的那条路；``HttpTransport`` 换成记录参数的假类，
    请求交给按脚本答复的假传输（不开套接字）。返回（结果, 每次建传输时的 (host, port, connect_timeout_s, timeout_s)）。"""
    made: list[tuple] = []
    fake = transport(*steps)
    h.kernel = fake

    class RecordingTransport:
        def __init__(self, host, port, *, connect_timeout_s, timeout_s) -> None:
            made.append((host, port, connect_timeout_s, timeout_s))

        def request(self, method, path, *, headers, body=None):
            return fake.request(method, path, headers=headers, body=body)

    monkeypatch.setattr(engine_flow, "HttpTransport", RecordingTransport)
    deps = EmergencyDeps(adapter_factory=h.em.factory, send_signal=h.world.send_signal,
                         pid_alive=h.world.pid_alive, cmdline_of=h.world.cmdline_of, sleep=h.sleep,
                         monotonic=h.world.monotonic, now_ms=h.now_ms, ask=h.ask, kernel_transport=None,
                         op_id_factory=lambda: OP_ID, engine_now_ms=h.now_ms)
    out, err = StringIO(), StringIO()
    code = main(["emergency", "close", "--yes"], env=h.env(), stdout=out, stderr=err, emergency_deps=deps)
    return Result(code, out.getvalue(), err.getvalue()), made


def state_running(version: int = 12):
    return json_response(200, {"model": {"gate": "running", "version": version}})


def slow(h: Harness, seconds: float, response):
    """一个要走 ``seconds`` 秒（假时钟）才答复的请求。"""
    def step(sent):
        h.world.now += seconds
        return response
    return step


# ---------------------------------------------------------------- N10 (1)：停止请求答复超时也看 5 秒文件


def test_k42_stop_reply_timeout_then_the_file_turns_stopped_after_2_s_so_no_signal_and_exit_0(h):
    h.kernel_running()
    h.kernel = transport(state_running(), UNREACHABLE("io"))      # 连上了、等答复超时：内核可能已经受理
    after_seconds(h, 2.0, lambda: h.write_settings(gate="stopped", age_s=-2.0, version=8))
    result = h.run()

    assert result.code == 0, result.text
    err, out = lines(result.err), lines(result.out)
    assert "请内核停止开仓时没有得到完整的答复：连接被拒绝。" in err
    assert "内核可能已经收到停止请求：接着每秒看一次设置文件，最多 5 秒。" in out
    assert "设置文件里的开仓闸是已停止。" in out
    assert "开仓闸已确认关上。" in out
    assert h.world.signals == [] and not (h.var / "run" / "kernel.nosupervise").exists()
    assert [(s.method, s.path) for s in h.kernel.sent] == [("GET", f"{API_PREFIX}/state"),
                                                           ("POST", f"{API_PREFIX}/ops/stop")]
    written = read_json((h.commands() or h.archived())[0])
    assert written["created_ms"] == NOW + 2_000                 # 看了 0、1、2 秒三次文件，第 2 秒看到已停止才写指令
    assert h.engine.executed == [OP_ID]


def test_k42_stop_request_that_never_connected_looks_once_and_goes_on(h):
    """连接都没建立（``connect``）：停止请求肯定没送到，不白等 5 秒，看一次文件就往下走（指令先发，再停内核）。"""
    h.kernel_running()
    h.kernel = transport(state_running(), UNREACHABLE("connect"))
    result = h.run()

    assert result.code == 0, result.text
    assert "请内核停止开仓时连不上内核（连接被拒绝）：停止请求没有送到。" in lines(result.err)
    written = read_json((h.commands() or h.archived())[0])
    assert written["created_ms"] == NOW                          # 没有等
    assert h.world.signals == [(KERNEL_PID, signal.SIGTERM)]
    assert len(h.signal_seen[0]["commands"]) == 1


def test_k42_stop_reply_timeout_and_the_file_stays_running_goes_to_step_8(h):
    h.kernel_running()
    h.kernel = transport(state_running(), UNREACHABLE("io"))
    result = h.run()

    assert f"等了 {engine_flow.GATE_POLL_TIMES} 秒，设置文件里的开仓闸仍是运行中。" in lines(result.err)
    written = read_json((h.commands() or h.archived())[0])
    assert written["created_ms"] == NOW + 5_000
    assert h.world.signals == [(KERNEL_PID, signal.SIGTERM)]
    assert len(h.signal_seen[0]["commands"]) == 1               # 指令先写出，再停内核
    assert h.settings()["gate"] == "stopped"
    assert result.code == 0, result.text


# ---------------------------------------------------------------- N10 (2)：第 4 步总时限 8 秒


def test_k42_each_kernel_request_gets_min_of_3_s_and_the_time_left(h, monkeypatch):
    h.kernel_running()

    def stop(sent):
        h.write_settings(gate="stopped", age_s=-6.0, version=8)
        return json_response(200, {"status": "succeeded"})

    result, made = run_with_real_transport_class(h, monkeypatch, slow(h, 6.0, state_running()), stop)

    assert result.code == 0, result.text
    assert made == [("127.0.0.1", int(PORT), 3.0, 3.0), ("127.0.0.1", int(PORT), 2.0, 2.0)]
    assert [(s.method, s.path) for s in h.kernel.sent] == [("GET", f"{API_PREFIX}/state"),
                                                           ("POST", f"{API_PREFIX}/ops/stop")]
    assert h.world.signals == []


def test_k42_a_state_request_that_uses_up_the_8_s_means_no_stop_request_and_step_8(h, monkeypatch):
    h.kernel_running()
    result, made = run_with_real_transport_class(h, monkeypatch, slow(h, 8.5, state_running()))

    assert made == [("127.0.0.1", int(PORT), 3.0, 3.0)]          # 没有建第二个传输，也就没发停止
    assert [s.method for s in h.kernel.sent] == ["GET"]
    assert GATE_BUDGET_TEXT_ASK in lines(result.err)
    assert "开仓闸还没确认关上：先发平仓指令，之后再处理闸和内核。" in lines(result.err)
    written = read_json((h.commands() or h.archived())[0])
    assert written["created_ms"] == NOW + 8_500
    assert h.world.signals == [(KERNEL_PID, signal.SIGTERM)]
    assert len(h.signal_seen[0]["commands"]) == 1               # 先写指令，再走第 8 步
    assert h.settings()["gate"] == "stopped"
    assert result.code == 0, result.text


def test_k42_file_polling_after_the_stop_ends_at_the_8_s_limit(h, monkeypatch):
    h.kernel_running()
    result, made = run_with_real_transport_class(h, monkeypatch, slow(h, 5.0, state_running()),
                                                 json_response(200, {"status": "succeeded"}))

    assert made == [("127.0.0.1", int(PORT), 3.0, 3.0), ("127.0.0.1", int(PORT), 3.0, 3.0)]
    assert GATE_BUDGET_TEXT_POLL in lines(result.err)
    assert f"等了 {engine_flow.GATE_POLL_TIMES} 秒，设置文件里的开仓闸仍是运行中。" not in lines(result.err)
    written = read_json((h.commands() or h.archived())[0])
    assert written["created_ms"] == NOW + 8_000                  # 第 5、6、7、8 秒各看一次，到 8 秒就发指令
    assert h.world.signals == [(KERNEL_PID, signal.SIGTERM)]
    assert len(h.signal_seen[0]["commands"]) == 1
    assert result.code == 0, result.text


def test_k42_the_injected_transport_also_respects_the_8_s_limit(h):
    h.kernel_running()
    h.kernel = transport(slow(h, 9.0, state_running()))
    result = h.run()

    assert [s.method for s in h.kernel.sent] == ["GET"]
    assert GATE_BUDGET_TEXT_ASK in lines(result.err)
    assert h.world.signals == [(KERNEL_PID, signal.SIGTERM)]
    assert len(h.signal_seen[0]["commands"]) == 1
    assert result.code == 0, result.text


# ---------------------------------------------------------------- N10 (3)：写指令途中被 Ctrl-C 打断


def test_k42_ctrl_c_inside_send_after_the_file_is_written_says_it_may_have_gone_out(h, monkeypatch):
    class InterruptedAfterWrite(CommandChannel):
        async def send(self, **kwargs):
            await super().send(**kwargs)
            raise KeyboardInterrupt

    monkeypatch.setattr(engine_flow, "CommandChannel", InterruptedAfterWrite)
    result = h.run()

    assert result.code == 130
    [path] = h.commands()
    expires = read_json(path)["expires_ms"]
    err = lines(result.err)
    assert f"已中断：平仓指令可能已经写出：{OP_ID}，到期 {when_text(expires)}" in err
    assert "已经写出的指令不会撤回，引擎在到期之前恢复仍会执行它；请到持仓页或 Binance 页面核对。" in err
    assert "已中断：还没有写出平仓指令。" not in err


def test_k42_ctrl_c_inside_send_before_the_file_is_written_says_nothing_went_out(h, monkeypatch):
    class InterruptedBeforeWrite(CommandChannel):
        async def send(self, **kwargs):
            raise KeyboardInterrupt

    monkeypatch.setattr(engine_flow, "CommandChannel", InterruptedBeforeWrite)
    result = h.run()

    assert result.code == 130
    assert h.commands() == [] and h.archived() == []
    err = lines(result.err)
    assert "已中断：还没有写出平仓指令。" in err
    assert not any("可能已经写出" in line for line in err)


def test_k42_ctrl_c_finds_the_command_also_when_the_engine_already_archived_it(h, monkeypatch):
    class InterruptedAfterArchive(CommandChannel):
        async def send(self, **kwargs):
            sent = await super().send(**kwargs)
            h.layout.commands_done.mkdir(parents=True, exist_ok=True)
            sent.path.rename(h.layout.commands_done / sent.path.name)
            raise KeyboardInterrupt

    monkeypatch.setattr(engine_flow, "CommandChannel", InterruptedAfterArchive)
    result = h.run()

    assert result.code == 130
    [path] = h.archived()
    assert f"已中断：平仓指令可能已经写出：{OP_ID}，到期 {when_text(read_json(path)['expires_ms'])}" in lines(result.err)


# ---------------------------------------------------------------- N10 (4)：写出指令之后的意外异常


def test_k42_an_unexpected_error_after_the_command_went_out_prints_the_op_id_and_exits_1(h, monkeypatch):
    def broken(self, cid, sent_at):
        raise RuntimeError("读回执时出了没想到的错")

    monkeypatch.setattr(engine_flow._Flow, "_wait_ack", broken)
    result = h.run()

    assert result.code == 1
    [path] = h.commands()
    expires = read_json(path)["expires_ms"]
    err = lines(result.err)
    assert err[-2:] == [f"意外错误（RuntimeError：读回执时出了没想到的错）：平仓指令已经写出，操作号 {OP_ID}，"
                        f"到期 {when_text(expires)}。", UNKNOWN_RESULT]
    assert lines(result.out)[-1] == REMINDER_AUDIT              # 三行提醒照常打印
    acquire_kernel_lock(h.var / "kernel.lock").release()         # 锁已经放掉
    acquire_writer_lock(h.layout).release()


def test_k42_an_unexpected_error_before_the_command_says_nothing_went_out_and_exits_1(h, monkeypatch):
    def broken(self):
        raise ValueError("设置文件处理出错")

    monkeypatch.setattr(engine_flow._Flow, "_close_gate_by_file", broken)
    result = h.run()

    assert result.code == 1
    assert h.commands() == [] and h.archived() == []
    assert lines(result.err)[-1] == ("意外错误（ValueError：设置文件处理出错）：还没有写出平仓指令，本命令没有平任何仓；"
                                     "请重跑本命令，或到 Binance 页面处理。")
    acquire_kernel_lock(h.var / "kernel.lock").release()


# ---------------------------------------------------------------- N10 (5)：回执的 op_id、kind 要对得上


def test_k42_an_ack_with_another_op_id_is_a_problem(h):
    tamper_ack(h, op_id="emg-20261202203000-ffffffff")
    result = h.run()

    assert result.code == 1
    err = lines(result.err)
    assert "回执的操作号和发出去的不一致（'emg-20261202203000-ffffffff'）。" in err
    assert "  - 回执的操作号和发出去的不一致" in err


def test_k42_an_ack_of_another_kind_is_a_problem(h):
    tamper_ack(h, kind="reset_symbol")
    result = h.run()

    assert result.code == 1
    err = lines(result.err)
    assert "回执的指令类型不是 close_all（'reset_symbol'）。" in err
    assert "  - 回执的指令类型不是 close_all" in err


# ---------------------------------------------------------------- N10 (6)：补测试


def test_k42_r7_the_stop_marker_is_written_only_after_the_command(h, monkeypatch):
    h.kernel_running()
    h.kernel = transport(UNREACHABLE("connect"))
    seen: list[int] = []
    original = engine_flow._write_marker

    def recording(settings, log):
        seen.append(len(h.commands()) + len(h.archived()))
        return original(settings, log)

    monkeypatch.setattr(engine_flow, "_write_marker", recording)
    result = h.run()

    assert seen == [1]                                           # 写停用标记的那一刻，指令已经在了
    assert (h.var / "run" / "kernel.nosupervise").exists()
    assert result.code == 0, result.text


@pytest.mark.parametrize("mode", [None, "LIVE"])
def test_k42_s1_an_ack_mode_that_cannot_be_read_never_exits_0(h, mode):
    tamper_ack(h, mode=mode)
    result = h.run()

    assert result.code == 1
    assert f"  - 回执里的模式读不懂（{mode!r}）" in lines(result.err)
    assert SUCCESS not in result.text


def test_k42_s2_the_stop_marker_cannot_be_written(h):
    h.kernel_running()
    h.kernel = transport(UNREACHABLE("connect"))
    (h.var / "run" / "kernel.nosupervise").mkdir()               # 标记的位置是个目录：写不进去
    result = h.run()

    assert result.code == 1
    err = lines(result.err)
    assert any(line.startswith(f"无法写停用标记 {h.var / 'run' / 'kernel.nosupervise'}（") for line in err)
    assert engine_flow.GATE_UNCONFIRMED in err and "  - 开仓闸没有确认关上" in err
    assert h.world.signals == []                                 # 没发任何信号
    assert h.engine.executed == [OP_ID]                          # 指令照发
    assert h.settings()["gate"] == "running"


def test_k42_s2_the_pid_file_names_a_process_that_is_not_the_kernel(h):
    h.kernel_running()
    h.world.cmdlines[KERNEL_PID] = "/usr/bin/python3 some_other_tool.py"
    h.kernel = transport(UNREACHABLE("connect"))
    result = h.run()

    assert result.code == 1
    err = lines(result.err)
    assert any(line.startswith(f"进程号文件里的进程（pid {KERNEL_PID}）不是内核（") for line in err)
    assert engine_flow.GATE_UNCONFIRMED in err and "  - 开仓闸没有确认关上" in err
    assert h.world.signals == []
    assert h.engine.executed == [OP_ID]
    assert h.settings()["gate"] == "running"


def test_k42_s2_the_kernel_lock_is_still_taken_after_the_kernel_stopped(h):
    h.kernel_running()
    h.kernel = transport(UNREACHABLE("connect"))
    h.world.on_signal = lambda pid, sig: h.events.append(f"signal:{pid}:{sig}")     # 进程退了，锁却没放
    result = h.run()

    assert result.code == 1
    err = lines(result.err)
    assert any(line.startswith("停了内核之后仍取不到内核锁：") for line in err)
    assert engine_flow.GATE_UNCONFIRMED in err and "  - 开仓闸没有确认关上" in err
    assert h.world.signals == [(KERNEL_PID, signal.SIGTERM)]     # 只给内核发了一次 SIGTERM
    assert h.engine.executed == [OP_ID]
    assert h.settings()["gate"] == "running"


def test_k42_s4_kernel_running_but_the_local_token_is_unreadable(h):
    h.kernel_running()
    h.rig.token_path.unlink()
    result = h.run()

    assert h.kernel.sent == []                                   # 没问内核，更没发停止
    assert any(line.startswith("问不了内核：") for line in lines(result.err))
    assert h.world.signals == [(KERNEL_PID, signal.SIGTERM)]
    assert len(h.signal_seen[0]["commands"]) == 1                # 指令先写出，再停内核
    assert h.settings()["gate"] == "stopped"
    assert result.code == 0, result.text


def test_k42_s4_kernel_state_without_an_integer_model_version(h):
    h.kernel_running()
    h.kernel = transport(json_response(200, {"model": {"gate": "running", "version": "12"}}))
    result = h.run()

    assert [s.method for s in h.kernel.sent] == ["GET"]          # 没发 POST /ops/stop
    assert "内核的状态里没有模型状态版本，发不了停止。" in lines(result.err)
    assert h.world.signals == [(KERNEL_PID, signal.SIGTERM)]
    assert len(h.signal_seen[0]["commands"]) == 1
    assert h.settings()["gate"] == "stopped"
    assert result.code == 0, result.text


@pytest.mark.parametrize("fields, text", [
    ({"per_position": "not a list"}, "  - 回执里的逐仓明细读不懂"),
    ({"per_position": [closed("EULUSDT"), closed("ADAUSDT", "short"), "junk"]}, "  - 逐仓明细里有一项读不懂"),
    ({"warnings": "not a list"}, "  - 回执里的警告读不懂"),
])
def test_k42_s8_an_ack_of_the_wrong_shape_never_exits_0(h, fields, text):
    tamper_ack(h, **fields)
    result = h.run()

    assert result.code == 1
    assert text in lines(result.err)
    assert SUCCESS not in result.text


# ================================================================ X1k-2（P4 约定 §13.0 N11 的补做）
#
# 下面全部是追加的用例，上面的用例一个字没动。N11 (1) 没有做（见 X1k-2 报告：照做会让上面三条 K4-2 的断言不过）。

from dmr_kernel.bridge import writer as writer_module  # noqa: E402


def test_n11_2_an_os_error_after_the_command_file_was_written_says_it_may_have_gone_out(h, monkeypatch):
    """``CommandChannel._send`` 写完文件之后，``finally`` 里的 ``os.close`` 抛 ``OSError``：先找文件，找到就说可能已经写出。"""
    import os as real_os

    class ClosingFails:
        def __getattr__(self, name):
            return getattr(real_os, name)

        @staticmethod
        def close(fd):
            real_os.close(fd)
            raise OSError(5, "Input/output error")

    monkeypatch.setattr(writer_module, "os", ClosingFails())
    result = h.run()

    assert result.code == 1
    [path] = h.commands()
    expires = read_json(path)["expires_ms"]
    assert lines(result.err)[-2:] == [
        f"写指令时出错（OSError：Input/output error）：平仓指令可能已经写出：{OP_ID}，到期 {when_text(expires)}",
        UNKNOWN_RESULT]
    assert "没有写出平仓指令" not in result.err


def test_n11_2_an_os_error_before_anything_was_written_still_says_nothing_went_out(h, monkeypatch):
    class Unwritable(CommandChannel):
        async def send(self, **kwargs):
            raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(engine_flow, "CommandChannel", Unwritable)
    result = h.run()

    assert result.code == 1
    assert lines(result.err)[-1] == ("指令目录写不进去（PermissionError：Permission denied）：没有写出平仓指令。"
                                     "请到 Binance 页面核对。")
    assert h.commands() == []


def test_n11_3_ctrl_c_inside_send_without_a_file_names_the_op_id_and_the_double_ctrl_c_caveat(h, monkeypatch):
    class InterruptedBeforeWrite(CommandChannel):
        async def send(self, **kwargs):
            raise KeyboardInterrupt

    monkeypatch.setattr(engine_flow, "CommandChannel", InterruptedBeforeWrite)
    result = h.run()

    assert result.code == 130
    err = lines(result.err)
    first = err.index("已中断：还没有写出平仓指令。")
    assert err[first + 1] == (f"还没有写出平仓指令（操作号 {OP_ID}）；如果连按了两次 Ctrl-C，指令仍可能在之后写出，"
                              "请到持仓页核对")


def test_n11_3_ctrl_c_at_the_confirmation_has_no_double_ctrl_c_caveat(h):
    def interrupted(question: str) -> str:
        raise KeyboardInterrupt

    h.ask = interrupted
    result = h.run([])                                             # 不带 --yes：第 5 步会问

    assert result.code == 130
    err = lines(result.err)
    assert "已中断：还没有写出平仓指令。" in err
    assert not any("连按了两次" in line for line in err)
    assert h.commands() == []


def test_n11_4_send_that_writes_the_file_then_raises_says_it_may_have_gone_out_and_exits_1(h, monkeypatch):
    class BrokenAfterWrite(CommandChannel):
        async def send(self, **kwargs):
            await super().send(**kwargs)
            raise RuntimeError("写完之后出了没想到的错")

    monkeypatch.setattr(engine_flow, "CommandChannel", BrokenAfterWrite)
    result = h.run()

    assert result.code == 1
    [path] = h.commands()
    expires = read_json(path)["expires_ms"]
    assert lines(result.err)[-2:] == [
        f"意外错误（RuntimeError：写完之后出了没想到的错）：平仓指令可能已经写出，操作号 {OP_ID}，到期 {when_text(expires)}。",
        UNKNOWN_RESULT]


def test_n11_5_state_5_s_then_stop_reply_timeout_after_1_s_and_a_running_file_ends_at_8_s(h):
    h.kernel_running()
    h.kernel = transport(slow(h, 5.0, state_running()), slow(h, 1.0, UNREACHABLE("io")))
    result = h.run()

    err, out = lines(result.err), lines(result.out)
    assert "请内核停止开仓时没有得到完整的答复：连接被拒绝。" in err
    assert "内核可能已经收到停止请求：接着每秒看一次设置文件，最多 5 秒。" in out
    assert GATE_BUDGET_TEXT_POLL in err
    written = read_json((h.commands() or h.archived())[0])
    assert written["created_ms"] == NOW + 8_000                  # 第 6、7、8 秒各看一次，时限用尽就写指令
    assert h.world.signals == [(KERNEL_PID, signal.SIGTERM)]
    assert len(h.signal_seen[0]["commands"]) == 1               # 指令在 SIGTERM 之前写出
    assert result.code == 0, result.text


def test_n11_6_the_command_file_name_rule_is_the_same_as_the_writers():
    assert engine_flow._COMMAND_FILE_RE.pattern == writer_module._COMMAND_NAME_RE.pattern == r"^\d+-(.+)$"


# ================================================================ 修补轮 FR-K（X1 §11 V12 (3)、(5) 的 R12）
#
# 全部是追加的用例，上面的用例一个字没动。

from dmr_kernel.cli.client import KernelUnreachable  # noqa: E402

GATE_CTRL_C_LINE = "开仓闸没有确认关上：请到总览页按『停止』"


def _kernel_silent(h: Harness) -> None:
    """内核在运行但连不上：第 4 步确认不了闸（设置文件新鲜且是运行中）。"""
    h.kernel_running()
    h.kernel = transport(UNREACHABLE("connect"))


def test_frk_v12_3_an_os_error_after_writing_with_the_gate_unconfirmed_forces_the_gate_shut_first(h, monkeypatch):
    _kernel_silent(h)

    class BrokenAfterWrite(CommandChannel):
        async def send(self, **kwargs):
            await super().send(**kwargs)
            raise OSError(5, "Input/output error")

    monkeypatch.setattr(engine_flow, "CommandChannel", BrokenAfterWrite)
    result = h.run()

    assert result.code == 1
    assert h.world.signals == [(KERNEL_PID, signal.SIGTERM)]          # 第 8 步的强制关闸
    assert len(h.signal_seen[0]["commands"]) == 1                     # 指令文件在停内核之前已经在了
    assert h.settings()["gate"] == "stopped" and (h.var / "run" / "kernel.nosupervise").exists()
    [path] = h.commands()
    expires = read_json(path)["expires_ms"]
    assert lines(result.err)[-2:] == [
        f"写指令时出错（OSError：Input/output error）：平仓指令可能已经写出：{OP_ID}，到期 {when_text(expires)}",
        UNKNOWN_RESULT]
    assert "开仓闸已确认关上。" in lines(result.out) and REMINDER_GATE in lines(result.out)


def test_frk_v12_3_an_unexpected_error_after_writing_with_the_gate_unconfirmed_forces_the_gate_shut_first(h,
                                                                                                         monkeypatch):
    _kernel_silent(h)

    class BrokenAfterWrite(CommandChannel):
        async def send(self, **kwargs):
            await super().send(**kwargs)
            raise RuntimeError("写完之后出了没想到的错")

    monkeypatch.setattr(engine_flow, "CommandChannel", BrokenAfterWrite)
    result = h.run()

    assert result.code == 1
    assert h.world.signals == [(KERNEL_PID, signal.SIGTERM)]
    assert h.settings()["gate"] == "stopped"
    [path] = h.commands()
    expires = read_json(path)["expires_ms"]
    assert lines(result.err)[-2:] == [
        f"意外错误（RuntimeError：写完之后出了没想到的错）：平仓指令可能已经写出，操作号 {OP_ID}，到期 {when_text(expires)}。",
        UNKNOWN_RESULT]
    assert REMINDER_GATE in lines(result.out)


def test_frk_v12_3_a_failing_forced_close_still_prints_the_lines_and_says_the_gate_is_unconfirmed(h, monkeypatch):
    _kernel_silent(h)
    monkeypatch.setattr(engine_flow, "_write_marker", lambda settings, log: None)   # 停用标记写不了：强制关闸做不成

    class BrokenAfterWrite(CommandChannel):
        async def send(self, **kwargs):
            await super().send(**kwargs)
            raise OSError(5, "Input/output error")

    monkeypatch.setattr(engine_flow, "CommandChannel", BrokenAfterWrite)
    result = h.run()

    assert result.code == 1
    assert h.world.signals == [] and h.settings()["gate"] == "running"
    assert engine_flow.GATE_UNCONFIRMED in lines(result.err)
    assert lines(result.err)[-1] == UNKNOWN_RESULT


def test_frk_v12_3_ctrl_c_after_writing_with_the_gate_unconfirmed_only_adds_one_line(h, monkeypatch):
    _kernel_silent(h)

    class InterruptedAfterWrite(CommandChannel):
        async def send(self, **kwargs):
            await super().send(**kwargs)
            raise KeyboardInterrupt

    monkeypatch.setattr(engine_flow, "CommandChannel", InterruptedAfterWrite)
    result = h.run()

    assert result.code == 130
    assert GATE_CTRL_C_LINE in lines(result.err)
    assert h.world.signals == [] and h.settings()["gate"] == "running"   # 不做动作
    assert not (h.var / "run" / "kernel.nosupervise").exists()


def test_frk_v12_3_ctrl_c_after_writing_with_the_gate_confirmed_has_no_extra_line(h, monkeypatch):
    class InterruptedAfterWrite(CommandChannel):
        async def send(self, **kwargs):
            await super().send(**kwargs)
            raise KeyboardInterrupt

    monkeypatch.setattr(engine_flow, "CommandChannel", InterruptedAfterWrite)
    result = h.run()                                                  # 内核不在：第 4 步改文件关上了闸

    assert result.code == 130
    assert GATE_CTRL_C_LINE not in lines(result.err)


def test_frk_r12_state_5_s_then_a_stop_reply_that_times_out_after_1_s_ends_at_8_s(h):
    """X1k-2-R12：N11 (5) 那条用例的答复超时写成 ``KernelUnreachable("io", "timed out")``。"""
    h.kernel_running()
    h.kernel = transport(slow(h, 5.0, state_running()), slow(h, 1.0, KernelUnreachable("io", "timed out")))
    result = h.run()

    err, out = lines(result.err), lines(result.out)
    assert "请内核停止开仓时没有得到完整的答复：timed out。" in err
    assert "内核可能已经收到停止请求：接着每秒看一次设置文件，最多 5 秒。" in out
    assert GATE_BUDGET_TEXT_POLL in err
    written = read_json((h.commands() or h.archived())[0])
    assert written["created_ms"] == NOW + 8_000
    assert h.world.signals == [(KERNEL_PID, signal.SIGTERM)]
    assert len(h.signal_seen[0]["commands"]) == 1
    assert result.code == 0, result.text


# ---------------------------------------------------------------- FR-K-R1：V12 (4) 前半（主控裁定 (a)）


def test_frk_r1_engine_mode_marker_reminder_names_the_real_marker_path(h):
    """引擎模式的停用标记提醒写实际路径 ``<var_dir>/run/kernel.nosupervise``；缺省模式的 ``MARKER_REMINDER`` 原样不动。"""
    from dmr_kernel.cli.emergency import MARKER_REMINDER

    h.kernel_running()
    h.kernel = transport(UNREACHABLE("connect"))                  # 内核不答 → 第 8 步写停用标记、停内核
    result = h.run()

    marker = h.var / "run" / "kernel.nosupervise"
    assert result.code == 0, result.text
    assert marker.exists()
    assert marker.is_absolute() and str(marker) != "var/run/kernel.nosupervise"
    out = lines(result.out)
    assert f"提醒：停用标记仍在，确认后删除 {marker} 再启动内核。" in out
    assert "提醒：停用标记仍在，确认后删除 var/run/kernel.nosupervise 再启动内核。" not in out
    assert sum("停用标记仍在" in line for line in out) == 1      # 只有一句，没有另加一行
    assert MARKER_REMINDER == "停用标记仍在，确认后删除 var/run/kernel.nosupervise 再启动内核"


# ================================================================ 修补轮二 FR2-K（X1 §11 V14 (4)）
#
# 全部是追加的用例，上面的用例一个字没动。


def test_fr2_4_ctrl_c_during_the_forced_gate_close_of_step_8_exits_130_and_says_it_once(h, monkeypatch):
    """FR-K-S4：指令已经写出（``self.sent`` 有了），第 8 步强制关闸时（等内核停下的那几秒）按 Ctrl-C、闸没有确认关上
    → 退出码 130，「开仓闸没有确认关上」那句只打印一次，不再做别的动作。"""
    _kernel_silent(h)
    stops: list[int] = []

    def interrupted(*args, **kwargs):
        stops.append(1)
        raise KeyboardInterrupt
    monkeypatch.setattr(engine_flow, "_stop_kernel", interrupted)
    result = h.run()

    assert result.code == 130, result.text
    assert stops == [1]                                               # 第 8 步走到了停内核那一刻
    err, out = lines(result.err), lines(result.out)
    assert err.count(GATE_CTRL_C_LINE) == 1
    assert sum("开仓闸没有确认关上" in line for line in err) == 1
    assert engine_flow.GATE_UNCONFIRMED not in err
    [path] = h.commands()
    expires = read_json(path)["expires_ms"]
    assert (f"已中断：已经写出的平仓指令不会撤回（操作号 {OP_ID}），引擎在 {when_text(expires)} 之前仍会执行它。"
            "请到 Binance 页面核对。") in err
    assert h.world.signals == [] and h.settings()["gate"] == "running"   # 中断之后不再做动作
    assert "提醒：开仓闸没能确认关上（见上面的说明）；恢复交易要项目总开发师在网页上按「启动」。" in out
    assert f"提醒：停用标记仍在，确认后删除 {h.var / 'run' / 'kernel.nosupervise'} 再启动内核。" in out
