"""ledger.repo_config：config_item 表的仓储函数（上层经 ledger.write / ledger.read 调用）。"""
from __future__ import annotations

from decimal import Decimal

import pytest

from dmr_kernel.ledger import repo_audit, repo_config
from dmr_kernel.ledger.records import ConfigItemRecord

NOW = 1_760_000_123_000


async def test_new_ledger_has_no_config_items(ledger):
    assert await ledger.read(repo_config.load_all) == []
    assert await ledger.read(repo_config.get_item, "leverage") is None


async def test_init_missing_inserts_only_absent_keys_and_never_overwrites(ledger):
    first = await ledger.write(repo_config.init_missing, {"leverage": 2, "max_symbols": 30}, at_ms=NOW)
    assert sorted(first) == ["leverage", "max_symbols"]
    # 第二次：已有的键不动，新键才写
    second = await ledger.write(repo_config.init_missing, {"leverage": 9, "cooldown_bars": 4}, at_ms=NOW + 1)
    assert second == ["cooldown_bars"]
    rows = {r.key: r for r in await ledger.read(repo_config.load_all)}
    assert rows["leverage"].value == 2  # 没被 9 覆盖
    assert rows["cooldown_bars"].value == 4
    assert all(isinstance(r, ConfigItemRecord) for r in rows.values())


async def test_init_missing_stores_none_as_null_and_decimal_as_text(ledger):
    await ledger.write(repo_config.init_missing, {"leverage": None, "trade_notional_usdt": Decimal("10.50"),
                                                  "takeover_symbols": ["BTCUSDT"]}, at_ms=NOW, updated_by="system")
    rows = {r.key: r for r in await ledger.read(repo_config.load_all)}
    assert rows["leverage"].value is None  # 行在、值为空：和「键不存在」要分得开
    assert rows["trade_notional_usdt"].value == "10.50"  # JSON 里的 Decimal 一律是字符串，写法原样保留
    assert rows["takeover_symbols"].value == ["BTCUSDT"]
    assert {r.updated_by for r in rows.values()} == {"system"}
    assert {r.updated_ms for r in rows.values()} == {NOW}


async def test_load_all_is_sorted_by_key(ledger):
    await ledger.write(repo_config.init_missing, {"b_key": 1, "a_key": 2, "c_key": 3}, at_ms=NOW)
    assert [r.key for r in await ledger.read(repo_config.load_all)] == ["a_key", "b_key", "c_key"]


async def test_set_item_updates_value_and_writes_audit_in_the_same_transaction(ledger):
    await ledger.write(repo_config.init_missing, {"leverage": 2}, at_ms=NOW)
    rec = await ledger.write(repo_config.set_item, "leverage", 3, operator="alice", at_ms=NOW + 5)
    assert isinstance(rec, ConfigItemRecord)
    assert (rec.key, rec.value, rec.updated_by, rec.updated_ms) == ("leverage", 3, "alice", NOW + 5)
    assert (await ledger.read(repo_config.get_item, "leverage")) == rec
    audits = await ledger.read(repo_audit.recent)
    assert len(audits) == 1
    a = audits[0]
    assert (a.at_ms, a.operator, a.action, a.target, a.result) == (NOW + 5, "alice", "config.set", "leverage", "ok")
    assert a.before == {"value": 2} and a.after == {"value": 3}


async def test_set_item_creates_the_row_when_absent(ledger):
    rec = await ledger.write(repo_config.set_item, "leverage", 4, operator="bob", at_ms=NOW)
    assert rec.value == 4
    audit = (await ledger.read(repo_audit.recent))[0]
    assert audit.before is None and audit.after == {"value": 4}


async def test_set_item_decimal_and_list_values_roundtrip_as_json(ledger):
    await ledger.write(repo_config.set_item, "trade_notional_usdt", Decimal("12.5"), operator="a", at_ms=NOW)
    await ledger.write(repo_config.set_item, "takeover_symbols", ["BTCUSDT", "ETHUSDT"], operator="a", at_ms=NOW)
    assert (await ledger.read(repo_config.get_item, "trade_notional_usdt")).value == "12.5"
    assert (await ledger.read(repo_config.get_item, "takeover_symbols")).value == ["BTCUSDT", "ETHUSDT"]
    audits = await ledger.read(repo_audit.recent)
    assert {a.target: a.after for a in audits} == {"trade_notional_usdt": {"value": "12.5"},
                                                   "takeover_symbols": {"value": ["BTCUSDT", "ETHUSDT"]}}


async def test_set_item_rolls_back_the_config_row_when_the_audit_append_fails(ledger, monkeypatch):
    await ledger.write(repo_config.init_missing, {"leverage": 2}, at_ms=NOW)

    def boom(*args, **kwargs):
        raise RuntimeError("审计写不进去")

    monkeypatch.setattr(repo_audit, "append", boom)
    with pytest.raises(RuntimeError, match="审计写不进去"):
        await ledger.write(repo_config.set_item, "leverage", 5, operator="alice", at_ms=NOW + 1)
    monkeypatch.undo()
    assert (await ledger.read(repo_config.get_item, "leverage")).value == 2  # 配置值随事务回滚
    assert await ledger.read(repo_audit.recent) == []


@pytest.mark.parametrize("operator", ["", "   "])
async def test_set_item_refuses_an_empty_operator(ledger, operator):
    with pytest.raises(ValueError):
        await ledger.write(repo_config.set_item, "leverage", 3, operator=operator, at_ms=NOW)
    assert await ledger.read(repo_config.load_all) == []
