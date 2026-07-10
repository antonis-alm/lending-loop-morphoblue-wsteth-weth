from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import patch, sentinel


def _templates_stub() -> ModuleType:
    templates = ModuleType("almanak.framework.dashboard.templates")
    templates.get_morpho_blue_config = lambda **kwargs: kwargs
    templates.render_lending_dashboard = lambda *args, **kwargs: None
    return templates


def _import_dashboard_module():
    sys.modules.pop("dashboard.ui", None)
    with patch.dict(sys.modules, {"almanak.framework.dashboard.templates": _templates_stub()}):
        return importlib.import_module("dashboard.ui")


def test_dashboard_module_imports() -> None:
    module = _import_dashboard_module()
    assert hasattr(module, "render_custom_dashboard")


def test_render_custom_dashboard_uses_morpho_template_defaults() -> None:
    module = _import_dashboard_module()

    with (
        patch.object(module, "get_morpho_blue_config", return_value=sentinel.config) as get_config,
        patch.object(module, "render_lending_dashboard") as render,
    ):
        strategy_config: dict[str, str] = {}
        session_state: dict[str, str] = {}

        module.render_custom_dashboard(
            "deployment-1",
            strategy_config,
            api_client=None,
            session_state=session_state,
        )

    get_config.assert_called_once_with(
        collateral_token="wstETH",
        borrow_token="WETH",
        chain="ethereum",
    )
    render.assert_called_once_with("deployment-1", strategy_config, session_state, sentinel.config)


def test_render_custom_dashboard_uses_strategy_config_values() -> None:
    module = _import_dashboard_module()

    with patch.object(module, "get_morpho_blue_config", return_value=sentinel.config) as get_config:
        strategy_config = {
            "collateral_token": "cbETH",
            "borrow_token": "USDC",
            "chain": "base",
        }

        module.render_custom_dashboard("deployment-2", strategy_config, api_client=None, session_state={})

    get_config.assert_called_once_with(
        collateral_token="cbETH",
        borrow_token="USDC",
        chain="base",
    )


def test_dashboard_metadata_fields() -> None:
    metadata_path = Path(__file__).parent.parent / "dashboard" / "metadata.json"
    with metadata_path.open() as f:
        metadata = json.load(f)

    assert metadata["display_name"]
    assert metadata["description"]
    assert metadata["icon"]
