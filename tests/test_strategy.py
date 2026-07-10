from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from almanak.framework.teardown import TeardownMode

from strategy import LendingLoopMorphoBlueWstETHWETHStrategy


@pytest.fixture
def config() -> dict:
    with open(Path(__file__).parent.parent / "config.json") as f:
        return json.load(f)


@pytest.fixture
def strategy(config: dict) -> LendingLoopMorphoBlueWstETHWETHStrategy:
    return LendingLoopMorphoBlueWstETHWETHStrategy(
        config=config,
        chain="ethereum",
        wallet_address="0x" + "1" * 40,
    )


def _health(
    *,
    hf: str = "1.23",
    collateral_usd: str = "1000",
    debt_usd: str = "650",
    lltv: str = "0.86",
    max_borrow_usd: str = "700",
) -> SimpleNamespace:
    return SimpleNamespace(
        health_factor=Decimal(hf),
        collateral_value_usd=Decimal(collateral_usd),
        debt_value_usd=Decimal(debt_usd),
        lltv=Decimal(lltv),
        max_borrow_usd=Decimal(max_borrow_usd),
    )


def _market(
    *,
    health: SimpleNamespace,
    collateral_balance: str = "1.0",
    borrow_balance: str = "0.0",
    borrow_price: str = "2500",
) -> MagicMock:
    market = MagicMock()
    market.position_health.return_value = health
    market.price.return_value = Decimal(borrow_price)
    market.lending_rate.return_value = SimpleNamespace(apy_percent=Decimal("5.0"))

    def bal(token: str, chain: str | None = None):
        if token == "wstETH":
            return SimpleNamespace(balance=Decimal(collateral_balance), balance_usd=Decimal(collateral_balance) * Decimal("3000"))
        if token == "WETH":
            return SimpleNamespace(balance=Decimal(borrow_balance), balance_usd=Decimal(borrow_balance) * Decimal(borrow_price))
        raise ValueError(token)

    market.balance.side_effect = bal
    return market


def _intent_type(intent) -> str:
    return getattr(intent.intent_type, "value", str(intent.intent_type))


def test_bootstrap_supplies_all_wsteth(strategy: LendingLoopMorphoBlueWstETHWETHStrategy):
    m = _market(health=_health(collateral_usd="0", debt_usd="0"), collateral_balance="0.5")
    intent = strategy.decide(m)
    assert _intent_type(intent) == "SUPPLY"
    assert intent.amount == Decimal("0.50000000")


def test_bootstrap_blocks_if_wallet_has_borrow_asset(strategy: LendingLoopMorphoBlueWstETHWETHStrategy):
    m = _market(health=_health(collateral_usd="0", debt_usd="0"), collateral_balance="0.5", borrow_balance="0.01")
    intent = strategy.decide(m)
    assert _intent_type(intent) == "HOLD"
    assert "bootstrap blocked" in intent.reason


def test_hard_emergency_prioritizes_repay(strategy: LendingLoopMorphoBlueWstETHWETHStrategy):
    strategy.initial_supply_done = True
    m = _market(health=_health(hf="1.05"), borrow_balance="0.2")
    intent = strategy.decide(m)
    assert _intent_type(intent) == "REPAY"


def test_hard_emergency_holds_if_no_wallet_weth(strategy: LendingLoopMorphoBlueWstETHWETHStrategy):
    strategy.initial_supply_done = True
    m = _market(health=_health(hf="1.05"), borrow_balance="0")
    intent = strategy.decide(m)
    assert _intent_type(intent) == "HOLD"
    assert "hard emergency" in intent.reason


def test_emergency_mode_continues_until_resume(strategy: LendingLoopMorphoBlueWstETHWETHStrategy):
    strategy.initial_supply_done = True
    strategy.emergency_mode_active = True
    m = _market(health=_health(hf="1.18"), borrow_balance="0.15")
    intent = strategy.decide(m)
    assert _intent_type(intent) == "REPAY"


def test_emergency_mode_clears_when_resume_reached(strategy: LendingLoopMorphoBlueWstETHWETHStrategy):
    strategy.initial_supply_done = True
    strategy.emergency_mode_active = True
    m = _market(health=_health(hf="1.21"), borrow_balance="0")
    intent = strategy.decide(m)
    assert _intent_type(intent) == "HOLD"
    assert strategy.emergency_mode_active is False


def test_soft_emergency_repays_max_available(strategy: LendingLoopMorphoBlueWstETHWETHStrategy):
    strategy.initial_supply_done = True
    m = _market(health=_health(hf="1.11"), borrow_balance="0.05")
    intent = strategy.decide(m)
    assert _intent_type(intent) == "REPAY"


def test_below_lower_bound_repays_to_target(strategy: LendingLoopMorphoBlueWstETHWETHStrategy):
    strategy.initial_supply_done = True
    m = _market(health=_health(hf="1.14", collateral_usd="1000", debt_usd="700"), borrow_balance="0.3")
    intent = strategy.decide(m)
    assert _intent_type(intent) == "REPAY"
    assert intent.amount > Decimal("0")


def test_above_upper_bound_borrows_to_target(strategy: LendingLoopMorphoBlueWstETHWETHStrategy):
    strategy.initial_supply_done = True
    m = _market(health=_health(hf="1.4", collateral_usd="1000", debt_usd="500", max_borrow_usd="900"))
    intent = strategy.decide(m)
    assert _intent_type(intent) == "BORROW"
    assert intent.borrow_amount > Decimal("0")


def test_in_band_holds(strategy: LendingLoopMorphoBlueWstETHWETHStrategy):
    strategy.initial_supply_done = True
    m = _market(health=_health(hf="1.23"))
    intent = strategy.decide(m)
    assert _intent_type(intent) == "HOLD"


def test_data_unavailable_holds(strategy: LendingLoopMorphoBlueWstETHWETHStrategy):
    strategy.initial_supply_done = True
    m = MagicMock()
    m.position_health.side_effect = ValueError("health unavailable")
    intent = strategy.decide(m)
    assert _intent_type(intent) == "HOLD"


@pytest.mark.parametrize(
    "force_action,expected",
    [
        ("supply", "SUPPLY"),
        ("borrow", "BORROW"),
        ("repay", "REPAY"),
    ],
)
def test_force_actions(strategy: LendingLoopMorphoBlueWstETHWETHStrategy, force_action: str, expected: str):
    strategy.force_action = force_action
    m = _market(health=_health(hf="1.35"), borrow_balance="0.3")
    intent = strategy.decide(m)
    assert _intent_type(intent) == expected


def test_on_intent_executed_updates_counters(strategy: LendingLoopMorphoBlueWstETHWETHStrategy):
    borrow_intent = SimpleNamespace(intent_type=SimpleNamespace(value="BORROW"))
    repay_intent = SimpleNamespace(intent_type=SimpleNamespace(value="REPAY"))
    strategy.on_intent_executed(borrow_intent, True, None)
    strategy.on_intent_executed(repay_intent, True, None)
    assert strategy.borrow_operations_count == 1
    assert strategy.repay_operations_count == 1


def test_persistence_round_trip(config: dict):
    s1 = LendingLoopMorphoBlueWstETHWETHStrategy(config=config, chain="ethereum", wallet_address="0x" + "1" * 40)
    s1.initial_supply_done = True
    s1.emergency_mode_active = True
    s1.borrow_operations_count = 3
    state = s1.get_persistent_state()

    s2 = LendingLoopMorphoBlueWstETHWETHStrategy(config=config, chain="ethereum", wallet_address="0x" + "2" * 40)
    s2.load_persistent_state(state)
    assert s2.initial_supply_done is True
    assert s2.emergency_mode_active is True
    assert s2.borrow_operations_count == 3


def test_teardown_methods(strategy: LendingLoopMorphoBlueWstETHWETHStrategy):
    market = _market(health=_health(collateral_usd="1000", debt_usd="200"), borrow_balance="0.1")
    intents = strategy.generate_teardown_intents(mode=TeardownMode.SOFT, market=market)
    assert [
        _intent_type(i) for i in intents
    ] == ["REPAY", "WITHDRAW"]

    summary_market = _market(health=_health(collateral_usd="1000", debt_usd="200"), borrow_balance="0.1")
    strategy.create_market_snapshot = lambda: summary_market
    summary = strategy.get_open_positions()
    assert len(summary.positions) == 2
