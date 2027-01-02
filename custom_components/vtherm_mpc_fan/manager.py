"""MPC fan feature manager for Versatile Thermostat over_climate thermostats.

This manager owns the control cycle that used to be a standalone polling loop.
VTherm calls :meth:`refresh_state` once per cycle, right after it has recomputed
its regulated setpoint, and everything the cycle needs -- temperatures, slope,
hvac mode, the underlying's fan modes, whether the compressor is actually
running -- is read from the runtime instead of being scraped from entity
attributes. The decision logic itself (``MPCController``) and the learned model
(``ThermalLearning``) are unchanged: they operate on values, not on Home
Assistant objects.
"""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any, TYPE_CHECKING

from homeassistant.components.climate.const import HVACAction, HVACMode
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .log import get_logger, write_event_log
from .const import (
    CONF_DATA_COLLECTION,
    CONF_DEADBAND,
    CONF_DEFROST_ENTITY,
    CONF_EXPLORATION_PROBE,
    CONF_EXPLORATION_UCB,
    CONF_EXPLORATION_UNDER_LOAD,
    CONF_FAN_MODE_ORDER,
    CONF_THOMPSON_SAMPLING,
    CONF_FIXED_FAN_HVAC_MODES,
    CONF_FIXED_FAN_SPEED,
    CONF_MIN_INTERVAL,
    CONF_TARGET_VTHERM,
    DEFAULT_CYCLE_MINUTES,
    DEFAULT_DATA_COLLECTION,
    DEFAULT_DEADBAND,
    DEFAULT_EXPLORATION_PROBE,
    DEFAULT_EXPLORATION_UCB,
    DEFAULT_EXPLORATION_UNDER_LOAD,
    DEFAULT_MIN_INTERVAL,
    DEFAULT_THOMPSON_SAMPLING,
    DOMAIN,
    FEATURE_MANAGER_MPC_FAN,
    HVAC_OFF_REASON_WINDOW,
    LEARNING_DATA_SAVE_INTERVAL,
    MIN_ESTABLISHED_RATIO,
    NATIVE_AUTO_FAN_CONFLICT,
    PHASE_ESTABLISHED,
    PROFILE_HVAC_MODES,
    SAMPLE_INTERVAL_MINUTES,
    SETPOINT_DROP_LEARNING_COOLDOWN,
    SLOPE_SAMPLE_MIN_DELTA,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from .data_collection import DataCollector
from .mpc_controller import MPCController
from .registry import (
    add_entities_registry,
    entity_bucket,
    find_conflicting_plugin,
    managers,
    native_auto_fan_mode,
    stores,
)
from .number import PLATFORM_NUMBER, build_entities as build_number_entities
from .sensor import PLATFORM_SENSOR, build_entities as build_sensor_entities
from .thermal_learning import ThermalLearning

if TYPE_CHECKING:
    from vtherm_api.interfaces import InterfaceThermostatRuntime

_LOGGER = get_logger(__name__)

ATTR_MPC_FAN_SECTION = "mpc_fan"

#: Statuses where the MPC declines to steer and the current fan must be held.
MPC_PAUSED_STATUSES = frozenset({"Idle", "Disturbed", "Not ready"})

#: Statuses where the fan is set, or held, by something other than the MPC's
#: own regulation: the force_fan override, the fixed-speed pin, or no ladder yet.
NOT_MPC_DRIVEN_STATUSES = MPC_PAUSED_STATUSES | {"Forced", "Fixed", "Unavailable"}

#: Defrost is inferred from an external entity and then held for this long, since
#: the heat pump keeps recovering after the flag itself clears.
DEFROST_COOLDOWN_MINUTES = 20.0

_TRUTHY = ("on", "true", "True", "1")

#: Actions the underlying can report that mean it is not producing right now.
_IDLE_ACTIONS = (HVACAction.IDLE, HVACAction.OFF)


def apply_configured_fan_order(detected: list[str], configured: list[str] | None) -> list[str]:
    """Reorder *detected* fan modes to follow the user's weakest-to-strongest order.

    A fan mode's index is treated as its strength throughout the controller: the
    energy term, the step-down guard, the slope-ordering enforcement and the
    fallback for unlearned profiles all read it. VTherm reports the underlying's
    own order, which is usually right but is not guaranteed, so the plugin lets
    it be overridden.

    Modes detected but not listed (added by the underlying after configuration)
    are appended so they stay usable; listed modes that no longer exist are
    dropped.
    """
    if not configured:
        return detected
    ordered = [mode for mode in configured if mode in detected]
    ordered += [mode for mode in detected if mode not in ordered]
    return ordered


@dataclass(slots=True, frozen=True)
class CycleInputs:
    """The runtime readings one control cycle works from.

    ``target_temp`` is the regulated setpoint (what VTherm sends to the
    underlying), ``user_target_temp`` the user's own setpoint, and
    ``regulation_offset`` regulated minus user (raw degC, None when either is
    unknown). ``slope_known`` is False when VTherm had no slope to give
    (``vtherm_slope`` is then 0.0, a stand-in the MPC can work with but the
    learner must never record as a measurement).
    """

    vtherm_slope: float
    slope_known: bool
    current_temp: float
    target_temp: float
    user_target_temp: float | None
    regulation_offset: float | None
    hvac_mode: str
    current_fan: str | None


@dataclass(slots=True)
class FanOverride:
    """A manual fan pin set by the ``force_fan`` service.

    A small type rather than a raw dict: the fields are read on the control path
    where a typo or a missing key would only surface at runtime, and the
    optional-attribute shape (``FanOverride | None``) is what tells a reader the
    override can expire underneath them.
    """

    fan_mode: str
    until: float  # epoch seconds after which the override lapses


def build_data_collection_decision(
    *,
    effective_fan: str | None,
    effective_reason: str,
    current_fan: str | None,
    current_error: float,
    minutes_since_change: float,
    hvac_mode: str,
    target_temp: float,
    mpc_decision: dict,
) -> dict:
    """Build the audit payload written to the CSV collector."""
    projected_temperature = mpc_decision.get("mpc_predicted_temperature_10m")
    projected_error = None

    if projected_temperature is not None:
        projected_error = projected_temperature - target_temp if hvac_mode == "cool" else target_temp - projected_temperature

    return {
        "fan_mode": effective_fan,
        "reason": effective_reason,
        "current_fan": current_fan,
        "temperature_error": current_error,
        "projected_temperature": projected_temperature,
        "projected_temperature_error": projected_error,
        "minutes_since_last_change": minutes_since_change,
    }


def comfort_error(current_temp: float, user_target_temp: float | None, hvac_mode: str) -> float | None:
    """Return the signed error against the user's setpoint, None when it is unknown.

    Positive means the room needs more heating (heat) or cooling (cool). Only a
    regulated mode has a direction, so any other mode yields None.
    """
    if user_target_temp is None or hvac_mode not in PROFILE_HVAC_MODES:
        return None
    return (current_temp - user_target_temp) if hvac_mode == "cool" else (user_target_temp - current_temp)


def filter_supported_fan_modes(raw_modes: list[str] | None) -> list[str]:
    """Keep only manual fan modes; ``auto``/``off`` are not strength levels."""
    if not raw_modes:
        return []
    return [mode for mode in raw_modes if isinstance(mode, str) and mode.lower() not in {"auto", "off"}]


class MpcFanFeatureManager:
    """Drive the underlying climate's fan mode from the learned MPC model."""

    #: Recorder can only filter top-level keys, so every attribute this manager
    #: publishes lives under one section, declared here.
    unrecorded_attributes = frozenset({ATTR_MPC_FAN_SECTION})

    def __init__(self, thermostat: "InterfaceThermostatRuntime", hass: HomeAssistant):
        self._vtherm = thermostat
        self._hass = hass
        self._name = thermostat.name

        self._learning = ThermalLearning()
        self._mpc: MPCController | None = None
        self._store: Store | None = None
        self._collector: DataCollector | None = None
        self._loaded = False

        # Control-cycle memory (previously the module-level ctrl_state dict).
        self._last_change_time: float = 0.0
        self._last_hvac_mode: str | None = None
        # When this manager ran its first cycle. A fresh manager (restart, VTherm
        # reload, options change) has no fan-change history, so the fixed-speed
        # pin measures its min interval from here instead of re-applying at once.
        self._first_cycle_time: float | None = None
        # Start of the current thermal regime: the last fan change, the first
        # cycle of this manager, or the entry into the current HVAC mode,
        # whichever is latest. The learning gate counts from here -- not from
        # the last fan change alone, which is unknown after a restart and
        # untouched by the unit being switched on.
        self._regime_start: float | None = None
        self._last_setpoint_drop_time: float = 0.0
        self._defrost_active = False
        self._defrost_start_time: float = 0.0
        self._last_sent_fan_mode: str | None = None
        # Fan mode read from the climate entity on the previous cycle. A change
        # here that this manager did not command (remote control, automation,
        # another integration) is still a change: the dead time, the response
        # event and the learning gate all restart from it.
        self._last_observed_fan: str | None = None
        # One response event per fan change: armed by a change, consumed by the
        # first sensor step in the direction the change should move the room.
        # Without this every move inside the 60-minute window counted as another
        # response to the same change, and the median dead time drifted toward
        # the middle of the window. The reference is the temperature at the
        # change and the expected direction (+1 a stronger speed, -1 a weaker).
        self._response_armed = False
        self._response_start_temp: float | None = None
        self._response_direction = 0
        # Last sample actually handed to the model per (hvac_mode, fan_mode):
        # (slope, epoch seconds). Not persisted: after a restart the first sample
        # of each mode is accepted, which costs at most one duplicate and avoids
        # stale state.
        self._last_sample: dict[tuple[str, str], tuple[float, float]] = {}

        #: Manual override set by the force_fan service: {"fan_mode": str, "until": float}
        self.force: FanOverride | None = None

        self._last_decision: dict[str, Any] = {}
        self._active_listener: list = []
        #: Another fan controller on this VTherm, when one is found: a plugin's
        #: domain, or NATIVE_AUTO_FAN_CONFLICT for VTherm's built-in auto-fan.
        self._conflict: str | None = None
        self._conflict_logged = False

    # ------------------------------------------------------------------
    # Lifecycle (InterfaceFeatureManager contract)
    # ------------------------------------------------------------------
    def post_init(self, entry_infos: Any) -> None:
        """Publish the manager so entity platforms and services can find it."""
        del entry_infos
        managers(self._hass)[self._vtherm.unique_id] = self
        _LOGGER.info("MPC fan plugin registered for VTherm %s", self._vtherm.unique_id)

    async def start_listening(self, force: bool = False) -> None:
        """Load the persisted model and build the controller."""
        del force
        self.stop_listening()
        await self._async_ensure_loaded()

    def stop_listening(self) -> bool | None:
        """Remove every listener registered through :meth:`add_listener`."""
        while self._active_listener:
            self._active_listener.pop()()

    async def refresh_state(self) -> bool:
        """Run one control cycle. Returns True when the fan mode was changed."""
        await self._async_ensure_loaded()
        # Retried every cycle: the sensor platform may set up after this manager,
        # and the fan ladder can grow once the underlying publishes its modes.
        self.ensure_entities()
        return await self._async_run_cycle()

    def ensure_entities(self) -> None:
        """Create this plugin's entities once their platform callbacks are up.

        Each platform (sensor, number) sets up on Home Assistant's own
        schedule and publishes its ``async_add_entities`` callback to the
        registry independently, so they are checked independently here too --
        one arriving before the other must not block the other from ever
        being built.
        """
        if self._mpc is None:
            return
        # Entities built by a previous manager of this VTherm (before a VTherm
        # reload) are still registered with Home Assistant: point them here.
        bucket = entity_bucket(self._hass, self._vtherm.unique_id)
        for entity in (*bucket["sensors"].values(), *bucket["profiles"].values()):
            entity.bind_manager(self)

        registry = add_entities_registry(self._hass).get(self._vtherm.unique_id)
        if not registry:
            return

        for platform, build in (
            (PLATFORM_SENSOR, build_sensor_entities),
            (PLATFORM_NUMBER, build_number_entities),
        ):
            add_entities = registry.get(platform)
            if add_entities is None:
                continue
            new_entities = build(self)
            if new_entities:
                add_entities(new_entities)
                _LOGGER.info("Created %d %s entities for %s", len(new_entities), platform, self._name)

    def restore_state(self, old_state: Any) -> None:
        """No-op: the learned model is restored from this plugin's own Store."""
        del old_state

    def add_listener(self, func) -> None:
        """Register a callback to be removed on stop."""
        self._active_listener.append(func)

    def add_custom_attributes(self, extra_state_attributes: dict[str, Any]) -> None:
        """Expose the MPC diagnostics inside the VTherm's own state attributes."""
        extra_state_attributes[ATTR_MPC_FAN_SECTION] = {
            "fan_mode_order": list(self.fan_modes or []),
            "sent_fan_mode": self._last_sent_fan_mode,
            "learning_ready": self._learning.is_ready(),
            "forced_until": self.force.until if self.force else None,
            # Non-null means another controller (a plugin, or VTherm's own
            # auto-fan) owns the fan and this one is standing down; surfaced
            # here so a silent yield is still visible.
            "conflicting_plugin": self._conflict,
            **{key: value for key, value in self._last_decision.items() if key.startswith("mpc_")},
        }

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------
    @property
    def name(self) -> str:
        """Logical name of the manager."""
        return FEATURE_MANAGER_MPC_FAN

    @property
    def hass(self) -> HomeAssistant:
        """Home Assistant instance."""
        return self._hass

    @property
    def vtherm(self) -> "InterfaceThermostatRuntime":
        """The runtime thermostat bound to this manager."""
        return self._vtherm

    @property
    def vtherm_unique_id(self) -> str:
        """The unique_id of the bound VTherm."""
        return self._vtherm.unique_id

    @property
    def vtherm_name(self) -> str:
        """The name of the bound VTherm."""
        return self._name

    @property
    def learning(self) -> ThermalLearning:
        """The learned thermal model."""
        return self._learning

    @property
    def mpc(self) -> MPCController | None:
        """The MPC controller, once the model has been loaded."""
        return self._mpc

    @property
    def fan_modes(self) -> list[str] | None:
        """The fan-mode ladder in use, weakest first."""
        return self._mpc.fan_modes if self._mpc else None

    @property
    def last_decision(self) -> dict[str, Any]:
        """The most recent MPC decision, for entity consumption."""
        return self._last_decision

    @property
    def is_configured(self) -> bool:
        """True once the controller exists and the underlying exposes fan modes."""
        return self._mpc is not None and bool(self._vtherm.underlying_fan_modes)

    @property
    def is_detected(self) -> bool:
        """True when the MPC is actively steering (not paused, forced or pinned).

        This is the ``InterfaceFeatureManager`` "condition detected" flag: for
        this plugin, that the fan speed is currently the MPC's decision. A
        force_fan override or a fixed-speed pin also sets the fan, but neither
        is regulation, so neither counts.
        """
        status = self._last_decision.get("mpc_status")
        return bool(status) and status not in NOT_MPC_DRIVEN_STATUSES

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------
    def _config(self) -> dict[str, Any]:
        """Return the merged config of the entry targeting this VTherm."""
        config_entries = getattr(self._hass, "config_entries", None)
        if config_entries is None:
            return {}
        try:
            entries = config_entries.async_entries(DOMAIN)
        except Exception:  # pylint: disable=broad-except
            return {}
        for entry in entries:
            if entry.data.get(CONF_TARGET_VTHERM) == self._vtherm.unique_id:
                return {**entry.data, **entry.options}
        return {}

    def _entry_id(self) -> str:
        """Return the config entry id targeting this VTherm, or the VTherm's id."""
        config_entries = getattr(self._hass, "config_entries", None)
        if config_entries is not None:
            try:
                for entry in config_entries.async_entries(DOMAIN):
                    if entry.data.get(CONF_TARGET_VTHERM) == self._vtherm.unique_id:
                        return entry.entry_id
            except Exception:  # pylint: disable=broad-except
                pass
        return self._vtherm.unique_id

    # ------------------------------------------------------------------
    # Loading
    # ------------------------------------------------------------------
    async def _async_ensure_loaded(self) -> None:
        """Load the persisted model and build the controller, once."""
        if self._loaded:
            self._sync_fan_modes()
            return

        conf = self._config()
        entry_id = self._entry_id()

        # One Store per storage key for the whole Home Assistant run: a manager
        # rebuilt by a VTherm reload then loads from the store its predecessor
        # may still have a delayed save pending on (Store.async_load serves
        # pending data first), instead of reading a stale file.
        storage_key = f"{STORAGE_KEY}.{entry_id}"
        self._store = stores(self._hass).get(storage_key)
        if self._store is None:
            self._store = stores(self._hass)[storage_key] = Store(self._hass, STORAGE_VERSION, storage_key)
        data = await self._store.async_load()
        if data:
            self._learning = ThermalLearning.from_dict(data)
            _LOGGER.info(
                "Restored learning data for %s (%d slope samples, %d response events)",
                self._name,
                len(data.get("slope_samples", [])),
                len(data.get("response_events", [])),
            )

        self._mpc = MPCController(
            learning=self._learning,
            deadband=conf.get(CONF_DEADBAND, DEFAULT_DEADBAND),
            min_interval=conf.get(CONF_MIN_INTERVAL, DEFAULT_MIN_INTERVAL),
            fan_modes=self._resolve_fan_modes(conf) or None,
            # The MPC simulates in control-cycle steps, so it must use the cadence
            # it is actually driven at -- which VTherm owns, not this plugin.
            cycle_minutes=self._vtherm.cycle_min or DEFAULT_CYCLE_MINUTES,
            exploration_probe=conf.get(CONF_EXPLORATION_PROBE, DEFAULT_EXPLORATION_PROBE),
            exploration_ucb=conf.get(CONF_EXPLORATION_UCB, DEFAULT_EXPLORATION_UCB),
            exploration_under_load=conf.get(CONF_EXPLORATION_UNDER_LOAD, DEFAULT_EXPLORATION_UNDER_LOAD),
            thompson_sampling=conf.get(CONF_THOMPSON_SAMPLING, DEFAULT_THOMPSON_SAMPLING),
        )

        if conf.get(CONF_DATA_COLLECTION, DEFAULT_DATA_COLLECTION):
            self._collector = DataCollector(self._hass, self._hass.config.config_dir, entry_id)
            await self._collector.async_initialize()
            _LOGGER.info("Data collection enabled, writing to %s", self._collector.path)

        self._loaded = True

    async def async_save(self) -> None:
        """Persist the learned model."""
        if self._store is not None:
            await self._store.async_save(self._learning.to_dict())

    def _schedule_save(self) -> None:
        """Persist the learned model within LEARNING_DATA_SAVE_INTERVAL.

        Called whenever the model gains a sample or a response event. Saving
        only on a fan change lost everything learned during a long hold -- the
        holds being where most samples come from -- on any restart before the
        next change. A delayed save coalesces the cycles into one write, and
        Home Assistant flushes a pending one when it stops.
        """
        if self._store is not None:
            self._store.async_delay_save(self._learning.to_dict, LEARNING_DATA_SAVE_INTERVAL.total_seconds())

    def _resolve_fan_modes(self, conf: dict[str, Any] | None = None) -> list[str]:
        """Return the ordered fan-mode ladder from the underlying."""
        conf = self._config() if conf is None else conf
        detected = filter_supported_fan_modes(self._vtherm.underlying_fan_modes)
        return apply_configured_fan_order(detected, conf.get(CONF_FAN_MODE_ORDER))

    def _sync_fan_modes(self) -> None:
        """Adopt the underlying's fan modes once they become available.

        An ``over_climate`` underlying may not have published its ``fan_modes``
        when the VTherm starts, so this is retried every cycle and the ladder
        self-heals rather than staying empty for the session.
        """
        if self._mpc is None:
            return
        resolved = self._resolve_fan_modes()
        if resolved and resolved != self._mpc.fan_modes:
            self._mpc.fan_modes = resolved
            _LOGGER.info("Fan mode ladder for %s: %s", self._name, resolved)

    # ------------------------------------------------------------------
    # Disturbances
    # ------------------------------------------------------------------
    def _is_window_open(self) -> bool:
        """True when VTherm reports an open window, whatever its window action.

        The off-reason only covers the "turn off" action. With the eco or
        frost-protection action VTherm keeps heating or cooling toward a lower
        setpoint, so the off-reason stays empty while the room is ventilated.
        VTherm's window manager knows either way (``is_window_detected``: a
        sensor or the auto-detection says open, and no bypass). It is not part
        of the vtherm_api runtime Protocol, hence the getattr and the strict
        ``is True`` (a runtime without it must read as closed).
        """
        if self._vtherm.hvac_off_reason == HVAC_OFF_REASON_WINDOW:
            return True
        window_manager = getattr(self._vtherm, "window_manager", None)
        return getattr(window_manager, "is_window_detected", None) is True

    def _underlying_hvac_action(self) -> str | None:
        """Return the underlying climate's own hvac_action, or None if it has none.

        VTherm's ``is_device_active`` looks like the natural source here, but it
        cannot be trusted: when the underlying publishes no ``hvac_action``,
        VTherm synthesises one from a bare target-vs-current sign check (its
        "Issue 1779" fallback). That synthetic value reads IDLE across the whole
        "at or past setpoint" region -- exactly the equilibrium this controller
        exists to hold, and exactly when the unit is usually still running. So
        the device's own attribute is read instead, and when the hardware does
        not publish one the answer is None: unknown, rather than a guess.
        """
        getter = getattr(self._vtherm, "underlying_entity_id", None)
        if getter is None:
            return None
        entity_id = getter(0)
        if not entity_id:
            return None

        state = self._hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        # A climate entity that is off is off -- no simulation involved.
        if state.state == HVACMode.OFF:
            return HVACAction.OFF
        return state.attributes.get("hvac_action") or None

    def _is_hvac_idle(self) -> bool:
        """True when the underlying reports it is not producing.

        An underlying that publishes no ``hvac_action`` yields False rather than
        True: not knowing must not freeze fan control, and the only alternative
        source is wrong precisely at equilibrium (see
        :meth:`_underlying_hvac_action`).
        """
        return self._underlying_hvac_action() in _IDLE_ACTIONS

    def _is_defrost_active(self) -> bool:
        """True while defrost is reported, held for a cooldown after it clears.

        Two sources feed this. The underlying's own ``hvac_action`` is preferred:
        a device that reports ``defrosting`` needs no configuration at all. The
        optional defrost entity remains the fallback for the devices that report
        nothing -- which is why it cannot be the only source.
        """
        now_ts = time.time()
        source: str | None = None

        if self._underlying_hvac_action() == HVACAction.DEFROSTING:
            source = "Underlying climate hvac_action"

        entity_id = self._config().get(CONF_DEFROST_ENTITY)
        if source is None and entity_id:
            state = self._hass.states.get(entity_id)
            if state is not None and state.state in _TRUTHY:
                source = f"Defrost entity {entity_id}"

        if source is not None:
            if not self._defrost_active:
                _LOGGER.info("%s reports active defrost", source)
            self._defrost_active = True
            self._defrost_start_time = now_ts

        if self._defrost_active:
            elapsed = (now_ts - self._defrost_start_time) / 60.0
            if elapsed > DEFROST_COOLDOWN_MINUTES:
                self._defrost_active = False
                _LOGGER.debug("Defrost cooldown expired after %.1f min", elapsed)

        return self._defrost_active

    # ------------------------------------------------------------------
    # Force override
    # ------------------------------------------------------------------
    def _resolve_active_force(self, now: float) -> tuple[str, float] | None:
        """Return ``(fan_mode, deadline)`` while an override is active, else None.

        The deadline is returned rather than left for the caller to read back off
        ``self.force``: this method clears the override on expiry, so a caller
        reaching into the attribute afterwards would be relying on an invariant
        it cannot see.

        Clears expired or now-invalid overrides so control returns to the MPC.
        """
        force = self.force
        if force is None:
            return None

        if now >= force.until:
            self.force = None
            write_event_log(_LOGGER, self, "force_fan override expired, resuming MPC control")
            return None

        fan_modes = self.fan_modes
        if fan_modes and force.fan_mode not in fan_modes:
            self.force = None
            _LOGGER.warning("%s - forced fan '%s' is no longer offered; cancelling override", self, force.fan_mode)
            write_event_log(_LOGGER, self, f"force_fan override on '{force.fan_mode}' cancelled: speed no longer offered")
            return None

        return force.fan_mode, force.until

    # ------------------------------------------------------------------
    # Learning gate
    # ------------------------------------------------------------------
    def _should_collect_slope_sample(
        self,
        *,
        current_fan: str | None,
        hvac_mode: str,
        is_defrost_active: bool,
        is_hvac_idle: bool,
        phase: str,
        minutes_since_change: float,
        learned_dead_time: float,
        now: float,
    ) -> bool:
        """Return True when slope-learning conditions are met."""
        # Only heating/cooling produce meaningful thermal-response samples; skip
        # off/dry/fan_only so those cycles don't pollute the learned profiles.
        if hvac_mode not in ("heat", "cool"):
            return False
        if current_fan is None or is_defrost_active or is_hvac_idle:
            return False
        if phase != PHASE_ESTABLISHED:
            return False
        if minutes_since_change < learned_dead_time * MIN_ESTABLISHED_RATIO:
            return False
        if self._last_setpoint_drop_time != 0:
            since_drop = (now - self._last_setpoint_drop_time) / 60.0
            if since_drop < SETPOINT_DROP_LEARNING_COOLDOWN:
                return False
        return True

    def _native_auto_fan_mode(self) -> str | None:
        """Return VTherm's built-in auto-fan mode when it is enabled on this VTherm."""
        try:
            entry_infos = self._vtherm.entry_infos
        except Exception:  # pylint: disable=broad-except
            return None
        return native_auto_fan_mode(entry_infos)

    def _check_conflict(self) -> str | None:
        """Return the name of a competing fan controller on this VTherm, else None.

        Two kinds of competitor exist: another plugin targeting this VTherm
        (reported by its domain), and VTherm's own built-in auto-fan, which the
        core runs on every cycle whenever its ``auto_fan_mode`` is not
        ``auto_fan_none`` (reported as ``NATIVE_AUTO_FAN_CONFLICT``).

        Re-checked every cycle because the other plugin can be installed after
        this one, and the VTherm option changed at any time. When one is found
        this manager yields the actuator instead of fighting for it: a fan
        flapping between two opinions is worse than either opinion alone, and
        each controller would learn from a trajectory it did not produce.
        Learning and diagnostics keep running, so the yield is observable and
        reverses cleanly once the conflict is removed.
        """
        conflict = find_conflicting_plugin(self._hass, self._vtherm.unique_id)
        native_mode = None
        if conflict is None:
            native_mode = self._native_auto_fan_mode()
            if native_mode is not None:
                conflict = NATIVE_AUTO_FAN_CONFLICT

        if conflict and not self._conflict_logged:
            if native_mode is not None:
                _LOGGER.error(
                    "%s - Versatile Thermostat's own auto-fan is enabled on this VTherm (auto_fan_mode=%s) "
                    "and sends its own fan commands every cycle. Standing down: no fan command will be sent. "
                    "Set the VTherm's 'Auto fan mode' to None to restore MPC control",
                    self,
                    native_mode,
                )
            else:
                _LOGGER.error(
                    "%s - '%s' is also configured to drive the fan of this VTherm. "
                    "Standing down: no fan command will be sent while both are active. "
                    "Remove one of the two to restore MPC control",
                    self,
                    conflict,
                )
            self._conflict_logged = True
        elif not conflict and self._conflict_logged:
            _LOGGER.info("%s - fan conflict resolved; resuming MPC control", self)
            self._conflict_logged = False

        self._conflict = conflict
        return conflict

    def _is_duplicate_slope(self, fan_mode: str, hvac_mode: str, slope: float, now: float) -> bool:
        """True when this reading merely repeats the last one taken for that mode.

        VTherm recomputes its slope only when the room sensor publishes a new
        value, so several control cycles in a row can read the exact same
        number. Measured on a 15-day production trace, 89% of consecutive
        2-minute readings were repeats. Within SAMPLE_INTERVAL_MINUTES of the
        last accepted sample such a repeat is dropped. Past it, the same reading
        is a new sample: the regime held for another interval, and a speed that
        holds the room still -- the sensor publishing nothing -- is precisely
        the one whose measurement was missing (see SAMPLE_INTERVAL_MINUTES).
        """
        key = (hvac_mode, fan_mode)
        last = self._last_sample.get(key)
        if last is not None and abs(slope - last[0]) < SLOPE_SAMPLE_MIN_DELTA and (now - last[1]) / 60.0 < SAMPLE_INTERVAL_MINUTES:
            return True
        return False

    def _sample_dwell_minutes(self, fan_mode: str, hvac_mode: str, now: float, gate_minutes: float) -> float:
        """Return the minutes of established regime a sample taken now stands for.

        The time since the previous sample of that profile, counted from when
        the established gate opened at the earliest, and capped at one sampling
        period (an idle or disturbed gap inside a regime is not regime).
        """
        established_since = (self._regime_start or now) + gate_minutes * 60.0
        last = self._last_sample.get((hvac_mode, fan_mode))
        start = max(last[1], established_since) if last is not None else established_since
        period = max(SAMPLE_INTERVAL_MINUTES, float(self._vtherm.cycle_min or 0))
        return max(0.0, min(period, (now - start) / 60.0))

    # ------------------------------------------------------------------
    # Control cycle
    # ------------------------------------------------------------------
    def _read_inputs(self) -> CycleInputs | None:
        """Return this cycle's runtime readings, or None when they are unusable.

        Returns None when the runtime cannot supply usable numbers -- VTherm can
        briefly expose None during restarts, and a skipped cycle is preferable to
        feeding the model a guess.

        Two setpoints are read. ``target_temperature`` is the user's; VTherm's
        auto-regulation then shifts it into ``regulated_target_temperature``,
        the value actually sent to the underlying. ``target_temp`` keeps its
        historical meaning (the regulated one, falling back to the user's), and
        the user's is carried alongside, ``None`` when the runtime has none.
        """
        vtherm = self._vtherm
        current_temp = vtherm.current_temperature
        regulated = vtherm.regulated_target_temperature
        user_target = vtherm.target_temperature
        target_temp = regulated if regulated is not None else user_target
        slope = vtherm.last_temperature_slope
        hvac_mode = vtherm.vtherm_hvac_mode

        if current_temp is None or target_temp is None:
            _LOGGER.debug(
                "Skipping cycle for %s: incomplete temperatures (current=%s, target=%s)",
                self._name,
                current_temp,
                target_temp,
            )
            return None

        try:
            slope_value = float(slope if slope is not None else 0.0)
            current_value = float(current_temp)
            target_value = float(target_temp)
            user_value = float(user_target) if user_target is not None else None
            regulated_value = float(regulated) if regulated is not None else None
        except (TypeError, ValueError):
            _LOGGER.debug("Skipping cycle for %s: non-numeric runtime data", self._name)
            return None

        return CycleInputs(
            vtherm_slope=slope_value,
            slope_known=slope is not None,
            current_temp=current_value,
            target_temp=target_value,
            user_target_temp=user_value,
            regulation_offset=(regulated_value - user_value) if regulated_value is not None and user_value is not None else None,
            hvac_mode=str(hvac_mode),
            current_fan=self._current_fan_mode(),
        )

    def _current_fan_mode(self) -> str | None:
        """Return the fan mode currently set on the underlying climate."""
        state = self._hass.states.get(self._vtherm.entity_id)
        if state is None:
            return self._last_sent_fan_mode
        return state.attributes.get("fan_mode") or self._last_sent_fan_mode

    async def _async_run_cycle(self) -> bool:
        """Evaluate the MPC and apply its decision. Returns True on a fan change."""
        if self._mpc is None:
            return False
        self._sync_fan_modes()
        if not self._mpc.fan_modes:
            _LOGGER.debug("No fan modes available yet for %s", self._name)
            return False

        inputs = self._read_inputs()
        if inputs is None:
            return False
        vtherm_slope = inputs.vtherm_slope
        current_temp = inputs.current_temp
        target_temp = inputs.target_temp
        hvac_mode = inputs.hvac_mode
        current_fan = inputs.current_fan

        is_window_open = self._is_window_open()
        is_defrost_active = self._is_defrost_active()
        is_hvac_idle = self._is_hvac_idle()

        now = time.time()
        minutes_since_change, minutes_in_regime, hvac_mode_entered = self._track_clocks(now, current_fan, current_temp, hvac_mode)

        # Signed error against the regulated setpoint (positive = needs more
        # heating/cooling): the historical CSV column. Comfort -- and learning --
        # use the error against the user's setpoint, the one the MPC regulates on.
        current_error = (current_temp - target_temp) if hvac_mode == "cool" else (target_temp - current_temp)
        learning_error = comfort_error(current_temp, inputs.user_target_temp, hvac_mode)
        if learning_error is None:
            learning_error = current_error

        decision = self._mpc.evaluate(
            current_temp=current_temp,
            target_temp=target_temp,
            vtherm_slope=vtherm_slope,
            hvac_mode=hvac_mode,
            current_fan=current_fan,
            is_window_open=is_window_open,
            is_defrost_active=is_defrost_active,
            is_hvac_idle=is_hvac_idle,
            minutes_since_change=minutes_since_change,
            minutes_in_regime=minutes_in_regime,
            user_target_temp=inputs.user_target_temp,
            now=now,
        )
        # The learning cooldown follows a genuine setpoint drop only -- the
        # MPC's own status, which tracks the user's setpoint from cycle to cycle.
        # A room merely past the setpoint (status Overshoot) is still learnable.
        if decision.get("mpc_status") == "Setpoint drop":
            self._last_setpoint_drop_time = now

        decision, effective_fan, effective_reason, forced = self._resolve_effective_fan(
            decision,
            now=now,
            current_fan=current_fan,
            hvac_mode=hvac_mode,
            hvac_mode_entered=hvac_mode_entered,
            minutes_since_change=minutes_since_change,
            is_window_open=is_window_open,
            is_defrost_active=is_defrost_active,
        )

        # Phase classification (gates learning and is recorded in the CSV). Same
        # dead time and same classifier as the MPC: gating this on is_ready()
        # left the learner on the 10-minute default while the controller was
        # working with a measured 24-30 minutes, so samples were taken inside the
        # real transient and labelled ESTABLISHED. Both use the learned dead time
        # capped at DEAD_TIME_MAX_FOR_GATE (MPCController.gate_dead_time).
        # Counted from the start of the regime (see _regime_start), which is
        # the last fan change unless the manager or the HVAC mode started later.
        learned_dead_time = MPCController.gate_dead_time(self._learning.get_dead_time(hvac_mode))
        phase = MPCController.detect_phase(minutes_in_regime, learned_dead_time)

        if inputs.slope_known and self._should_collect_slope_sample(
            current_fan=current_fan,
            hvac_mode=hvac_mode,
            is_defrost_active=is_defrost_active,
            is_hvac_idle=is_hvac_idle,
            phase=phase,
            minutes_since_change=minutes_in_regime,
            learned_dead_time=learned_dead_time,
            now=now,
        ):
            self._collect_slope_sample(inputs, learning_error=learning_error, now=now, gate_minutes=learned_dead_time * MIN_ESTABLISHED_RATIO, is_window_open=is_window_open)

        self._detect_response(hvac_mode, current_temp, minutes_since_change, is_window_open or is_defrost_active or is_hvac_idle)

        self._last_decision = {
            **decision,
            "fan_mode": effective_fan,
            # None (an unknown sensor) until this manager has seen a fan change: the
            # clock then runs on a placeholder that means "long ago", not a duration.
            "minutes_since_last_change": round(minutes_since_change, 2) if self._last_change_time else None,
        }

        await self._async_record(
            hvac_mode=hvac_mode,
            current_temp=current_temp,
            target_temp=target_temp,
            vtherm_slope=vtherm_slope,
            is_window_open=is_window_open,
            is_defrost_active=is_defrost_active,
            is_hvac_idle=is_hvac_idle,
            phase=phase,
            decision=decision,
            effective_fan=effective_fan,
            effective_reason=effective_reason,
            current_fan=current_fan,
            current_error=current_error,
            minutes_since_change=minutes_since_change,
            forced=forced,
            inputs=inputs,
        )

        self._push_to_entities()

        if self._check_conflict():
            # Everything above still ran, so the model keeps learning and the
            # sensors keep reporting what the MPC *would* do -- only the command
            # is withheld.
            return False

        if effective_fan is not None and effective_fan != current_fan:
            write_event_log(_LOGGER, self, f"fan mode {current_fan} -> {effective_fan} ({effective_reason})")
            await self._vtherm.async_set_underlying_fan_mode(effective_fan)
            self._last_sent_fan_mode = effective_fan
            self._register_fan_change(time.time(), current_temp, self._change_direction(current_fan, effective_fan))
            await self.async_save()
            return True

        return False

    def _track_clocks(self, now: float, current_fan: str | None, current_temp: float, hvac_mode: str) -> tuple[float, float, bool]:
        """Advance the cycle clocks; return (minutes since the fan change, minutes in the regime, HVAC mode entered).

        A fan change made outside the plugin restarts the dead time like one of
        ours. Entering an HVAC mode starts a new regime and drops a pending
        response event; the first cycle of a manager is not such an entry --
        the previous mode is unknown, not different -- but it starts a regime.
        """
        if self._first_cycle_time is None:
            self._first_cycle_time = now
            self._regime_start = now
        if self._is_external_fan_change(current_fan):
            _LOGGER.info(
                "%s - fan mode changed to '%s' outside this plugin; restarting the dead time",
                self,
                current_fan,
            )
            self._register_fan_change(now, current_temp, self._change_direction(self._last_observed_fan, current_fan))
        self._last_observed_fan = current_fan
        minutes_since_change = (now - self._last_change_time) / 60.0 if self._last_change_time else 1e6

        # A heating slope tells us nothing about the cooling response and vice versa.
        hvac_mode_entered = self._last_hvac_mode is not None and self._last_hvac_mode != hvac_mode
        if hvac_mode_entered:
            _LOGGER.info(
                "HVAC mode changed %s -> %s: resetting slope memory",
                self._last_hvac_mode,
                hvac_mode,
            )
            # A pending response belongs to the mode its fan change was made in.
            self._response_armed = False
            # The unit is starting a new regime (often from off): the room is in
            # its transient whatever the fan did before.
            self._regime_start = now
        self._last_hvac_mode = hvac_mode
        minutes_in_regime = (now - self._regime_start) / 60.0 if self._regime_start else minutes_since_change
        return minutes_since_change, minutes_in_regime, hvac_mode_entered

    def _resolve_effective_fan(
        self,
        decision: dict,
        *,
        now: float,
        current_fan: str | None,
        hvac_mode: str,
        hvac_mode_entered: bool,
        minutes_since_change: float,
        is_window_open: bool,
        is_defrost_active: bool,
    ) -> tuple[dict, str | None, str, bool]:
        """Return (decision, fan to apply, reason, forced): force_fan > fixed speed > MPC > hold."""
        active_force = self._resolve_active_force(now)
        if active_force is not None:
            forced_fan, deadline = active_force
            remaining_min = (deadline - now) / 60.0
            reason = f"Forced fan '{forced_fan}' ({remaining_min:.0f} min left)"
            decision = {
                **decision,
                "mpc_status": "Forced",
                "mpc_fan_mode": forced_fan,
                "mpc_reason": reason,
                "mpc_would_change_now": "yes" if forced_fan != current_fan else "no",
            }
            return decision, forced_fan, reason, True

        fixed_fan = self._resolve_fixed_fan(hvac_mode)
        if fixed_fan is not None:
            # Applied at once on entering the mode; afterwards the min interval
            # applies, so a manual change (which restarts it) is not reverted on
            # the very next cycle. A fresh manager has seen no change yet, so its
            # clock starts at its first cycle: otherwise every restart or reload
            # would overwrite a speed the user had set by hand.
            min_interval = self._config().get(CONF_MIN_INTERVAL, DEFAULT_MIN_INTERVAL)
            pin_clock = minutes_since_change if self._last_change_time else (now - self._first_cycle_time) / 60.0
            apply_pin = hvac_mode_entered or pin_clock >= min_interval
            reason = f"Fixed fan '{fixed_fan}' for HVAC mode '{hvac_mode}'"
            hold_reason = self._fixed_fan_hold_reason(is_window_open, is_defrost_active)
            if hold_reason is not None:
                apply_pin = False
                reason += f" (held: {hold_reason})"
            decision = {
                **decision,
                "mpc_status": "Fixed",
                "mpc_fan_mode": fixed_fan,
                "mpc_reason": reason,
                "mpc_would_change_now": ("yes" if apply_pin and fixed_fan != current_fan else "no"),
            }
            return decision, (fixed_fan if apply_pin else current_fan), reason, False

        if decision.get("mpc_status") not in MPC_PAUSED_STATUSES and decision.get("mpc_fan_mode"):
            return decision, decision["mpc_fan_mode"], f"MPC: {decision.get('mpc_reason', 'MPC')}", False
        return decision, current_fan, f"MPC paused: {decision.get('mpc_status', 'unknown')}", False

    def _collect_slope_sample(self, inputs: CycleInputs, *, learning_error: float, now: float, gate_minutes: float, is_window_open: bool) -> None:
        """Hand this cycle's slope to the model, unless it merely repeats the last one of its profile."""
        current_fan, hvac_mode, vtherm_slope = inputs.current_fan, inputs.hvac_mode, inputs.vtherm_slope
        if current_fan is None or self._is_duplicate_slope(current_fan, hvac_mode, vtherm_slope, now):
            return
        self._learning.add_slope_sample(
            current_fan,
            vtherm_slope,
            learning_error,
            hvac_mode,
            is_window_open,
            regulation_offset=inputs.regulation_offset,
            dwell_minutes=self._sample_dwell_minutes(current_fan, hvac_mode, now, gate_minutes),
        )
        self._last_sample[(hvac_mode, current_fan)] = (vtherm_slope, now)
        self._schedule_save()

    def _resolve_fixed_fan(self, hvac_mode: str) -> str | None:
        """Return the speed pinned for *hvac_mode*, or None when no pin applies.

        A speed the underlying no longer offers is ignored, so a renamed mode
        degrades to "hold the current fan" rather than sending a command the
        device would reject.
        """
        conf = self._config()
        fixed_speed = conf.get(CONF_FIXED_FAN_SPEED)
        if not fixed_speed or hvac_mode not in (conf.get(CONF_FIXED_FAN_HVAC_MODES) or []):
            return None
        available = self._vtherm.underlying_fan_modes
        if available and fixed_speed not in available:
            _LOGGER.debug(
                "%s - fixed fan '%s' is not offered by the underlying; ignoring pin",
                self,
                fixed_speed,
            )
            return None
        return fixed_speed

    def _fixed_fan_hold_reason(self, is_window_open: bool, is_defrost_active: bool) -> str | None:
        """Return why the fixed speed must not be sent right now, or None.

        The pin is a plain command, not a regulation, but it still must not
        reach a unit that is stopped: some IR or cloud climates treat any
        ``set_fan_mode`` as a power-on, so re-applying the speed with a window
        open or the underlying switched off could restart it. Defrost is held
        too, like every other fan command. The current speed is kept and the
        pin resumes on the first cycle the disturbance has cleared.
        """
        if is_window_open:
            return "window open"
        if self._underlying_hvac_action() == HVACAction.OFF:
            return "underlying off"
        if is_defrost_active:
            return "defrost active"
        return None

    def _is_external_fan_change(self, current_fan: str | None) -> bool:
        """True when the fan mode moved since last cycle without this plugin asking."""
        if current_fan is None or self._last_observed_fan is None:
            return False
        return current_fan not in (self._last_observed_fan, self._last_sent_fan_mode)

    def _change_direction(self, previous_fan: str | None, new_fan: str | None) -> int:
        """Return +1 for a change to a stronger speed, -1 to a weaker one, 0 if unknown."""
        ladder = self.fan_modes or []
        if previous_fan not in ladder or new_fan not in ladder:
            return 0
        delta = ladder.index(new_fan) - ladder.index(previous_fan)
        return (delta > 0) - (delta < 0)

    def _register_fan_change(self, now: float, current_temp: float | None = None, direction: int = 0) -> None:
        """Restart everything that is measured from the last fan change."""
        self._last_change_time = now
        self._regime_start = now
        self._response_armed = direction != 0 and current_temp is not None
        self._response_start_temp = current_temp
        self._response_direction = direction
        if self._mpc is not None:
            self._mpc.notify_fan_change()

    def _detect_response(self, hvac_mode: str, current_temp: float, minutes_since_change: float, disturbed: bool) -> None:
        """Record the dead time of the last fan change, measured on the temperature.

        The response is the first change of at least one sensor step, since the
        change, in the direction the change should move the room: cooler after
        a climb in cool, warmer after a climb in heat, the reverse after a step
        down. Detecting it on VTherm's slope EMA instead fired on the very next
        sensor reading, whatever its direction, so the "dead time" was the wait
        for that reading (17.5-28.5 min on a 0.2 degC sensor). Only heat/cool
        record events (in dry or fan_only the room moves for other reasons), only
        between 2 and 60 minutes, and never while disturbed.
        """
        if hvac_mode not in PROFILE_HVAC_MODES:
            self._response_armed = False
            return
        if not self._response_armed or self._response_start_temp is None or self._mpc is None:
            return
        if minutes_since_change > 60.0:
            # Too late to be a response to the change: stop waiting for one.
            self._response_armed = False
            return
        cooling_sign = -1.0 if hvac_mode == "cool" else 1.0
        moved = (current_temp - self._response_start_temp) * cooling_sign * self._response_direction
        if moved < self._mpc.sensor_resolution - 1e-6:
            return
        if minutes_since_change >= 2.0 and not disturbed:
            self._learning.add_response_event(minutes_since_change, hvac_mode)
            self._schedule_save()
        self._response_armed = False

    async def _async_record(self, **kwargs) -> None:
        """Append one row to the data-collection CSV, when enabled."""
        if self._collector is None or self._mpc is None:
            return
        decision = kwargs["decision"]
        hvac_mode = kwargs["hvac_mode"]
        vtherm_slope = kwargs["vtherm_slope"]
        inputs: CycleInputs = kwargs["inputs"]
        collector_decision = build_data_collection_decision(
            effective_fan=kwargs["effective_fan"],
            effective_reason=kwargs["effective_reason"],
            current_fan=kwargs["current_fan"],
            current_error=kwargs["current_error"],
            minutes_since_change=kwargs["minutes_since_change"],
            hvac_mode=hvac_mode,
            target_temp=kwargs["target_temp"],
            mpc_decision=decision,
        )
        await self._collector.async_record(
            hvac_mode=hvac_mode,
            current_temp=kwargs["current_temp"],
            target_temp=kwargs["target_temp"],
            vtherm_slope=vtherm_slope,
            is_window_open=kwargs["is_window_open"],
            decision=collector_decision,
            phase=kwargs["phase"],
            effective_slope=(-float(vtherm_slope) if hvac_mode == "cool" else float(vtherm_slope)),
            effective_timeout=self._mpc.get_effective_timeout(hvac_mode),
            force=kwargs["forced"],
            learning_ready=self._learning.is_ready(),
            dead_time=self._learning.get_dead_time(hvac_mode),
            mpc_decision=decision,
            defrost_active=kwargs["is_defrost_active"],
            is_hvac_idle=kwargs["is_hvac_idle"],
            outdoor_temp=self._vtherm.current_outdoor_temperature,
            user_target_temp=inputs.user_target_temp,
            regulation_offset=inputs.regulation_offset,
            comfort_error=comfort_error(inputs.current_temp, inputs.user_target_temp, hvac_mode),
        )

    def _push_to_entities(self) -> None:
        """Refresh this plugin's entities.

        The VTherm's own state is left to VTherm, which publishes it right after
        refreshing its feature managers: writing it here too stored every cycle
        twice in the recorder. A cycle run outside VTherm's (the force_fan
        service) calls :meth:`publish_vtherm_state` itself.
        """
        bucket = entity_bucket(self._hass, self._vtherm.unique_id)
        for sensor in list(bucket["sensors"].values()) + list(bucket["profiles"].values()):
            if hasattr(sensor, "update_from_mpc"):
                sensor.update_from_mpc(self._last_decision)
            if sensor.hass is not None:
                sensor.async_write_ha_state()

    def publish_vtherm_state(self) -> None:
        """Write the VTherm's state with this plugin's attributes, outside VTherm's own cycle."""
        self._vtherm.update_custom_attributes()
        self._vtherm.async_write_ha_state()

    def __str__(self) -> str:
        """Readable representation used in logs."""
        return f"MpcFanManager-{self._name}"
