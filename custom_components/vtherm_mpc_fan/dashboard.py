"""Versatile Thermostat dashboard support: a UI plugin and the data it reads.

The dashboard (https://github.com/bontiv/vtherm_dashboard) loads the UI plugins
that integrations declare through ``vtherm_api.register_ui_plugin``. This module
serves the plugin's module (``www/``), declares it, and answers the one
websocket command the widget needs for what Home Assistant does not already
publish as states: the learned profile ladder and the actual entity ids of this
plugin's sensors.

Nothing here is required: without the dashboard the declaration is never read,
and ``register_ui_plugin`` is only called when the installed ``vtherm_api``
offers it (it is newer than the supported 0.7.0 floor).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN, PROFILE_HVAC_MODES
from .log import get_logger
from .registry import domain_data, entity_bucket, managers

_LOGGER = get_logger(__name__)

UI_PLUGIN_ID = DOMAIN
STATIC_URL = f"/{DOMAIN}_static"
WWW_DIR = Path(__file__).parent / "www"
UI_MODULE = "vtherm-mpc-fan-dashboard.js"
# The dashboard checks this before it downloads the module.
DASHBOARD_VERSION = ">=0.4,<1.0"
WS_TYPE_DASHBOARD = f"{DOMAIN}/dashboard"
# Prefixed "dashboard_": async_unload_entry counts the domain_data keys that are
# not infrastructure to know whether a config entry is still loaded.
DATA_DASHBOARD_SETUP = "dashboard_setup"


async def async_setup_dashboard(hass: HomeAssistant) -> None:
    """Serve the UI module and register the websocket command, once per Home Assistant run.

    Neither can be registered twice, and both outlive the config entries: a
    static path or a websocket command cannot be removed again.
    """
    data = domain_data(hass)
    if data.get(DATA_DASHBOARD_SETUP):
        return
    data[DATA_DASHBOARD_SETUP] = True
    websocket_api.async_register_command(hass, websocket_dashboard)
    http = getattr(hass, "http", None)
    if http is None:
        return
    # Imported here: the http component is only an after-dependency.
    from homeassistant.components.http import StaticPathConfig  # pylint: disable=import-outside-toplevel

    await http.async_register_static_paths([StaticPathConfig(STATIC_URL, str(WWW_DIR), cache_headers=False)])


def register_ui_plugin(api: Any, version: str) -> None:
    """Declare the UI plugin to the dashboard, when this vtherm_api can.

    Unregistered first, so that an update declares the new module address
    (the version in the query string makes the browser load the new file).
    """
    register = getattr(api, "register_ui_plugin", None)
    if register is None:
        _LOGGER.debug("vtherm_api has no register_ui_plugin; the dashboard widget is not offered")
        return
    unregister_ui_plugin(api)
    try:
        register(UI_PLUGIN_ID, f"{STATIC_URL}/{UI_MODULE}?v={version}", DASHBOARD_VERSION, requires=["core"])
    except ValueError as err:
        _LOGGER.warning("The dashboard refused the MPC Fan UI plugin: %s", err)


def unregister_ui_plugin(api: Any) -> None:
    """Withdraw the UI plugin, when this vtherm_api knows UI plugins."""
    unregister = getattr(api, "unregister_ui_plugin", None)
    if unregister is not None:
        unregister(UI_PLUGIN_ID)


def dashboard_snapshot(manager) -> dict[str, Any]:
    """Return what the widget shows that is not already a Home Assistant state.

    The profiles are read from the effective-slope number entities, so the
    widget shows exactly what those entities say (value and ``value_source``).
    """
    hass = manager.hass
    bucket = entity_bucket(hass, manager.vtherm_unique_id)
    learning = manager.learning
    order = list(manager.fan_modes or [])
    profiles = []
    if manager.mpc is not None:
        for (hvac_mode, fan_mode), entity in bucket["profiles"].items():
            if fan_mode not in order:
                continue
            profiles.append({**entity.extra_state_attributes, "slope": entity.native_value})
        profiles.sort(key=lambda item: (item["hvac_mode"], order.index(item["fan_mode"])))
    return {
        "fan_mode_order": order,
        "learning": {
            "progress": round(learning.get_progress(), 1),
            "samples": learning.slope_sample_count(),
            "ready": learning.is_ready(),
        },
        "dead_time": {
            hvac_mode: {
                "minutes": round(learning.get_dead_time(hvac_mode), 1),
                "events": learning.response_event_count(hvac_mode),
            }
            for hvac_mode in PROFILE_HVAC_MODES
        },
        "profiles": profiles,
        "entities": {key: entity.entity_id for key, entity in bucket["sensors"].items()},
    }


@websocket_api.websocket_command({vol.Required("type"): WS_TYPE_DASHBOARD, vol.Required("entity_id"): str})
@callback
def websocket_dashboard(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Answer the widget of one VTherm, named by its climate entity."""
    manager = next((item for item in managers(hass).values() if item.vtherm.entity_id == msg["entity_id"]), None)
    if manager is None:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, f"No MPC Fan controller drives {msg['entity_id']}")
        return
    connection.send_result(msg["id"], dashboard_snapshot(manager))
