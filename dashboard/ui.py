"""Lending Loop Morpho Blue wstETH/WETH dashboard."""

from __future__ import annotations

from typing import Any

from almanak.framework.dashboard.templates import (
    get_morpho_blue_config,
    render_lending_dashboard,
)


def render_custom_dashboard(
    deployment_id: str,
    strategy_config: dict[str, Any],
    api_client: Any,
    session_state: dict[str, Any],
) -> None:
    config = get_morpho_blue_config(
        collateral_token=str(strategy_config.get("collateral_token", "wstETH")),
        borrow_token=str(strategy_config.get("borrow_token", "WETH")),
        chain=str(strategy_config.get("chain", "ethereum")),
    )

    render_lending_dashboard(deployment_id, strategy_config, session_state, config)
