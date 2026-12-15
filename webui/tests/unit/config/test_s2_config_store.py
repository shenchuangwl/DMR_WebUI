"""第二阶段 S2-T-71（约定 §4.3、§5.1「新内核遇到旧内核留下的内核账本」、§10 R-5）：真实内核账本副本上的 ``ConfigStore.load``。

把 ``SNAP/ledgers/kernel-ledger-*.sqlite`` 拷到 ``tmp_path``、``chmod 0600`` 之后，以引擎环境加载：九个新配置项补上初值、
旧值一个不变；字典类取值给副本；把单笔金额上限调到低于单币种表里最大一项被拒。

内核账本含账号口令散列、会话、审计：
- 只许在 ``--basetemp`` 指到 ``WS/stage2/runs/K-basetemp-<序号>``（0700）时跑；``tmp_path`` 在系统临时目录下就跳过（不复制到 /tmp）。
- 不直接打开 SNAP 里的文件（只按字节复制，不经 SQLite，不会在 SNAP 里生成 -shm/-wal）。
- 用例结束时删掉副本（连同 -wal/-shm、升级前的在线备份）；断言失败时也不把账本内容打印出来（只比结论）。
找不到快照（换了机器）就跳过；也可以用环境变量 ``DMR_S2_KERNEL_LEDGER`` 指定副本的来源。
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import tempfile
from contextlib import closing
from decimal import Decimal
from pathlib import Path

import pytest

from dmr_kernel.core import configdefs as cd
from dmr_kernel.core.clock import ManualClock
from dmr_kernel.core.config import ConfigStore
from dmr_kernel.core.events import EventBus
from dmr_kernel.core.types import Environment
from dmr_kernel.ledger.writer import Ledger

D = Decimal
SNAP_LEDGERS = Path(__file__).resolve().parents[4] / "stage2" / "backup-pre-stage2" / "ledgers"
S2_KEYS = ["trade_notional_by_symbol", "engine_expected_leverage_max", "engine_expected_margin_mode",
           "engine_expected_multi_assets", "engine_alert_list_empty_min", "engine_alert_rules_stale_h",
           "engine_alert_cycle_overdue_min", "engine_alert_consecutive_cycles", "engine_alert_backfill_cycles"]


def snapshot_ledger() -> Path | None:
    chosen = os.environ.get("DMR_S2_KERNEL_LEDGER")
    if chosen:
        return Path(chosen) if Path(chosen).is_file() else None
    found = sorted(SNAP_LEDGERS.glob("kernel-ledger-*.sqlite")) if SNAP_LEDGERS.is_dir() else []
    return found[-1] if found else None


def stored_config(path: Path) -> dict[str, object]:
    """副本里 config_item 表的（键 → 原始文本值）。只读连接；返回值只用来比结论，不打印。"""
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, isolation_level=None, timeout=5)) as conn:
        return {key: value for key, value in conn.execute("SELECT key, value FROM config_item")}


@pytest.fixture
def ledger_copy(tmp_path):
    source = snapshot_ledger()
    if source is None:
        pytest.skip("没有可用的内核账本快照（SNAP/ledgers/kernel-ledger-*.sqlite）")
    if Path(tempfile.gettempdir()).resolve() in tmp_path.resolve().parents:
        pytest.skip("内核账本副本不得放在系统临时目录：请用 --basetemp 指到 WS/stage2/runs/K-basetemp-<序号>")
    work = tmp_path / "kernel"
    work.mkdir(mode=0o700)
    copy = work / "ledger.sqlite"
    shutil.copyfile(source, copy)                              # 只按字节复制：不经 SQLite 打开快照
    os.chmod(copy, 0o600)
    try:
        yield copy
    finally:
        for path in (work, tmp_path / "backup"):              # 副本、-wal/-shm、升级前的备份一律删掉
            shutil.rmtree(path, ignore_errors=True)


async def test_loading_an_old_kernel_ledger_adds_the_nine_keys_and_keeps_every_old_value(ledger_copy, tmp_path):
    assert stat.S_IMODE(ledger_copy.stat().st_mode) == 0o600
    before = stored_config(ledger_copy)
    assert not set(before) & set(S2_KEYS), "快照里不应已有第二阶段的键"
    clock = ManualClock(1_796_241_660_000)
    ledger = Ledger.open(ledger_copy, backup_dir=tmp_path / "backup", clock=clock)
    try:
        store = ConfigStore(ledger, EventBus(), clock, Environment.ENGINE, deploy_switch=False)
        await store.load()
        after = stored_config(ledger_copy)
        added = set(after) - set(before)
        assert added == set(S2_KEYS), "新补上的键不是恰好那九个"
        unchanged = all(after[key] == value for key, value in before.items())
        assert unchanged, "旧值有变化"                                    # 只比结论：不把账本内容打印出来
        initial = cd.initial_values(Environment.ENGINE)
        for key in S2_KEYS:
            assert store.get(key) == initial[key], key
        assert store.get("trade_notional_by_symbol") == {}
        assert store.get("engine_expected_leverage_max") is None and store.get("engine_alert_list_empty_min") == 180

        # 字典类取值给副本
        await store.set("trade_notional_max_usdt", D("100"), operator="s2-test")
        await store.set("trade_notional_by_symbol", {"LTCUSDT": "20"}, operator="s2-test")
        got = store.get("trade_notional_by_symbol")
        got["EULUSDT"] = D("7")
        assert store.get("trade_notional_by_symbol") == {"LTCUSDT": D("20")}
        assert store.snapshot()["trade_notional_by_symbol"] is not store.snapshot()["trade_notional_by_symbol"]
        # 上限调到低于表里最大一项：拒绝，什么都不改
        with pytest.raises(cd.ConfigError) as caught:
            await store.set("trade_notional_max_usdt", D("19"), operator="s2-test")
        assert "单笔金额上限不能小于单币种金额里最大的一项（LTCUSDT 是 20 USDT）" in str(caught.value)
        assert store.get("trade_notional_max_usdt") == D("100")
    finally:
        ledger.close_sync()
