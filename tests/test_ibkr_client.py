"""Unit tests for IBKR paper-account safety guard and LimitOrder construction."""

import asyncio
from unittest.mock import MagicMock

import pytest

from app.broker.ibkr_client import (
    IBKRClient,
    build_ib_limit_order,
    compute_order_quantity,
    normalize_ib_symbol,
)
from app.config import Settings
from app.models import OrderRequest


# --- Symbol Normalization Tests ---
def test_symbol_normalization() -> None:
    assert normalize_ib_symbol("nvda") == "NVDA"
    assert normalize_ib_symbol("BRK-B") == "BRK B"


# --- Share vs USD Order Sizing Tests ---
def test_compute_order_quantity() -> None:
    # Verify exact share passthrough and floor-division USD sizing.
    assert compute_order_quantity(10, "SHARES", 150.0) == 10
    assert compute_order_quantity(1000, "USD", 135.0) == 7

    # Reject USD amounts below 1 share and fractional share quantities.
    with pytest.raises(ValueError):
        compute_order_quantity(100, "USD", 150.0)
    with pytest.raises(ValueError):
        compute_order_quantity(1.5, "SHARES", 100.0)


# --- Outside RTH & Overnight Routing Tests ---
def test_build_order_outside_rth_and_overnight() -> None:
    # Case 1: Standard SMART routing with Outside RTH enabled.
    req_rth = OrderRequest(
        symbol="NVDA",
        action="BUY",
        limit_price=135.5,
        amount=5,
        amount_mode="SHARES",
        tif="GTC",
        outside_rth=True,
        overnight=False,
    )
    exch, order, qty, lmt, note = build_ib_limit_order(req_rth, server_version=190)
    assert exch == "SMART"
    assert qty == 5
    assert lmt == 135.5
    assert order.tif == "GTC"
    assert order.outsideRth is True
    assert note is None

    # Case 2: Pure OVERNIGHT routing coerces GTC -> DAY per IBKR venue rules.
    req_ovn = OrderRequest(
        symbol="AAPL",
        action="SELL",
        limit_price=230.0,
        amount=2,
        amount_mode="SHARES",
        tif="GTC",
        outside_rth=False,
        overnight=True,
    )
    exch2, order2, _, _, note2 = build_ib_limit_order(req_ovn, server_version=190)
    assert exch2 == "OVERNIGHT"
    assert order2.tif == "DAY"
    assert order2.outsideRth is False
    assert note2 is not None

    # Case 3: Combined Outside RTH + Overnight on gateway >= v189 keeps SMART + includeOvernight.
    req_both = OrderRequest(
        symbol="NVDA",
        action="BUY",
        limit_price=135.0,
        amount=3,
        amount_mode="SHARES",
        tif="DAY",
        outside_rth=True,
        overnight=True,
    )
    exch3, order3, _, _, note3 = build_ib_limit_order(req_both, server_version=190)
    assert exch3 == "SMART"
    assert order3.outsideRth is True
    assert getattr(order3, "includeOvernight", False) is True
    assert note3 is None


# --- Paper-Account Safeguard Test ---
def test_paper_account_guard_blocks_live_account() -> None:
    # Arrange: simulate a connected live account ("U...") with ib_paper_only=True.
    cfg = Settings(ib_paper_only=True)
    client = IBKRClient(cfg)
    client.ib = MagicMock()
    client.ib.isConnected.return_value = True
    client.ib.managedAccounts.return_value = ["U9999999"]  # Live account prefix

    req = OrderRequest(
        symbol="NVDA",
        action="BUY",
        limit_price=135.0,
        amount=1,
        amount_mode="SHARES",
    )

    # Assert: order placement raises PermissionError instead of hitting IBKR.
    with pytest.raises(PermissionError, match="Paper-only safeguard"):
        asyncio.run(client.place_limit_order(req))
