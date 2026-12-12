"""Tests of dashboard.py: the UI plugin declared to the Versatile Thermostat dashboard and the data it reads."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pytest_homeassistant.common import MockConfigEntry
from test_manager import _build_manager, _make_hass
from vtherm_api.vtherm_api import VThermAPI

from custom_components.vtherm_mpc_fan.const import CONF_TARGET_VTHERM, DOMAIN
from custom_components.vtherm_mpc_fan.dashboard import (
    DASHBOARD_VERSION,
    UI_MODULE,
    UI_PLUGIN_ID,
    WWW_DIR,
    dashboard_snapshot,
    register_ui_plugin,
    unregister_ui_plugin,
    websocket_dashboard,
)
from custom_components.vtherm_mpc_fan.manager import MpcFanFeatureManager
from custom_components.vtherm_mpc_fan.registry import add_entities_registry, managers


def test_the_ui_module_is_shipped() -> None:
    """The module the declaration points at exists in the integration."""
    assert (WWW_DIR / UI_MODULE).is_file()


def test_register_ui_plugin_declares_the_module_again() -> None:
    """The plugin is withdrawn then declared, so an update replaces the module address."""
    api = MagicMock()

    register_ui_plugin(api, "1.2.3")

    api.unregister_ui_plugin.assert_called_once_with(UI_PLUGIN_ID)
    api.register_ui_plugin.assert_called_once_with(UI_PLUGIN_ID, f"/{DOMAIN}_static/{UI_MODULE}?v=1.2.3", DASHBOARD_VERSION, requires=["core"])


def test_an_api_without_ui_plugins_is_left_alone() -> None:
    """vtherm_api 0.7.0 (the supported floor) has no UI plugins: nothing is called and nothing raises."""
    api = MagicMock(spec=["register_feature_manager", "unregister_feature_manager"])

    register_ui_plugin(api, "1.2.3")
    unregister_ui_plugin(api)


def test_a_refused_declaration_does_not_break_the_setup() -> None:
    """A declaration the API refuses is logged; the fan control must still start."""
    api = MagicMock()
    api.register_ui_plugin.side_effect = ValueError("bad constraint")

    register_ui_plugin(api, "1.2.3")


async def _manager_with_entities():
    """Build a manager whose sensor and number entities exist, as ensure_entities() creates them."""
    hass = _make_hass()
    add_entities_registry(hass)["vtherm-uid"] = {"sensor": MagicMock(), "number": MagicMock(), "entry_id": "entry-1"}
    manager = await _build_manager(hass=hass)
    MpcFanFeatureManager.ensure_entities(manager)
    return manager


async def test_the_snapshot_lists_the_ladder_and_the_entities() -> None:
    """The profiles come in ladder order per HVAC mode, and the sensors under their object keys."""
    manager = await _manager_with_entities()

    snapshot = dashboard_snapshot(manager)

    order = manager.fan_modes
    assert snapshot["fan_mode_order"] == order
    cool = [profile for profile in snapshot["profiles"] if profile["hvac_mode"] == "cool"]
    assert [profile["fan_mode"] for profile in cool] == order
    assert {"slope", "value_source", "measured_minutes", "partial"} <= set(cool[0])
    assert snapshot["entities"]["fan_mode"] == "sensor.vtherm_mpc_fan_living_room_fan_mode"
    assert "mpc_predicted_temperature_30_min" in snapshot["entities"]
    assert set(snapshot["dead_time"]) == {"heat", "cool"}


async def test_the_websocket_answers_for_a_driven_climate_only() -> None:
    """The command finds the manager by its VTherm's climate entity, and says so when none drives it."""
    manager = await _manager_with_entities()
    managers(manager.hass)["vtherm-uid"] = manager
    connection = MagicMock()

    websocket_dashboard(manager.hass, connection, {"id": 1, "entity_id": "climate.living_room"})
    websocket_dashboard(manager.hass, connection, {"id": 2, "entity_id": "climate.kitchen"})

    connection.send_result.assert_called_once()
    assert connection.send_result.call_args.args[0] == 1
    assert connection.send_error.call_args.args[0] == 2


async def test_setup_declares_the_ui_plugin(integration) -> None:
    """Setting the integration up declares the plugin, when the installed vtherm_api knows UI plugins."""
    hass = integration
    api = VThermAPI.get_vtherm_api(hass)
    if not hasattr(api, "get_ui_plugins"):
        pytest.skip("this vtherm_api has no UI plugins")
    plugin = MockConfigEntry(domain=DOMAIN, unique_id=f"{DOMAIN}-vtherm-a", data={CONF_TARGET_VTHERM: "vtherm-a"})
    plugin.add_to_hass(hass)
    # VTherm itself is not installed: the reload of its entry is only recorded.
    with patch.object(hass.config_entries, "async_reload", AsyncMock(return_value=True)):
        assert await hass.config_entries.async_setup(plugin.entry_id)
        await hass.async_block_till_done()

    assert UI_PLUGIN_ID in [item.id for item in api.get_ui_plugins()]
