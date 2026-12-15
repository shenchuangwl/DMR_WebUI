"""第二阶段 S2-T-76（约定 K-7，WP-14）：合约的 ``deliveryDate`` 解析、「已排定下架/交割」的判定与名单查表。

- ``binance_public._instrument`` 取 ``deliveryDate`` 为 ``delivery_ms``（缺这一字段为 ``None``）。
- 永续的缺省值 4133404800000 不算排定；别的值（且是 PERPETUAL）算排定；非永续不看。
- 排定的合约 ``lookup_list_code`` 为 ``None``；``get`` 照样查得到；``tradable`` 不变（替身模式在用）。
"""
from __future__ import annotations

from decimal import Decimal

from dmr_kernel.core.clock import ManualClock
from dmr_kernel.core.types import PERPETUAL_DEFAULT_DELIVERY_MS, Instrument
from dmr_kernel.exchange import binance_public
from dmr_kernel.exchange.rules import InstrumentRules

D = Decimal
SCHEDULED_MS = 1_798_243_200_000          # 2026-12-26 00:00 UTC


def market(symbol: str = "BTCUSDT", **info_changes) -> dict:
    info = {"symbol": symbol, "contractType": "PERPETUAL", "status": "TRADING", "baseAsset": symbol[:-4],
            "quoteAsset": "USDT", "onboardDate": "1569398400000", "deliveryDate": PERPETUAL_DEFAULT_DELIVERY_MS,
            "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.10"},
                        {"filterType": "LOT_SIZE", "minQty": "0.001", "stepSize": "0.001"},
                        {"filterType": "MIN_NOTIONAL", "notional": "100"}]}
    info.update(info_changes)
    info = {key: value for key, value in info.items() if value is not None}
    return {"id": symbol, "info": info}


def instrument(symbol: str, *, delivery_ms, contract_type: str = "PERPETUAL", status: str = "TRADING") -> Instrument:
    return Instrument(symbol=symbol, base=symbol[:-4], quote="USDT", contract_type=contract_type, status=status,
                      tick_size=D("0.1"), step_size=D("1"), min_qty=D("1"), min_notional=D("5"), delivery_ms=delivery_ms)


def test_the_default_constant():
    assert PERPETUAL_DEFAULT_DELIVERY_MS == 4133404800000


def test_delivery_date_is_parsed_and_missing_is_none():
    assert binance_public._instrument(market()).delivery_ms == PERPETUAL_DEFAULT_DELIVERY_MS
    assert binance_public._instrument(market(deliveryDate=str(SCHEDULED_MS))).delivery_ms == SCHEDULED_MS
    assert binance_public._instrument(market(deliveryDate=None)).delivery_ms is None


def test_only_a_non_default_perpetual_delivery_is_scheduled_and_tradable_does_not_look_at_it():
    default = instrument("BTCUSDT", delivery_ms=PERPETUAL_DEFAULT_DELIVERY_MS)
    unknown = instrument("ETHUSDT", delivery_ms=None)
    scheduled = instrument("ZKUSDT", delivery_ms=SCHEDULED_MS)
    quarterly = instrument("BTCUSDT_261226", delivery_ms=SCHEDULED_MS, contract_type="CURRENT_QUARTER")
    assert (default.delivery_scheduled, unknown.delivery_scheduled, quarterly.delivery_scheduled) == (False,) * 3
    assert scheduled.delivery_scheduled is True
    assert scheduled.tradable is True and default.tradable is True and quarterly.tradable is False


def test_lookup_list_code_refuses_a_scheduled_contract_but_get_still_finds_it():
    rules = InstrumentRules(ManualClock(0))
    rules._by_symbol = {"BTCUSDT": instrument("BTCUSDT", delivery_ms=PERPETUAL_DEFAULT_DELIVERY_MS),
                        "ZKUSDT": instrument("ZKUSDT", delivery_ms=SCHEDULED_MS),
                        "ETHUSDT": instrument("ETHUSDT", delivery_ms=None),
                        "OLDUSDT": instrument("OLDUSDT", delivery_ms=None, status="SETTLING")}
    assert rules.lookup_list_code("BTCUSDT").symbol == "BTCUSDT"
    assert rules.lookup_list_code("ETHUSDT").symbol == "ETHUSDT"
    assert rules.lookup_list_code("ZKUSDT") is None and rules.get("ZKUSDT").delivery_ms == SCHEDULED_MS
    assert rules.lookup_list_code("OLDUSDT") is None
