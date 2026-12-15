"""第二阶段 S2-T-77（约定 K-8，WP-15）：引擎账本每小时在线备份。

- 引擎模式注册作业 ``engine_ledger_backup``（每小时）；缺省模式没有这个作业。
- 备份进 ``backup_dir/engine/``，文件名带 ``engine-dry``（真实是 ``engine-live``），备份本身 ``integrity_check`` 过、能读出行。
- 没有指向文件：跳过（不告警）；备份失败：WARNING ``engine_ledger_backup_failed``（去重）。
测试用引擎模式的真装配（假适配层、注入时钟），引擎一侧是 ``bridge_kit`` 的假账本。
"""
from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path

import pytest

from dmr_kernel.core import scheduler
from dmr_kernel.core.clock import ManualClock
from dmr_kernel.core.scheduler import ENGINE_JOB_NAMES, HOUR_S, build_kernel
from dmr_kernel.core.types import AlertLevel
from dmr_kernel.ledger import repo_alerts
from dmr_kernel.settings import load_settings
from tests.support.fake_adapter import FakeAdapter
from tests.unit.bridge.bridge_kit import T0, make_bridge_dirs, make_engine
from tests.unit.listsync.listsync_world import make_instrument

NOW = T0 + 5000


@asynccontextmanager
async def engine_kernel(tmp_path: Path, *, with_engine: bool = True, mode: str = "dry", run_jobs: bool = False):
    engine = make_engine(tmp_path / "bridge", mode=mode, heartbeat_ms=NOW) if with_engine else None
    if not with_engine:
        make_bridge_dirs(tmp_path / "bridge")
    adapter = FakeAdapter()
    adapter.set_read("load_instruments", [make_instrument("EULUSDT")])
    settings = load_settings({"DMR_ENV": "engine", "DMR_VAR_DIR": str(tmp_path / "var"),
                              "DMR_BACKUP_DIR": str(tmp_path / "backup"), "DMR_BRIDGE_DIR": str(tmp_path / "bridge")},
                             webui_root=tmp_path / "webui")
    kernel = build_kernel(settings, clock=ManualClock(NOW), adapter=adapter)
    try:
        await kernel.start(serve_http=False, run_jobs=run_jobs)
        yield kernel, engine
    finally:
        await kernel.stop()
        if engine is not None:
            engine.close()


async def alerts_of(kernel, kind: str) -> list:
    await kernel.notifier.flush()
    return [record for record in await kernel.ledger.read(repo_alerts.recent, 100) if record.kind == kind]


def test_the_job_is_an_engine_job_only():
    assert "engine_ledger_backup" in ENGINE_JOB_NAMES
    assert "engine_ledger_backup" not in scheduler.JOB_NAMES


async def test_the_engine_kernel_registers_it_hourly(tmp_path):
    async with engine_kernel(tmp_path, run_jobs=True) as (kernel, _engine):
        job = kernel.scheduler.get_job("engine_ledger_backup")
        assert job is not None and job.trigger.interval.total_seconds() == HOUR_S
        assert "engine_ledger_backup" in kernel.jobs


async def test_a_backup_lands_in_backup_engine_with_the_mode_in_its_name(tmp_path):
    async with engine_kernel(tmp_path) as (kernel, engine):
        engine.add_gate_event(reason="gate_closed", ts_ms=T0)
        await kernel.jobs["engine_ledger_backup"]()
        files = sorted((tmp_path / "backup" / "engine").glob("*.sqlite"))
        assert len(files) == 1 and files[0].name.startswith("ledger-") and files[0].name.endswith("-engine-dry.sqlite")
        with closing(sqlite3.connect(f"file:{files[0]}?mode=ro", uri=True)) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert conn.execute("SELECT COUNT(*) FROM gate_event").fetchone()[0] == 1
        assert not list((tmp_path / "backup").glob("ledger-*-engine-*.sqlite"))     # 不放主目录
        assert await alerts_of(kernel, "engine_ledger_backup_failed") == []


async def test_a_live_pointer_names_the_backup_engine_live(tmp_path):
    async with engine_kernel(tmp_path, mode="live") as (kernel, _engine):
        await kernel.jobs["engine_ledger_backup"]()
        assert [path.name.endswith("-engine-live.sqlite")
                for path in (tmp_path / "backup" / "engine").glob("*.sqlite")] == [True]


async def test_no_pointer_file_skips_without_an_alert(tmp_path):
    async with engine_kernel(tmp_path, with_engine=False) as (kernel, _engine):
        await kernel.jobs["engine_ledger_backup"]()
        assert not (tmp_path / "backup" / "engine").exists()
        assert await alerts_of(kernel, "engine_ledger_backup_failed") == []


async def test_a_failing_backup_raises_a_deduplicated_warning(tmp_path, monkeypatch):
    from dmr_kernel.ledger import backup

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(backup, "online_backup", broken)
    async with engine_kernel(tmp_path) as (kernel, _engine):
        await kernel.jobs["engine_ledger_backup"]()
        await kernel.jobs["engine_ledger_backup"]()
        found = await alerts_of(kernel, "engine_ledger_backup_failed")
        assert len(found) == 1 and found[0].level is AlertLevel.WARNING
        assert found[0].message == f"引擎账本在线备份失败（{tmp_path / 'backup' / 'engine'}）：OSError"
