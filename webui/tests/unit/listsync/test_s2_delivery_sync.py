"""第二阶段 S2-T-76（约定 K-7 第 4 条，WP-14）：名单里已排定下架/交割的币不进名单，拒收原因写明时间。"""
from __future__ import annotations

from decimal import Decimal

from listsync_world import make_instrument, member, payload
from dmr_kernel.core.types import Instrument

SCHEDULED_MS = 1_798_243_200_000          # 2026-12-26 00:00 UTC


def scheduled(symbol: str, delivery_ms: int = SCHEDULED_MS) -> Instrument:
    base = make_instrument(symbol)
    return Instrument(symbol=base.symbol, base=base.base, quote=base.quote, contract_type=base.contract_type,
                      status=base.status, tick_size=base.tick_size, step_size=base.step_size, min_qty=base.min_qty,
                      min_notional=base.min_notional, delivery_ms=delivery_ms)


async def test_a_scheduled_symbol_is_rejected_with_its_delivery_time(make_sync, rules):
    rules._by_symbol["ZKUSDT"] = scheduled("ZKUSDT")
    rules._by_symbol["TIAUSDT"] = scheduled("TIAUSDT", 4133404800000)            # 缺省值：照常
    body = payload(onlycoin=[member("ZKUSDT", "LONG", 65.0), member("TIAUSDT", "LONG", 70.0),
                             member("NOSUCHUSDT", "SHORT", 60.0)])
    sync, _ = make_sync((200, body))
    view = await sync.poll()
    assert [m.symbol for m in view.members] == ["TIAUSDT"]
    reasons = dict(view.rejected)
    assert reasons["ZKUSDT"] == "已排定下架/交割：2026-12-26 00:00"
    assert reasons["NOSUCHUSDT"] == "交易所合约清单里查不到"


async def test_a_non_trading_contract_keeps_the_old_reason(make_sync, rules):
    rules._by_symbol["ZKUSDT"] = make_instrument("ZKUSDT", status="SETTLING")
    sync, _ = make_sync((200, payload(onlycoin=[member("ZKUSDT", "LONG", 65.0)])))
    view = await sync.poll()
    assert dict(view.rejected)["ZKUSDT"] == "非交易状态（SETTLING/PERPETUAL/USDT）"
