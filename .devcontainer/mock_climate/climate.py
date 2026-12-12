"""Dev-only: the bench's fake air conditioner, ``climate.mock_ac``.

A climate entity whose whole state lives in helpers that the bench's thermal
model reads and writes (see ``configuration.yaml``): the room temperature
sensor, the setpoint ``input_number``, and the HVAC and fan mode
``input_select``s. Commands are written to those helpers, and the entity follows
them, so dragging a helper in the UI is the same as the unit changing on its own.

It replaces the third-party ``climate_template`` component, which relied on
template internals that Home Assistant 2026 removed. Like it, it publishes no
``hvac_action``: the bench reproduces a unit that does not report one.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.components.climate import PLATFORM_SCHEMA, ClimateEntity, ClimateEntityFeature, HVACMode
from homeassistant.const import ATTR_TEMPERATURE, CONF_NAME, CONF_UNIQUE_ID, UnitOfTemperature
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType

CONF_TEMPERATURE_SENSOR = "temperature_sensor"
CONF_SETPOINT_ENTITY = "setpoint_entity"
CONF_HVAC_MODE_ENTITY = "hvac_mode_entity"
CONF_FAN_MODE_ENTITY = "fan_mode_entity"
CONF_MIN_TEMP = "min_temp"
CONF_MAX_TEMP = "max_temp"
CONF_TEMP_STEP = "temp_step"

PLATFORM_SCHEMA = PLATFORM_SCHEMA.extend(
    {
        vol.Optional(CONF_NAME, default="Mock AC"): cv.string,
        vol.Optional(CONF_UNIQUE_ID): cv.string,
        vol.Required(CONF_TEMPERATURE_SENSOR): cv.entity_id,
        vol.Required(CONF_SETPOINT_ENTITY): cv.entity_id,
        vol.Required(CONF_HVAC_MODE_ENTITY): cv.entity_id,
        vol.Required(CONF_FAN_MODE_ENTITY): cv.entity_id,
        vol.Optional(CONF_MIN_TEMP, default=16.0): vol.Coerce(float),
        vol.Optional(CONF_MAX_TEMP, default=30.0): vol.Coerce(float),
        vol.Optional(CONF_TEMP_STEP, default=0.1): vol.Coerce(float),
    }
)

# The entity id the bench's VTherm is bound to, formerly owned by climate_template.
LEGACY_PLATFORM = "climate_template"


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Set up the mock AC from YAML."""
    del discovery_info
    # The climate_template entity left behind in the registry still claims
    # climate.mock_ac; without this the mock would come up as climate.mock_ac_2
    # and the VTherm would lose its underlying.
    registry = er.async_get(hass)
    for entry in list(registry.entities.values()):
        if entry.platform == LEGACY_PLATFORM and entry.domain == "climate":
            registry.async_remove(entry.entity_id)
    async_add_entities([MockClimate(config)])


class MockClimate(ClimateEntity):
    """A climate entity mirrored on the bench's helpers."""

    _attr_should_poll = False
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_precision = 0.1
    _attr_supported_features = ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.FAN_MODE | ClimateEntityFeature.TURN_ON | ClimateEntityFeature.TURN_OFF

    def __init__(self, config: ConfigType) -> None:
        """Read the helpers the entity mirrors."""
        self._attr_name = config[CONF_NAME]
        self._attr_unique_id = config.get(CONF_UNIQUE_ID)
        self._sensor = config[CONF_TEMPERATURE_SENSOR]
        self._setpoint = config[CONF_SETPOINT_ENTITY]
        self._hvac_select = config[CONF_HVAC_MODE_ENTITY]
        self._fan_select = config[CONF_FAN_MODE_ENTITY]
        self._attr_min_temp = config[CONF_MIN_TEMP]
        self._attr_max_temp = config[CONF_MAX_TEMP]
        self._attr_target_temperature_step = config[CONF_TEMP_STEP]
        self._attr_hvac_modes = []
        self._attr_fan_modes = []

    async def async_added_to_hass(self) -> None:
        """Follow the helpers."""
        self.async_on_remove(async_track_state_change_event(self.hass, [self._sensor, self._setpoint, self._hvac_select, self._fan_select], self._async_helper_changed))
        self._read_helpers()

    @callback
    def _async_helper_changed(self, event: Event[EventStateChangedData]) -> None:
        """Mirror a helper change."""
        del event
        self._read_helpers()
        self.async_write_ha_state()

    def _read_helpers(self) -> None:
        """Copy the helpers into the entity's attributes."""
        self._attr_native_current_temperature = self._float(self._sensor)
        self._attr_native_target_temperature = self._float(self._setpoint)
        hvac = self.hass.states.get(self._hvac_select)
        if hvac is not None:
            self._attr_hvac_modes = [HVACMode(option) for option in hvac.attributes.get("options", [])]
            self._attr_hvac_mode = HVACMode(hvac.state) if hvac.state in self._attr_hvac_modes else None
        fan = self.hass.states.get(self._fan_select)
        if fan is not None:
            self._attr_fan_modes = list(fan.attributes.get("options", []))
            self._attr_fan_mode = fan.state if fan.state in self._attr_fan_modes else None

    def _float(self, entity_id: str) -> float | None:
        """Return a helper's state as a number, None while it has none."""
        state = self.hass.states.get(entity_id)
        try:
            return float(state.state) if state is not None else None
        except ValueError:
            return None

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Write the setpoint helper."""
        if (temperature := kwargs.get(ATTR_TEMPERATURE)) is not None:
            await self.hass.services.async_call("input_number", "set_value", {"entity_id": self._setpoint, "value": temperature}, blocking=True)
        if (hvac_mode := kwargs.get("hvac_mode")) is not None:
            await self.async_set_hvac_mode(hvac_mode)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Write the HVAC mode helper."""
        await self.hass.services.async_call("input_select", "select_option", {"entity_id": self._hvac_select, "option": str(hvac_mode)}, blocking=True)

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        """Write the fan mode helper."""
        await self.hass.services.async_call("input_select", "select_option", {"entity_id": self._fan_select, "option": fan_mode}, blocking=True)
