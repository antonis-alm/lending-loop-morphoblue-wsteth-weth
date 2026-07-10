"""Lending-Loop-MorphoBlue-wstETH-WETH strategy.

HF-band lending manager for a single Morpho Blue market (wstETH collateral,
WETH debt). Runtime operations are limited to SUPPLY, BORROW, REPAY, HOLD.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Any

from almanak.framework.intents import Intent
from almanak.framework.market import (
    AmbiguousChainError,
    ChainNotConfiguredError,
    HealthUnavailableError,
    MarketSnapshot,
    PriceUnavailableError,
)
from almanak.framework.strategies import IntentStrategy, almanak_strategy
from almanak.framework.teardown import (
    PositionInfo,
    PositionType,
    TeardownMode,
    TeardownPositionSummary,
)


@dataclass(frozen=True)
class HFPosture:
    lower: Decimal
    target: Decimal
    upper: Decimal
    soft: Decimal
    hard: Decimal
    resume: Decimal


@almanak_strategy(
    name="lending_loop_morpho_blue_wst_e_t_h_w_e_t_h",
    description="Morpho Blue health-factor band manager for wstETH/WETH",
    version="1.0.0",
    author="Generated",
    tags=["generated", "morpho_blue", "lending"],
    supported_chains=["ethereum"],
    supported_protocols=["morpho_blue"],
    intent_types=["SUPPLY", "BORROW", "REPAY", "WITHDRAW", "HOLD"],
    default_chain="ethereum",
    quote_asset="USD",
)
class LendingLoopMorphoBlueWstETHWETHStrategy(IntentStrategy):
    """Single-market Morpho Blue HF-band strategy."""

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)

        def cfg(key: str, default: Any) -> Any:
            if isinstance(self.config, dict):
                return self.config.get(key, default)
            return getattr(self.config, key, default)

        self.config_chain = str(cfg("chain", "ethereum"))
        self.lending_protocol = str(cfg("lending_protocol", "morpho_blue"))
        self.market_id = str(cfg("market_id", "")).strip()
        self.collateral_token = str(cfg("collateral_token", "wstETH"))
        self.borrow_token = str(cfg("borrow_token", "WETH"))

        self.require_wallet_only_collateral_asset_at_start = bool(
            cfg("require_wallet_only_collateral_asset_at_start", True)
        )
        self.initial_supply_pct = Decimal(
            str(cfg("initial_supply_pct_of_available_collateral", "1.0"))
        )
        self.start_borrow_token_dust = Decimal(str(cfg("start_borrow_token_dust", "0.001")))
        self.min_supply_amount = Decimal(str(cfg("min_supply_amount", "0.001")))
        self.min_borrow_amount = Decimal(str(cfg("min_borrow_amount", "0.0001")))
        self.min_repay_amount = Decimal(str(cfg("min_repay_amount", "0.0001")))

        hf_cfg = cfg("health_factor", {}) or {}
        self.hf = HFPosture(
            lower=Decimal(str(hf_cfg.get("lower_bound", "1.15"))),
            target=Decimal(str(hf_cfg.get("target", "1.23"))),
            upper=Decimal(str(hf_cfg.get("upper_bound", "1.32"))),
            soft=Decimal(str(hf_cfg.get("emergency_soft_stop", "1.12"))),
            hard=Decimal(str(hf_cfg.get("emergency_hard_mode", "1.08"))),
            resume=Decimal(str(hf_cfg.get("resume_threshold", "1.20"))),
        )

        self.prevent_borrow_below_target = bool(cfg("prevent_borrow_below_target", True))
        self.prevent_over_repay_above_target = bool(cfg("prevent_over_repay_above_target", True))

        emergency_cfg = cfg("emergency_mode", {}) or {}
        self.suspend_new_borrowing = bool(emergency_cfg.get("suspend_new_borrowing", True))
        self.prioritize_repay = bool(emergency_cfg.get("prioritize_repay", True))
        self.repay_max_available_on_soft = bool(
            emergency_cfg.get("repay_max_available_borrow_asset_when_hf_below_soft_stop", True)
        )
        self.continue_repay_until_resume = bool(
            emergency_cfg.get(
                "continue_repay_until_hf_above_resume_threshold_when_hf_below_hard_mode", True
            )
        )

        self.force_action = str(cfg("force_action", "") or "").strip().lower()

        self.initial_supply_done = bool(cfg("initial_supply_done", False))
        self.emergency_mode_active = bool(cfg("emergency_mode_active", False))
        self.last_health_factor = Decimal("0")
        self.last_collateral_value_usd = Decimal("0")
        self.last_debt_value_usd = Decimal("0")

        self.borrow_operations_count = int(cfg("borrow_operations_count", 0))
        self.repay_operations_count = int(cfg("repay_operations_count", 0))
        self.cumulative_borrowing_costs_usd = Decimal(str(cfg("cumulative_borrowing_costs_usd", "0")))
        self.last_cost_timestamp = datetime.now(UTC)

        if not self.market_id:
            raise ValueError("config.market_id is required for morpho_blue")
        if self.initial_supply_pct <= Decimal("0") or self.initial_supply_pct > Decimal("1"):
            raise ValueError("initial_supply_pct_of_available_collateral must be in (0, 1]")
        if not (self.hf.hard < self.hf.soft < self.hf.lower < self.hf.target < self.hf.upper):
            raise ValueError("health_factor thresholds must satisfy hard < soft < lower < target < upper")

    def _position_health(self, market: MarketSnapshot) -> Any:
        try:
            collateral_price = Decimal(str(market.price(self.collateral_token, chain=self.chain)))
            debt_price = Decimal(str(market.price(self.borrow_token, chain=self.chain)))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise PriceUnavailableError(f"price unavailable for {self.collateral_token}/{self.borrow_token}") from exc

        return market.position_health(
            protocol=self.lending_protocol,
            market_id=self.market_id,
            collateral_price_usd=collateral_price,
            debt_price_usd=debt_price,
        )

    def _update_costs(self, market: MarketSnapshot) -> None:
        now = datetime.now(UTC)
        elapsed_seconds = Decimal(str((now - self.last_cost_timestamp).total_seconds()))
        self.last_cost_timestamp = now
        if elapsed_seconds <= 0 or self.last_debt_value_usd <= 0:
            return
        rate = market.lending_rate(self.lending_protocol, self.borrow_token, "borrow", chain=self.chain)
        apy = Decimal(str(getattr(rate, "apy_percent", Decimal("0")))) / Decimal("100")
        accrued = self.last_debt_value_usd * apy * (elapsed_seconds / Decimal("31536000"))
        if accrued > 0:
            self.cumulative_borrowing_costs_usd += accrued

    def _borrow_delta_to_target(self, collateral_usd: Decimal, debt_usd: Decimal, lltv: Decimal) -> Decimal:
        desired_debt = (collateral_usd * lltv) / self.hf.target
        delta = desired_debt - debt_usd
        return delta if delta > 0 else Decimal("0")

    def _repay_delta_to_target(self, collateral_usd: Decimal, debt_usd: Decimal, lltv: Decimal) -> Decimal:
        desired_debt = (collateral_usd * lltv) / self.hf.target
        delta = debt_usd - desired_debt
        return delta if delta > 0 else Decimal("0")

    def _to_borrow_token(self, amount_usd: Decimal, borrow_price_usd: Decimal) -> Decimal:
        if borrow_price_usd <= 0:
            return Decimal("0")
        return (amount_usd / borrow_price_usd).quantize(Decimal("0.00000001"), rounding=ROUND_DOWN)

    def _forced_intent(self, market: MarketSnapshot) -> Intent:
        if self.force_action == "supply":
            wallet_collateral = market.balance(self.collateral_token, chain=self.chain).balance
            amount = (wallet_collateral * self.initial_supply_pct).quantize(
                Decimal("0.00000001"), rounding=ROUND_DOWN
            )
            if amount < self.min_supply_amount:
                return Intent.hold(reason="force supply below minimum")
            return Intent.supply(
                protocol=self.lending_protocol,
                token=self.collateral_token,
                amount=amount,
                use_as_collateral=True,
                market_id=self.market_id,
                chain=self.chain,
            )

        if self.force_action == "borrow":
            health = self._position_health(market)
            borrow_price = Decimal(str(market.price(self.borrow_token, chain=self.chain)))
            delta_usd = self._borrow_delta_to_target(
                collateral_usd=Decimal(str(health.collateral_value_usd)),
                debt_usd=Decimal(str(health.debt_value_usd)),
                lltv=Decimal(str(health.lltv)),
            )
            amount = self._to_borrow_token(delta_usd, borrow_price)
            if amount < self.min_borrow_amount:
                return Intent.hold(reason="force borrow below minimum")
            return Intent.borrow(
                protocol=self.lending_protocol,
                collateral_token=self.collateral_token,
                collateral_amount=Decimal("0"),
                borrow_token=self.borrow_token,
                borrow_amount=amount,
                market_id=self.market_id,
                chain=self.chain,
            )

        if self.force_action == "repay":
            health = self._position_health(market)
            borrow_price = Decimal(str(market.price(self.borrow_token, chain=self.chain)))
            wallet_borrow = market.balance(self.borrow_token, chain=self.chain).balance
            debt_tokens = self._to_borrow_token(Decimal(str(health.debt_value_usd)), borrow_price)
            repay_amount = min(wallet_borrow, debt_tokens)
            if repay_amount < self.min_repay_amount:
                return Intent.hold(reason="force repay below minimum or no wallet WETH")
            return Intent.repay(
                protocol=self.lending_protocol,
                token=self.borrow_token,
                amount=repay_amount,
                repay_full=False,
                market_id=self.market_id,
                chain=self.chain,
            )

        return Intent.hold(reason=f"Unsupported force_action: {self.force_action}")

    def decide(self, market: MarketSnapshot) -> Intent | None:
        if self.chain != self.config_chain:
            return Intent.hold(
                reason=f"config chain {self.config_chain} does not match runtime chain {self.chain}"
            )

        if self.force_action:
            return self._forced_intent(market)

        try:
            health = self._position_health(market)
            borrow_price = Decimal(str(market.price(self.borrow_token, chain=self.chain)))
        except (
            HealthUnavailableError,
            PriceUnavailableError,
            AmbiguousChainError,
            ChainNotConfiguredError,
            ValueError,
            KeyError,
        ) as exc:
            return Intent.hold(reason=f"data unavailable: {exc}")

        if borrow_price <= 0:
            return Intent.hold(reason="data unavailable: non-positive borrow token price")

        hf = Decimal(str(health.health_factor))
        collateral_usd = Decimal(str(health.collateral_value_usd))
        debt_usd = Decimal(str(health.debt_value_usd))
        lltv = Decimal(str(health.lltv))

        self.last_health_factor = hf
        self.last_collateral_value_usd = collateral_usd
        self.last_debt_value_usd = debt_usd
        self._update_costs(market)

        if not self.initial_supply_done and collateral_usd > 0:
            self.initial_supply_done = True

        if not self.initial_supply_done:
            wallet_collateral = market.balance(self.collateral_token, chain=self.chain).balance
            wallet_borrow = market.balance(self.borrow_token, chain=self.chain).balance
            if (
                self.require_wallet_only_collateral_asset_at_start
                and wallet_borrow > self.start_borrow_token_dust
            ):
                return Intent.hold(
                    reason=(
                        f"bootstrap blocked: wallet has {self.borrow_token} balance "
                        f"{wallet_borrow} above dust {self.start_borrow_token_dust}"
                    )
                )
            supply_amount = (wallet_collateral * self.initial_supply_pct).quantize(
                Decimal("0.00000001"), rounding=ROUND_DOWN
            )
            if supply_amount < self.min_supply_amount:
                return Intent.hold(reason=f"bootstrap supply below minimum {self.min_supply_amount}")
            return Intent.supply(
                protocol=self.lending_protocol,
                token=self.collateral_token,
                amount=supply_amount,
                use_as_collateral=True,
                market_id=self.market_id,
                chain=self.chain,
            )

        wallet_borrow_balance = market.balance(self.borrow_token, chain=self.chain).balance

        if hf < self.hf.hard:
            self.emergency_mode_active = True
            if self.prioritize_repay and wallet_borrow_balance >= self.min_repay_amount:
                repay_amount = min(
                    wallet_borrow_balance,
                    self._to_borrow_token(debt_usd, borrow_price),
                )
                if repay_amount >= self.min_repay_amount:
                    return Intent.repay(
                        protocol=self.lending_protocol,
                        token=self.borrow_token,
                        amount=repay_amount,
                        repay_full=False,
                        market_id=self.market_id,
                        chain=self.chain,
                    )
            return Intent.hold(reason="hard emergency: no repayable wallet WETH")

        if self.emergency_mode_active and self.continue_repay_until_resume and hf < self.hf.resume:
            if wallet_borrow_balance >= self.min_repay_amount:
                repay_amount = min(wallet_borrow_balance, self._to_borrow_token(debt_usd, borrow_price))
                if repay_amount >= self.min_repay_amount:
                    return Intent.repay(
                        protocol=self.lending_protocol,
                        token=self.borrow_token,
                        amount=repay_amount,
                        repay_full=False,
                        market_id=self.market_id,
                        chain=self.chain,
                    )
            return Intent.hold(reason="emergency mode active: waiting for wallet WETH to repay")

        if self.emergency_mode_active and hf >= self.hf.resume:
            self.emergency_mode_active = False

        if hf < self.hf.soft:
            if self.repay_max_available_on_soft and wallet_borrow_balance >= self.min_repay_amount:
                repay_amount = min(wallet_borrow_balance, self._to_borrow_token(debt_usd, borrow_price))
                if repay_amount >= self.min_repay_amount:
                    return Intent.repay(
                        protocol=self.lending_protocol,
                        token=self.borrow_token,
                        amount=repay_amount,
                        repay_full=False,
                        market_id=self.market_id,
                        chain=self.chain,
                    )
            return Intent.hold(reason="soft emergency: no repayable wallet WETH")

        if hf < self.hf.lower:
            delta_usd = self._repay_delta_to_target(collateral_usd, debt_usd, lltv)
            repay_amount = self._to_borrow_token(delta_usd, borrow_price)
            if self.prevent_over_repay_above_target:
                repay_amount = min(repay_amount, self._to_borrow_token(debt_usd, borrow_price))
            repay_amount = min(repay_amount, wallet_borrow_balance)
            if repay_amount >= self.min_repay_amount:
                return Intent.repay(
                    protocol=self.lending_protocol,
                    token=self.borrow_token,
                    amount=repay_amount,
                    repay_full=False,
                    market_id=self.market_id,
                    chain=self.chain,
                )
            return Intent.hold(reason="hf below lower bound but no wallet WETH available to repay")

        if hf > self.hf.upper:
            if self.suspend_new_borrowing and hf < self.hf.resume and self.emergency_mode_active:
                return Intent.hold(reason="borrowing suspended during emergency recovery")

            delta_usd = self._borrow_delta_to_target(collateral_usd, debt_usd, lltv)
            max_additional_usd = max(Decimal("0"), Decimal(str(health.max_borrow_usd)) - debt_usd)
            borrow_usd = min(delta_usd, max_additional_usd)
            borrow_amount = self._to_borrow_token(borrow_usd, borrow_price)

            if self.prevent_borrow_below_target and borrow_amount > 0:
                projected_debt = debt_usd + (borrow_amount * borrow_price)
                projected_hf = (collateral_usd * lltv) / projected_debt if projected_debt > 0 else Decimal("999")
                if projected_hf < self.hf.target:
                    return Intent.hold(reason=f"borrow guard: projected HF {projected_hf} below target {self.hf.target}")

            if borrow_amount >= self.min_borrow_amount:
                return Intent.borrow(
                    protocol=self.lending_protocol,
                    collateral_token=self.collateral_token,
                    collateral_amount=Decimal("0"),
                    borrow_token=self.borrow_token,
                    borrow_amount=borrow_amount,
                    market_id=self.market_id,
                    chain=self.chain,
                )
            return Intent.hold(reason="hf above upper bound but borrow amount below minimum")

        return Intent.hold(reason="HF within configured band")

    def on_intent_executed(self, intent: Intent, success: bool, result: Any) -> None:
        if not success:
            return
        intent_type = getattr(intent.intent_type, "value", str(intent.intent_type))
        if intent_type == "SUPPLY":
            self.initial_supply_done = True
        elif intent_type == "BORROW":
            self.borrow_operations_count += 1
        elif intent_type == "REPAY":
            self.repay_operations_count += 1

    def get_status(self) -> dict[str, Any]:
        borrow_utilization = Decimal("0")
        if self.last_collateral_value_usd > 0:
            borrow_utilization = self.last_debt_value_usd / self.last_collateral_value_usd
        return {
            "strategy": self.STRATEGY_NAME,
            "chain": self.chain,
            "market_id": self.market_id,
            "collateral_token": self.collateral_token,
            "borrow_token": self.borrow_token,
            "health_factor": str(self.last_health_factor),
            "health_factor_bounds": {
                "lower": str(self.hf.lower),
                "target": str(self.hf.target),
                "upper": str(self.hf.upper),
                "soft": str(self.hf.soft),
                "hard": str(self.hf.hard),
                "resume": str(self.hf.resume),
            },
            "wstETH_supplied_usd": str(self.last_collateral_value_usd),
            "WETH_borrowed_usd": str(self.last_debt_value_usd),
            "borrow_utilization": str(borrow_utilization),
            "cumulative_borrowing_costs_usd": str(self.cumulative_borrowing_costs_usd),
            "borrow_operations_count": self.borrow_operations_count,
            "repay_operations_count": self.repay_operations_count,
            "net_position_value_usd": str(self.last_collateral_value_usd - self.last_debt_value_usd),
            "emergency_mode_active": self.emergency_mode_active,
            "initial_supply_done": self.initial_supply_done,
        }

    def get_persistent_state(self) -> dict[str, Any]:
        return {
            "initial_supply_done": self.initial_supply_done,
            "emergency_mode_active": self.emergency_mode_active,
            "last_health_factor": str(self.last_health_factor),
            "last_collateral_value_usd": str(self.last_collateral_value_usd),
            "last_debt_value_usd": str(self.last_debt_value_usd),
            "borrow_operations_count": self.borrow_operations_count,
            "repay_operations_count": self.repay_operations_count,
            "cumulative_borrowing_costs_usd": str(self.cumulative_borrowing_costs_usd),
            "last_cost_timestamp": self.last_cost_timestamp.isoformat(),
        }

    def load_persistent_state(self, state: dict[str, Any] | None) -> None:
        if not state:
            return
        self.initial_supply_done = bool(state.get("initial_supply_done", self.initial_supply_done))
        self.emergency_mode_active = bool(state.get("emergency_mode_active", self.emergency_mode_active))
        self.last_health_factor = Decimal(str(state.get("last_health_factor", self.last_health_factor)))
        self.last_collateral_value_usd = Decimal(
            str(state.get("last_collateral_value_usd", self.last_collateral_value_usd))
        )
        self.last_debt_value_usd = Decimal(str(state.get("last_debt_value_usd", self.last_debt_value_usd)))
        self.borrow_operations_count = int(
            state.get("borrow_operations_count", self.borrow_operations_count)
        )
        self.repay_operations_count = int(state.get("repay_operations_count", self.repay_operations_count))
        self.cumulative_borrowing_costs_usd = Decimal(
            str(state.get("cumulative_borrowing_costs_usd", self.cumulative_borrowing_costs_usd))
        )
        ts = state.get("last_cost_timestamp")
        if ts:
            self.last_cost_timestamp = datetime.fromisoformat(str(ts))

    def get_open_positions(self) -> TeardownPositionSummary:
        market = self.create_market_snapshot()
        health = self._position_health(market)
        collateral_usd = Decimal(str(health.collateral_value_usd))
        debt_usd = Decimal(str(health.debt_value_usd))

        positions: list[PositionInfo] = []
        if debt_usd > 0:
            positions.append(
                PositionInfo(
                    position_type=PositionType.BORROW,
                    position_id=f"{self.STRATEGY_NAME}-borrow",
                    chain=self.chain,
                    protocol=self.lending_protocol,
                    value_usd=debt_usd,
                    health_factor=Decimal(str(health.health_factor)),
                    details={"token": self.borrow_token, "market_id": self.market_id},
                )
            )
        if collateral_usd > 0:
            positions.append(
                PositionInfo(
                    position_type=PositionType.SUPPLY,
                    position_id=f"{self.STRATEGY_NAME}-supply",
                    chain=self.chain,
                    protocol=self.lending_protocol,
                    value_usd=collateral_usd,
                    details={"token": self.collateral_token, "market_id": self.market_id},
                )
            )

        return TeardownPositionSummary(
            deployment_id=getattr(self, "deployment_id", self.STRATEGY_NAME),
            timestamp=datetime.now(UTC),
            positions=positions,
        )

    def generate_teardown_intents(self, mode: TeardownMode, market: MarketSnapshot | None = None) -> list[Intent]:
        snapshot = market if market is not None else self.create_market_snapshot()
        health = self._position_health(snapshot)
        collateral_usd = Decimal(str(health.collateral_value_usd))
        debt_usd = Decimal(str(health.debt_value_usd))

        intents: list[Intent] = []
        if debt_usd > 0:
            intents.append(
                Intent.repay(
                    protocol=self.lending_protocol,
                    token=self.borrow_token,
                    repay_full=True,
                    market_id=self.market_id,
                    chain=self.chain,
                )
            )
        if collateral_usd > 0:
            intents.append(
                Intent.withdraw(
                    protocol=self.lending_protocol,
                    token=self.collateral_token,
                    amount=Decimal("0"),
                    withdraw_all=True,
                    is_collateral=True,
                    market_id=self.market_id,
                    chain=self.chain,
                )
            )
        return intents


if __name__ == "__main__":
    print(LendingLoopMorphoBlueWstETHWETHStrategy.STRATEGY_NAME)
