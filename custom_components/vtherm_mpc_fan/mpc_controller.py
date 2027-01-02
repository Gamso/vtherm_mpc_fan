"""MPC controller: learned thermal model with cost-based fan selection."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import logging
import math
import random
from typing import Any

from .const import (
    DEAD_TIME_MAX_FOR_GATE,
    MIN_MODE_PROFILE_SAMPLES,
    DEAD_TIME_SAFETY_FACTOR,
    DEFAULT_DEAD_TIME,
    DEFAULT_CYCLE_MINUTES,
    MIN_ESTABLISHED_RATIO,
    PHASE_DEAD_TIME,
    PHASE_ESTABLISHED,
    PHASE_TRANSIENT,
    PROFILE_HVAC_MODES,
    REFERENCE_SLOPE_ERROR,
    SAMPLE_INTERVAL_MINUTES,
    THRESHOLD_TARGET_DROP,
)
from .thermal_learning import ProfileFit, ThermalLearning

_LOGGER = logging.getLogger(__name__)

# Cost function weights (simulation loop in _simulate_mode). The thermal terms
# are averaged over the simulation steps, so a cost reads as "per step of the
# horizon" whatever the horizon length (it grows with the dead time), and the
# fixed energy, distance and hysteresis terms keep one meaning. The comfort and
# overshoot terms start at the deadband; the floor term starts at the setpoint
# itself (any predicted shortfall x costs 12x + 30x^2 per step), and the
# tracking term below costs any distance to its target. The deadband stays a
# *decision* hysteresis (switch margins, hold zone, escalation), not a zone the
# cost ignores: with a free deadband the controller let the room sit at its
# warm edge, and the 0.2 degC sensor plus a 10-minute actuator delay turned
# every load bump into time spent too warm.
COMFORT_ERROR_WEIGHT = 1.0
OVERSHOOT_QUADRATIC_WEIGHT = 3.0
FLOOR_VIOLATION_LINEAR_WEIGHT = 12.0
FLOOR_VIOLATION_QUADRATIC_WEIGHT = 30.0
MODE_CHANGE_DISTANCE_COST = 0.15
# Energy: MODE_RANK_COST x MODE_POWER_RATIO**rank, a tie-breaker. Comfort comes
# first (the user's priority): one rank is worth about 0.01-0.03 degC of
# sustained tracking error over the ladder (0.08 / 0.15 / 0.27 / 0.49 for the
# four steps of a 5-speed ladder), so the controller buys a stronger speed for
# any comfort gain it can predict and returns to a weaker one only for free.
MODE_RANK_COST = 0.1
# Tracking: a Huber cost on the distance between the predicted temperature and
# a target TRACKING_TARGET_OFFSET degC inside the band on the comfortable side
# (below the setpoint in cool, above it in heat), quadratic up to
# TRACKING_HUBER_DELTA and linear beyond so a far-off recovery does not drown
# the rest of the cost. The short side weighs TRACKING_SHORTFALL_FACTOR times
# the other: a reading 0.2 degC coarse and a command that lands ~10 minutes
# late make an excursion to the short side cheaper to prevent than to correct,
# while a little time on the comfortable edge of the band costs no comfort.
# Calibrated on two closed-loop plants against the 8d7bccd controller replayed
# on the same plants: tests/closed_loop.py (7 variants x 3 seeds x 72 h) and
# the bench calibrated on the production trace (3 variants x 3 seeds over 45
# days) -- see docs/mpc_mode.md, "Calibration".
TRACKING_WEIGHT = 160.0
TRACKING_HUBER_DELTA = 0.3
TRACKING_SHORTFALL_FACTOR = 16.0
TRACKING_TARGET_OFFSET = 0.12
# Setpoint boost: a user setpoint move that asks for at least this much more
# (the evening drop from 24 to 22 degC in cool) sends the strongest speed at
# once and keeps it until the room is back within the deadband. The 8d7bccd
# controller got there because it was already overcooling the room; a model
# that holds the band saw a 2 degC demand as a few ranks' worth of gain and,
# with a profile still unknown or a step law in force, climbed one rung at a
# time -- 20 to 40 minutes later on some evening descents of the bench.
SETPOINT_BOOST_DEMAND = 1.0  # degC
# Geometric growth of relative power draw per fan-mode rank. ~6**(1/3) so a
# 4-mode ladder reproduces the legacy [1.0, 1.5, 3.0, 6.0] power scaling while
# extending naturally to any number of modes.
MODE_POWER_RATIO = 1.82
URGENCY_SENSITIVITY = 2.0

# The configured min_interval is a floor; once the dead time is trusted the
# effective dwell before a fan change is raised toward it (you cannot observe a
# change's effect faster than the dead time, so changing sooner just invites
# oscillation). The rise is capped at this factor x the configured floor so a
# spuriously large learned dead time cannot stall the controller.
MAX_ADAPTIVE_INTERVAL_FACTOR = 3.0

# How many recorded response events the dead time must rest on before it is
# allowed to raise the change interval above the configured floor.
#
# Deliberately NOT gated on ``ThermalLearning.is_ready()``, which counts *slope*
# samples against MIN_SAMPLES_LEARNING. That global counter lags far behind the
# thing actually being asked about here: on a 24 h production trace every
# per-mode profile was learned and the dead time was well established at
# 17.5-28.5 min, yet is_ready() stayed false the whole time, so the interval sat
# at its 10-minute floor and the controller kept re-deciding roughly twice per
# dead time -- acting before it could measure. `_compute_confidence` already
# carries the same lesson in its own docstring. Room sensors with coarse
# resolution (0.2 degC steps are common) make slope samples accumulate slowly
# enough that is_ready() can stay false ~indefinitely, so it is the wrong gate.
#
# A handful of events is enough: this only ever raises a dwell time, the
# emergency-escalation path (DEAD_TIME_ESCALATION_GROWTH) can still bypass the
# lock when comfort is actually degrading, and the factor above caps the rise.
MIN_RESPONSE_EVENTS_FOR_ADAPTIVE_INTERVAL = 5

# The dead-time lock above has no visibility into whether the current fan mode
# is actually holding comfort — a misjudged step (e.g. a multi-rank drop) can
# leave the room drifting away from target for the full adaptive interval with
# no escape. A static error threshold does not fit every deadband/system, so
# instead this tracks how much the comfort error has *grown* since the fan
# last changed (comparing against the error at that moment) — a direct read of
# the room's actual trajectory rather than an arbitrary absolute cutoff. Past
# this much growth, an *escalation only* (never a step-down) is allowed to
# bypass the lock.
DEAD_TIME_ESCALATION_GROWTH = 0.15  # degC, floor of the growth threshold
# A room sensor quantised in 0.2 degC steps crossed the 0.15 threshold with a
# single step: one reading triggered an escalation that bypassed the min
# interval, the hysteresis, the climb guard and the learning hold (with a drift
# of 0.2 degC/h a hold survived 43 % of the time). The threshold is therefore
# max(DEAD_TIME_ESCALATION_GROWTH, ESCALATION_RESOLUTION_FACTOR x sensor
# resolution) -- 0.30 for a 0.2 degC sensor -- and it must be exceeded on
# ESCALATION_CONFIRM_CYCLES consecutive cycles, unless the comfort error is
# already past MULTI_RANK_JUMP_ERROR (a real recovery escalates at once).
ESCALATION_RESOLUTION_FACTOR = 1.5
ESCALATION_CONFIRM_CYCLES = 2

# Sensor resolution, auto-detected as the smallest non-zero change between two
# consecutive readings over the last SENSOR_RESOLUTION_WINDOW cycles, bounded to
# [SENSOR_RESOLUTION_MIN, SENSOR_RESOLUTION_MAX]. SENSOR_RESOLUTION_DEFAULT is
# used until SENSOR_RESOLUTION_MIN_STEPS changes have been seen.
SENSOR_RESOLUTION_DEFAULT = 0.2
SENSOR_RESOLUTION_MIN = 0.05
SENSOR_RESOLUTION_MAX = 0.5
SENSOR_RESOLUTION_WINDOW = 288  # one day of 5-minute cycles
SENSOR_RESOLUTION_MIN_STEPS = 3

# --- Exploration: give an unmeasured speed the time it needs to be measured ---
# The learning gate only accepts slope samples once a fan mode has been active
# for MIN_ESTABLISHED_RATIO x dead_time, while the change gate above re-opens at
# 1 x dead_time. A speed with no measured profile could therefore be left before
# its first sample was recordable -- and a speed that is never measured is never
# credible on cost, so it is never chosen again: a loop closed on itself. While
# the current speed has no measured profile, the dwell is raised to the learning
# gate plus this much time for samples to land. In minutes, not control cycles:
# VTherm recomputes the slope on sensor events, so the sampling rate is the
# room sensor's, whatever cadence the controller is driven at. Comfort keeps its
# escape hatches: the emergency escalation (error growing past
# DEAD_TIME_ESCALATION_GROWTH) and its mirror for overshoot (see
# _learning_hold_active) both release the hold.
LEARNING_HOLD_EXTRA_MINUTES = 10.0

# Rank jumps toward a speed *above* the current one may not skip over an
# intermediate rung that has no measured profile and looks viable (positive
# estimated slope): that rung must be tried first, since it can only ever be
# measured under load and load is exactly what a rising error means. Comfort
# overrides the rule: it does not apply once the room is out of the band on the
# short side (MPCController.out_of_band_error) nor on an emergency escalation.
# A comfort error beyond MULTI_RANK_JUMP_ERROR (a setpoint step -- the evening
# pre-cool on the production trace runs at +1.7 degC and belongs on the
# strongest speed at once) also confirms the escalation without waiting. Measured on 23 days of production: 26 of 29 climbs to the top
# speed came straight from the two weakest ones.
MULTI_RANK_JUMP_ERROR = 1.0  # degC

# --- Cold start -------------------------------------------------------------
# While no speed of the HVAC mode has a profile at all (neither measured nor
# seeded), the simulation would only compare guesses. The industry's rule is
# used instead: a step law on the comfort error, one rank per
# STEP_LAW_ERROR_PER_RANK beyond the deadband, never down while short, one rank
# down when past the deadband on the other side. The usual gates (min
# interval, learning hold, escalation) still apply, and the speeds it visits
# are what the first profiles are learned from.
STEP_LAW_ERROR_PER_RANK = 0.3  # degC

# --- Exploration strategies ---------------------------------------------------
# The guards above keep an unmeasured speed long enough to be measured, but only
# once the cost has chosen it -- and a cost driven by estimates seldom chooses a
# speed nobody measured. Three strategies create the visits:
#
# S1, opportunistic downward probe (on by default, option exploration_probe):
# while the room holds inside the deadband in an established regime, with a
# small disturbance bias, step one rank down to a weaker speed that has no
# measured profile and has not been probed for PROBE_INTERVAL_HOURS. The learning
# hold then keeps it for its measurement; the probe is abandoned as soon as the
# comfort error exceeds deadband + sensor resolution. Worst case: deadband + one
# sensor step of drift for the length of a hold, a few times a day -- and the
# speed gets measured near equilibrium, where it would serve.
PROBE_INTERVAL_HOURS = 6.0
PROBE_MAX_BIAS = 0.1  # degC/h
#
# S2, information bonus (off by default, option exploration_ucb): inside the
# deadband each candidate's cost is lowered by INFO_BONUS / sqrt(1 + n), n its
# measured regime in sampling intervals, so a poorly measured speed wins when
# the predicted trajectories are close. Diffuse and implicit. Sized to beat the
# in-band hysteresis for one rank (0.6) between an unmeasured speed and one with
# two hours of measurements, not more.
INFO_BONUS = 1.0
#
# Thompson sampling (off by default, option thompson_sampling): each cycle every
# learned profile's representative slope is drawn from N(value, slope_sigma^2)
# before the ladder is made monotone, so a poorly known speed is sometimes
# credited with what it might do and gets tried, without any explicit rule.
#
# S3, measurement under load (off by default, option exploration_under_load):
# when a climb is decided outside a recovery, stop at the lowest unmeasured rung
# on the way that is predicted to make progress (its slope at the current error
# plus the bias is positive). Lengthens the recovery by about a dead time; the
# only way to measure a speed's gain is under load.

# --- Hold-equilibrium (economic) mode -------------------------------------
# When enabled, near the setpoint the controller matches fan output to the
# system's steady thermal production instead of collapsing to the lowest speed.
# Rationale: on a running heat pump the compressor draws the dominant power and
# keeps producing cold/heat regardless of fan speed, so the fan-rank penalty
# (which models fan watts) optimises the wrong term there. Holding the room flat
# with a steady speed avoids the drift-then-blast cycle and lets an inverter
# compressor modulate at high COP instead of short-cycling. A small, bounded cold
# undershoot is tolerated so the holding speed can slightly lead the load rather
# than lag it — this is what lets a discrete speed ladder actually hold.
# Enabled by default: on the 899 h production trace it shifted ~14% of time from
# `low` to a steady `med` hold and cut fan changes 357->313 with no change in
# predicted comfort (MAE T+10) or average cost. The feature is dormant whenever
# the error exceeds the deadband, so far-from-setpoint escalation is untouched.
HOLD_EQUILIBRIUM = True
HOLD_UNDERSHOOT_TOLERANCE = 0.3  # °C of free wrong-side undershoot inside the hold zone
HOLD_RANK_SCALE = 0.15  # shrink the fan-rank (energy) penalty to a tie-breaker in the zone

# Disturbance bias tracker
DISTURBANCE_EMA_ALPHA = 0.2
DISTURBANCE_DECAY = 0.85
MAX_DISTURBANCE_BIAS = 2.0

# Hysteresis margins, in the same per-step cost units as the thermal terms.
# Next to the tracking term a cost difference of 0.1 is ~0.01 degC of
# sustained error on the comfortable side: the margins only filter out ties.
# Stability comes from the guards (min interval, step-down hold, rank guards),
# which do not trade comfort for fewer changes. The under-target step-down
# margins keep their scale: they stop a step down while the room is short.
BASE_SWITCH_GAIN_MARGIN = 0.05
NEAR_TARGET_SWITCH_GAIN_MARGIN = 0.125
APPROACHING_TARGET_SWITCH_GAIN_MARGIN = 0.075
PHASE_SWITCH_MARGIN_BONUS = 0.05
STEP_SWITCH_MARGIN = 0.025
UNDER_TARGET_STEPDOWN_GAIN_MARGIN = 0.4
UNDER_TARGET_STEPDOWN_GAIN_PER_DEG = 1.0
UNDER_TARGET_SHORTFALL_RESERVE = 0.1

# Guard against jumping straight to a fan mode more than one rank below the
# current one when that candidate's own learned profile shows it cannot
# sustain progress (net effective slope <= 0 at the reference error). The
# cost-based forecast cannot be trusted for this: during the dead-time-blind
# window (see sim_horizon below) every candidate's near-term trajectory is
# dominated by the *current* mode's momentum, not the candidate's own
# behaviour, so a weak mode can look deceptively good right up until the
# switch is committed. Adjacent-rank switches are left untouched — this only
# blocks multi-rank plunges to a mode with no track record of holding: a speed
# with no profile, or a partial one, has no such record either. And while the
# room is short of the setpoint every step down is one rank at a time: on the
# bench a 4-rank plunge from the strongest speed, decided on the momentum of a
# hot start, left the room 0.4 degC warm for an hour.
MIN_VIABLE_MULTI_RANK_STEPDOWN_SLOPE = 0.0

# Prediction horizon past the dead time, in minutes (see sim_horizon in
# evaluate()). With the costs normalised per step, the horizon no longer scales
# them, it only decides how far ahead a trajectory is judged. At 30 minutes the
# cheap speed that drifts out of the band only after half an hour always beat
# the one that holds the band at equilibrium, and the controller alternated
# low/high around a medium that would have held (closed-loop plant: medium
# 1-26 % of the time); at 60 it holds.
DEFAULT_HORIZON_MINUTES = 60

# Integration step of the predicted temperature trajectory, in minutes. This is a
# numerical-accuracy choice and is deliberately independent of how often the
# controller is actually invoked: the two used to share one constant only because
# both happened to be 2 minutes. Once the control cadence became VTherm's
# ``cycle_min`` (5 minutes by default), reusing it here coarsened the 30-minute
# horizon from 15 steps to 6, which changed which fan mode won on cost -- in the
# dead-time escalation scenario the coarse grid made a too-weak `low` look
# adequate, so the controller had nothing to escalate to. How finely we predict
# and how often we act are separate concerns; keep this fine.
SIMULATION_STEP_MINUTES = 2

# First-order lag applied to the predicted thermal output at each simulation
# step: the room's response ramps toward the candidate's slope rather than
# snapping to it, so a fan change is not modelled as instantaneous. 0 would
# freeze the trajectory at the current slope, 1 would remove the ramp entirely.
THERMAL_POWER_BLEND = 0.45

# Capacity spacing between adjacent fan speeds, used when a profile's own
# estimate is discarded for violating the strength order (see
# build_monotone_slopes). Collapsing the rejected speed onto its neighbour's
# value would leave the MPC unable to tell them apart thermally, so the only
# remaining tie-breaker would be the energy term — which always prefers the
# weaker rank. That starves the stronger speed of samples, which keeps its
# profile thin, which keeps it being rejected: a self-reinforcing trap. Placing
# it one geometric step away instead keeps the ladder ordered *and* separated.
# Calibrated on the production ladder, whose measured ratios between adjacent
# speeds are 2.08 (med->high) and 1.76 (high->superhigh), geometric mean ~1.9.
# Deliberately a separate constant from MODE_POWER_RATIO: that one models
# electrical draw (~RPM^3), this one thermal delivery (~airflow), and they
# should be tunable independently even though they happen to sit close together.
LADDER_CAPACITY_RATIO = 1.8

# Multiplicative spacing collapses around zero (0 / anything is still 0), which
# would reintroduce the very equality the ratio exists to avoid. Below this much
# separation, fall back to an absolute step.
MIN_LADDER_SEPARATION = 0.05  # degC/h
# Combined standard deviations by which a stronger speed must read below a weaker
# one before the configured order is questioned (see _warn_if_unordered).
ORDER_WARNING_SIGMAS = 2.0


@dataclass(slots=True)
class ModeSimulation:
    """One candidate fan-mode simulation over the MPC horizon."""

    fan_mode: str
    total_cost: float
    predicted_temp_10m: float
    predicted_temp_30m: float
    known_profile: bool


@dataclass(slots=True)
class _Cycle:
    """What one evaluate() call has established before any speed is compared.

    Built once by ``MPCController._prepare_cycle`` and only read afterwards.
    ``current_error`` is the comfort error against the user's setpoint
    (positive = short), ``error_growth`` its growth since the last fan change,
    and ``change_allowed`` whether the min interval (raised by the learning
    hold) has elapsed, before the exceptions the change gates may grant.
    """

    current_temp: float
    comfort_target: float
    hvac_mode: str
    fan_modes: list[str]
    active_fan: str
    current_index: int
    current_effective_slope: float
    current_mode_slope: float
    current_error: float
    minutes_since_change: float
    dead_time: float
    phase: str
    monotone_slopes: dict[str, float]
    learned_models: dict[str, tuple[float, tuple[float, float, float | None]]]
    error_growth: float
    escalation: bool
    effective_min_interval: float
    learning_hold: bool
    probe_abandoned: bool
    change_allowed: bool


@dataclass(slots=True)
class _Selection:
    """The speed being chosen and why, refined by each selection step in turn.

    ``slopes`` maps each speed to the ``(slope, known_profile)`` it was
    simulated with; ``gain_reference`` is the simulation whose cost justifies a
    move the rank guards reduced to one rank (the blocked optimum).
    """

    simulations: list[ModeSimulation]
    slopes: dict[str, tuple[float, bool]]
    known_profiles: int
    worst_spread: float
    current: ModeSimulation
    best: ModeSimulation
    overshoot: bool
    change_allowed: bool
    gain_reference: ModeSimulation | None = None
    blocked_note: str = ""
    selection_note: str = ""
    exploration_note: str = ""
    cold_start: bool = False


class MPCController:
    """Background-only learned model + MPC-lite scaffold."""

    def __init__(
        self,
        *,
        learning: ThermalLearning,
        deadband: float,
        min_interval: int,
        fan_modes: list[str] | None = None,
        horizon_minutes: int = DEFAULT_HORIZON_MINUTES,
        cycle_minutes: int = DEFAULT_CYCLE_MINUTES,
        exploration_probe: bool = True,
        exploration_ucb: bool = False,
        exploration_under_load: bool = False,
        thompson_sampling: bool = False,
        rng: random.Random | None = None,
    ) -> None:
        self._learning = learning
        self._thompson_sampling = thompson_sampling
        self._rng = rng or random.Random()
        self._exploration_probe = exploration_probe
        self._exploration_ucb = exploration_ucb
        self._exploration_under_load = exploration_under_load
        # (fan_mode, hvac_mode) of the downward probe in progress, if any.
        self._active_probe: tuple[str, str] | None = None
        self._deadband = deadband
        self._min_interval = min_interval
        self._fan_modes = fan_modes
        self._horizon_minutes = horizon_minutes
        self._cycle_minutes = cycle_minutes
        self._disturbance_bias = 0.0
        self._error_at_lock_start: float | None = None
        # Consecutive cycles the comfort error has grown past the escalation
        # threshold since the last change, and the minutes_since_change of the
        # last one counted (a second evaluate() in the same cycle is not a cycle).
        self._growth_breaches = 0
        self._last_breach_minutes: float | None = None
        # Sensor-resolution detector: non-zero changes between consecutive readings.
        self._last_reading: float | None = None
        self._reading_steps: deque[float] = deque(maxlen=SENSOR_RESOLUTION_WINDOW)
        # Minutes the reading has not changed (see _bounded_slope), and when it
        # last changed (epoch seconds) when evaluate() is given the time.
        self._unchanged_minutes = 0.0
        self._reading_since: float | None = None
        # Setpoint-drop detection works on the *user's* setpoint, cycle to cycle
        # (see _track_setpoint): the comfort setpoint and HVAC mode seen last,
        # and whether a genuine drop is still being followed.
        self._last_comfort_target: float | None = None
        self._last_comfort_hvac_mode: str | None = None
        self._setpoint_drop_active = False
        # Setpoint boost (see SETPOINT_BOOST_DEMAND): armed by a user move that
        # asks for more, cleared once the room is back within the deadband.
        self._setpoint_boost_active = False
        # Demand added by a user setpoint move this cycle (degC, 0 if none).
        self._demand_raised = 0.0
        # Values every payload of the current evaluate() carries (comfort error,
        # regulation offset...), whichever return path it leaves by.
        self._cycle_extras: dict[str, Any] = {}
        # Snapshot of what every candidate slope resolved to on the last
        # evaluate() call: {hvac_mode, slopes: {fan_mode: (slope, is_learned)}}.
        # Lets diagnostics show the live rank-scaled estimate a not-yet-learned
        # profile is actually being evaluated at, instead of just "unknown".
        self._last_mode_slopes: dict[str, Any] | None = None

    @property
    def fan_modes(self) -> list[str] | None:
        """Return the currently known fan modes."""
        return self._fan_modes

    @fan_modes.setter
    def fan_modes(self, modes: list[str] | None) -> None:
        """Update the available fan modes.

        Fan modes are assumed ordered weakest-to-strongest.  A warning is
        logged when learned profiles are available and their slopes violate
        this ordering, which usually indicates a configuration issue.
        """
        self._fan_modes = modes
        if modes and len(modes) >= 2:
            self._warn_if_unordered(modes)

    def _warn_if_unordered(self, modes: list[str]) -> None:
        """Log a warning when learned slopes don't match the assumed mode ordering.

        Checks every hvac mode (not just heating — a cooling-only install would
        otherwise never be checked) and skips profiles that aren't learned yet
        instead of giving up at the first one, so a partially-learned ladder is
        still validated on the profiles that do exist.

        Two profiles are compared at the same comfort error, the largest both
        were measured at: a partial profile is only known near the setpoint,
        where every speed reads ~0 degC/h, and says nothing against one evaluated
        1 degC away. The gap must also exceed what their uncertainty explains.
        """
        for hvac_mode in PROFILE_HVAC_MODES:
            prev_mode: str | None = None
            prev_fit: ProfileFit | None = None
            for mode in modes:
                fit = self._learning.get_mode_fit(mode, hvac_mode)
                if fit is None:
                    continue  # not learned yet — skip, keep checking the others
                if prev_fit is not None and self._is_credibly_weaker(fit, prev_fit):
                    error = min(fit.reference_error, prev_fit.reference_error)
                    _LOGGER.warning(
                        "Fan modes may not be ordered weakest-to-strongest for %s: "
                        "'%s' (%.2f C/h) is learned as weaker than '%s' (%.2f C/h). "
                        "If the order is wrong, set it explicitly in the integration options",
                        hvac_mode,
                        mode,
                        fit.slope_at(error),
                        prev_mode,
                        prev_fit.slope_at(error),
                    )
                    break
                prev_mode, prev_fit = mode, fit

    @staticmethod
    def _is_credibly_weaker(fit: ProfileFit, reference: ProfileFit) -> bool:
        """True when *fit* is below *reference* at their common error by more than noise."""
        error = min(fit.reference_error, reference.reference_error)
        noise = ORDER_WARNING_SIGMAS * math.hypot(fit.slope_sigma or 0.0, reference.slope_sigma or 0.0)
        return reference.slope_at(error) - fit.slope_at(error) > max(MIN_LADDER_SEPARATION, noise)

    @property
    def learning(self) -> ThermalLearning:
        """Return the ThermalLearning instance used by this controller."""
        return self._learning

    def get_live_mode_slope(self, fan_mode: str, hvac_mode: str) -> tuple[float, bool] | None:
        """Return ``(slope, is_learned)`` as used on the last evaluate() call.

        For a profile with fewer than ``MIN_MODE_PROFILE_SAMPLES``,
        :meth:`ThermalLearning.get_mode_effective_slope` reports ``None`` --
        correctly, since there is no *measured* value yet -- but the MPC does not
        simply skip that candidate: every cycle it substitutes a live estimate,
        scaled by rank from whichever fan is currently running (see
        ``_get_mode_slope``). That estimate is what actually drives cost
        comparisons and step-down decisions for an unlearned speed, so it is
        surfaced here for diagnostics rather than only ever showing "unknown".

        Returns None when no cycle has evaluated this ``hvac_mode`` yet, or when
        the last cycle evaluated a different one (only one hvac_mode is live at a
        time, so a "heat" profile has nothing to show while only "cool" has run).
        """
        if self._last_mode_slopes is None or self._last_mode_slopes["hvac_mode"] != hvac_mode:
            return None
        return self._last_mode_slopes["slopes"].get(fan_mode)

    def notify_fan_change(self) -> None:
        """Tell the controller the fan mode just changed (by us or externally).

        The comfort-error baseline used by the emergency escalation is
        re-snapshotted on the next evaluate() call. Relying on
        ``minutes_since_change < cycle_minutes`` alone to detect a fresh hold was
        fragile: the first cycle after a change lands within milliseconds of
        that bound, and a cycle skipped for missing inputs keeps a stale
        baseline for the whole hold.
        """
        self._error_at_lock_start = None
        self._growth_breaches = 0
        self._last_breach_minutes = None

    @property
    def sensor_resolution(self) -> float:
        """Return the room sensor's resolution (degC), auto-detected.

        The smallest non-zero change between two consecutive readings seen over
        the last SENSOR_RESOLUTION_WINDOW cycles, bounded to [0.05, 0.5];
        SENSOR_RESOLUTION_DEFAULT (0.2) until SENSOR_RESOLUTION_MIN_STEPS
        changes have been seen.
        """
        if len(self._reading_steps) < SENSOR_RESOLUTION_MIN_STEPS:
            return SENSOR_RESOLUTION_DEFAULT
        return min(SENSOR_RESOLUTION_MAX, max(SENSOR_RESOLUTION_MIN, min(self._reading_steps)))

    @property
    def escalation_threshold(self) -> float:
        """Return how much the comfort error may grow since a change before escalating."""
        return max(DEAD_TIME_ESCALATION_GROWTH, ESCALATION_RESOLUTION_FACTOR * self.sensor_resolution)

    @property
    def out_of_band_error(self) -> float:
        """Comfort error past which the room is plainly out of the band on the short side.

        Half a sensor step beyond the deadband: the first reading past the band
        edge. From there comfort overrides the exploration rules -- the climb
        no longer has to try an unmeasured intermediate speed first, and the
        learning hold no longer keeps a speed for its measurement.
        """
        return self._deadband + 0.5 * self.sensor_resolution

    def _observe_reading(self, current_temp: float, now: float | None = None) -> None:
        """Feed the sensor-resolution detector with this cycle's temperature.

        With *now* (epoch seconds) the time the reading has been unchanged is
        measured on the clock: VTherm runs a cycle on every room and outdoor
        sensor event and the force_fan service runs one at once, so counting
        cycle_minutes per call made a burst of calls look like half an hour of
        silence and clamped the observed slope. Without it (offline benches
        driving evaluate() once per simulated cycle), each call counts as one
        control cycle.
        """
        if self._last_reading is not None:
            step = round(abs(current_temp - self._last_reading), 3)
            if step > 0.001:
                self._reading_steps.append(step)
                self._unchanged_minutes = 0.0
                self._reading_since = now
            elif now is None:
                self._unchanged_minutes += self._cycle_minutes
            elif self._reading_since is not None:
                self._unchanged_minutes = max(0.0, (now - self._reading_since) / 60.0)
        else:
            self._reading_since = now
        self._last_reading = current_temp

    def _bounded_slope(self, vtherm_slope: float) -> float:
        """Bound VTherm's slope by what an unchanged reading allows.

        VTherm recomputes its slope only when the sensor publishes, so a room
        that has stopped moving keeps the slope of its last step for hours. A
        reading unchanged for t minutes means the room moved less than one
        sensor step in that time: |slope| < resolution / t.
        """
        if self._unchanged_minutes <= 0:
            return vtherm_slope
        limit = self.sensor_resolution * 60.0 / self._unchanged_minutes
        return max(-limit, min(limit, vtherm_slope))

    def _escalation_confirmed(self, growth: float, current_error: float, minutes_since_change: float) -> bool:
        """True when the comfort error has grown past the threshold for long enough.

        The growth must exceed ``escalation_threshold`` on ESCALATION_CONFIRM_CYCLES
        consecutive cycles, unless the comfort error is already beyond
        MULTI_RANK_JUMP_ERROR. Counted once per cycle: a second evaluate() with
        the same ``minutes_since_change`` (a service refresh) does not count.
        """
        if growth <= self.escalation_threshold:
            self._growth_breaches = 0
            self._last_breach_minutes = None
            return False
        if self._last_breach_minutes is None or minutes_since_change - self._last_breach_minutes >= 1.0:
            self._growth_breaches += 1
            self._last_breach_minutes = minutes_since_change
        return self._growth_breaches >= ESCALATION_CONFIRM_CYCLES or current_error > MULTI_RANK_JUMP_ERROR

    def _dead_time_is_trusted(self, hvac_mode: str = "unknown") -> bool:
        """True when *hvac_mode*'s learned dead time rests on enough real response events.

        See MIN_RESPONSE_EVENTS_FOR_ADAPTIVE_INTERVAL for why this is not
        ``ThermalLearning.is_ready()``: that flag counts slope samples, which
        answers a different question and lags so far behind that the adaptive
        interval could never engage on a coarse room sensor.

        Counted per mode, like the dead time itself: five heating events say
        nothing about the cooling lag, and a dead time that only exists through
        the pooled fallback must not unlock the adaptive interval.
        """
        return self._learning.response_event_count(hvac_mode) >= MIN_RESPONSE_EVENTS_FOR_ADAPTIVE_INTERVAL

    def get_effective_timeout(self, hvac_mode: str = "unknown") -> float:
        """Return the adaptive advisory timeout (diagnostic only).

        This value is surfaced in sensors and the data-collection CSV to show how
        long the controller would wait before forcing a re-evaluation; it does not
        gate any control decision (that is the job of ``min_interval``). Until the
        dead time is trusted it falls back to the default dead time scaled by the
        safety factor.
        """
        if self._dead_time_is_trusted(hvac_mode):
            learned_dead_time = self._learning.get_dead_time(hvac_mode)
            return max(self._min_interval, learned_dead_time * DEAD_TIME_SAFETY_FACTOR)
        return DEFAULT_DEAD_TIME * DEAD_TIME_SAFETY_FACTOR

    def _effective_min_interval(self, dead_time: float, hvac_mode: str = "unknown") -> float:
        """Return the minimum dwell (minutes) before a fan change is allowed.

        The configured ``min_interval`` is a floor. Once the dead time is trusted
        the effective dwell is raised toward it — changing the fan faster than the
        dead time means acting before the previous change's effect can be
        observed, a guaranteed source of oscillation. The rise is capped at
        ``MAX_ADAPTIVE_INTERVAL_FACTOR`` × the configured floor so a spuriously
        large learned dead time cannot make the controller sluggish. Urgent
        overrides (setpoint drop, window/defrost/idle) are handled before this
        gate, so they are never blocked by a long adaptive interval.
        """
        if not self._dead_time_is_trusted(hvac_mode):
            return float(self._min_interval)
        capped = min(dead_time, self._min_interval * MAX_ADAPTIVE_INTERVAL_FACTOR)
        return max(float(self._min_interval), capped)

    @property
    def disturbance_bias(self) -> float:
        """Return the current disturbance bias estimate (°C/h)."""
        return self._disturbance_bias

    def evaluate(
        self,
        *,
        current_temp: float,
        target_temp: float,
        vtherm_slope: float,
        hvac_mode: str,
        current_fan: str | None,
        is_window_open: bool = False,
        is_defrost_active: bool = False,
        is_hvac_idle: bool = False,
        minutes_since_change: float = 0.0,
        minutes_in_regime: float | None = None,
        user_target_temp: float | None = None,
        now: float | None = None,
    ) -> dict:
        """Evaluate the best fan mode for the current cycle.

        ``now`` (epoch seconds) is the time of this call; the feature manager
        passes it, see _observe_reading for why.

        ``minutes_in_regime`` is the time since the thermal regime started: the
        last fan change, the manager's first cycle or the entry into the HVAC
        mode, whichever is latest. It sets the phase; the change interval keeps
        counting from the fan change. None: the fan change is the only start known.

        ``target_temp`` is the setpoint VTherm sends to the underlying (its
        ``regulated_target_temperature``) and ``user_target_temp`` the user's own
        (``target_temperature``). Comfort -- the cost, the deadband, the
        escalation, the learning hold, the setpoint drop -- is judged against the
        user's setpoint: the regulated one drifts with VTherm's auto-regulation
        (0.6 degC below the user's in median on the production trace while the
        strongest speed ran), and regulating the fan on it chased that drift.
        When ``user_target_temp`` is None, ``target_temp`` is used for both.

        The decision is made in steps, each a method of its own:

        1. :meth:`_prepare_cycle` -- errors, dead time, gates, bias update;
        2. the shortcuts that skip the optimisation: a disturbance
           (:meth:`_disturbed_payload`), a setpoint boost
           (:meth:`_boost_payload`), a setpoint drop (:meth:`_setpoint_drop_payload`);
        3. :meth:`_simulate_candidates` -- every speed over the horizon;
        4. :meth:`_apply_rank_guards` -- which moves the ladder allows;
        5. :meth:`_apply_change_gates` -- min interval, hysteresis, step-down hold;
        6. :meth:`_apply_exploration` -- measurement under load, probe;
        7. :meth:`_apply_cold_start` -- the step law while nothing is learned;
        8. :meth:`_decision_payload` -- status, reason, payload.
        """
        _LOGGER.debug(
            "MPC evaluate: hvac=%s current_temp=%.2f target=%.2f user_target=%s slope=%.3f current_fan=%s minutes_since_change=%.1f window_open=%s",
            hvac_mode,
            current_temp,
            target_temp,
            user_target_temp,
            vtherm_slope,
            current_fan,
            minutes_since_change,
            is_window_open,
        )
        comfort_target = user_target_temp if user_target_temp is not None else target_temp
        regulation_offset = (target_temp - user_target_temp) if user_target_temp is not None else None
        self._observe_reading(current_temp, now)
        self._cycle_extras = {"regulation_offset": regulation_offset, "sensor_resolution": self.sensor_resolution}

        # Only heat/cool have a defined comfort-error direction and learned profiles.
        if hvac_mode not in PROFILE_HVAC_MODES:
            self._last_comfort_target = None
            self._setpoint_drop_active = False
            self._setpoint_boost_active = False
            return self._payload(
                status="Idle",
                fan_mode=current_fan,
                reason=f"HVAC mode '{hvac_mode}' is not regulated",
                would_change_now="no",
            )

        fan_modes = self._fan_modes or ([] if current_fan is None else [current_fan])
        if not fan_modes:
            return self._payload(
                status="Unavailable",
                fan_mode=current_fan,
                reason="No fan modes available yet",
                would_change_now="no",
            )

        cycle = self._prepare_cycle(
            current_temp=current_temp,
            comfort_target=comfort_target,
            regulation_offset=regulation_offset,
            vtherm_slope=vtherm_slope,
            hvac_mode=hvac_mode,
            fan_modes=fan_modes,
            current_fan=current_fan,
            minutes_since_change=minutes_since_change,
            minutes_in_regime=minutes_since_change if minutes_in_regime is None else minutes_in_regime,
            is_window_open=is_window_open,
            is_defrost_active=is_defrost_active,
            is_hvac_idle=is_hvac_idle,
        )

        if is_window_open or is_defrost_active or is_hvac_idle:
            return self._disturbed_payload(cycle, is_window_open=is_window_open, is_defrost_active=is_defrost_active)

        if self._setpoint_boost_active and cycle.current_error <= self._deadband:
            self._setpoint_boost_active = False
        if self._setpoint_boost_active:
            return self._boost_payload(cycle)

        # Setpoint drop: when the user moves the setpoint far away (e.g. night
        # setpoint), there is no point running the full MPC cost optimisation --
        # the answer is always the lowest mode. Only a genuine move of the user's
        # setpoint qualifies (see _track_setpoint). A room that is merely past
        # the setpoint by as much, with no setpoint change, is an Overshoot: it
        # runs the normal selection, restricted to the lowest speed the guards
        # allow, and starts no learning cooldown.
        overshoot = False
        if cycle.current_error < THRESHOLD_TARGET_DROP:
            overshoot = not self._setpoint_drop_active
        else:
            self._setpoint_drop_active = False
        if cycle.current_error < THRESHOLD_TARGET_DROP and not overshoot:
            return self._setpoint_drop_payload(cycle)

        selection = self._simulate_candidates(cycle, overshoot)
        self._apply_rank_guards(cycle, selection)
        self._apply_change_gates(cycle, selection)
        self._apply_exploration(cycle, selection)
        self._apply_cold_start(cycle, selection)
        return self._decision_payload(cycle, selection)

    def _prepare_cycle(
        self,
        *,
        current_temp: float,
        comfort_target: float,
        regulation_offset: float | None,
        vtherm_slope: float,
        hvac_mode: str,
        fan_modes: list[str],
        current_fan: str | None,
        minutes_since_change: float,
        minutes_in_regime: float,
        is_window_open: bool,
        is_defrost_active: bool,
        is_hvac_idle: bool,
    ) -> _Cycle:
        """Establish what the cycle knows before any speed is compared.

        Updates the controller's own memory on the way, in this order: the
        setpoint tracker, the exploration probe, the escalation baseline and
        counter, and the disturbance bias.
        """
        active_fan = current_fan if current_fan in fan_modes else fan_modes[0]
        observed_slope = self._bounded_slope(vtherm_slope)
        current_effective_slope = -observed_slope if hvac_mode == "cool" else observed_slope
        current_error = self._temperature_error(current_temp, comfort_target, hvac_mode)
        self._cycle_extras["comfort_error"] = current_error
        self._track_setpoint(comfort_target, hvac_mode)
        # Mode-specific: a heat pump's heating lag and cooling lag are different
        # numbers, and this dead time drives the change gate, the phase split and
        # every candidate's change_delay. Omitting the argument pools both modes'
        # response events into one median. There is no robustness argument for
        # pooling here either -- get_dead_time() already falls back to the pooled
        # set on its own when the requested mode has no events yet.
        dead_time = self._learning.get_dead_time(hvac_mode)
        # The learning gate, the phase split and the learning hold use the dead
        # time capped at DEAD_TIME_MAX_FOR_GATE; the horizon and the adaptive
        # change interval keep the learned value.
        gate_dead_time = self.gate_dead_time(dead_time)
        if self._active_probe is not None and self._active_probe != (active_fan, hvac_mode):
            # The probed speed is no longer running (it was never applied, or
            # the probe already ended in a change): nothing left to abandon.
            if minutes_since_change >= self._cycle_minutes:
                self._active_probe = None
        # Snapshot the comfort error at the start of each hold so growth since
        # the fan last changed can be measured (see DEAD_TIME_ESCALATION_GROWTH).
        # notify_fan_change() clears the snapshot explicitly; the time-based
        # test remains as a fallback for callers that never notify.
        if minutes_since_change < self._cycle_minutes or self._error_at_lock_start is None:
            self._error_at_lock_start = current_error
            self._growth_breaches = 0
            self._last_breach_minutes = None
        error_growth = current_error - self._error_at_lock_start
        escalation = self._escalation_confirmed(error_growth, current_error, minutes_since_change)
        effective_min_interval = self._effective_min_interval(dead_time, hvac_mode)
        learning_hold_minutes = gate_dead_time * MIN_ESTABLISHED_RATIO + LEARNING_HOLD_EXTRA_MINUTES
        probe_abandoned = self._active_probe == (active_fan, hvac_mode) and current_error > self._deadband + self.sensor_resolution
        if probe_abandoned:
            self._active_probe = None
        learning_hold = not probe_abandoned and self._learning_hold_active(
            active_fan=active_fan,
            hvac_mode=hvac_mode,
            minutes_since_change=minutes_since_change,
            learning_hold_minutes=learning_hold_minutes,
            current_error=current_error,
            error_growth_since_change=error_growth,
        )
        if learning_hold:
            effective_min_interval = max(effective_min_interval, learning_hold_minutes)
        phase = self.detect_phase(minutes_in_regime, gate_dead_time)
        monotone_slopes = self.build_monotone_slopes(
            fan_modes,
            hvac_mode,
            error=current_error,
            regulation_offset=regulation_offset,
            sample=self._thompson_sampling,
        )
        current_mode_slope, current_known_profile = self._get_mode_slope(
            active_fan,
            hvac_mode,
            active_fan,
            current_effective_slope,
            fan_modes,
            monotone_slopes,
        )
        # Compare the observed slope against what the gap-dependent model expects
        # *at the current error*, not at the reference gap. This keeps the
        # disturbance bias clean: it only captures genuine external disturbances
        # (solar gain, occupancy) instead of the systematic variation of cooling
        # power with the distance to setpoint.
        current_shape = self._gap_shape(active_fan, hvac_mode, current_known_profile)
        # Learned profiles as (reference slope, gap shape), for the ladder
        # envelope: a learned speed is never modelled weaker than a weaker
        # learned speed at the same comfort error (see _ladder_floor).
        learned_models = {fm: (monotone_slopes[fm], self._gap_shape(fm, hvac_mode, True)) for fm in fan_modes if fm in monotone_slopes}
        current_floor = self._ladder_floor(fan_modes, fan_modes.index(active_fan), learned_models) if current_known_profile else ()
        expected_slope_now = self._enveloped_gap_slope(current_mode_slope, current_shape, current_floor, current_error)
        self._update_disturbance_bias(
            observed_effective_slope=current_effective_slope,
            expected_effective_slope=expected_slope_now,
            known_profile=current_known_profile,
            phase=phase,
            is_window_open=is_window_open,
            is_defrost_active=is_defrost_active,
            is_hvac_idle=is_hvac_idle,
            saturated=active_fan == fan_modes[-1] and current_error > self._deadband - 0.5 * self.sensor_resolution,
        )
        return _Cycle(
            current_temp=current_temp,
            comfort_target=comfort_target,
            hvac_mode=hvac_mode,
            fan_modes=fan_modes,
            active_fan=active_fan,
            current_index=fan_modes.index(active_fan),
            current_effective_slope=current_effective_slope,
            current_mode_slope=current_mode_slope,
            current_error=current_error,
            minutes_since_change=minutes_since_change,
            dead_time=dead_time,
            phase=phase,
            monotone_slopes=monotone_slopes,
            learned_models=learned_models,
            error_growth=error_growth,
            escalation=escalation,
            effective_min_interval=effective_min_interval,
            learning_hold=learning_hold,
            probe_abandoned=probe_abandoned,
            # An abandoned probe may climb back at once: the room left the band
            # because of a speed chosen for its information, not for comfort.
            change_allowed=probe_abandoned or minutes_since_change >= effective_min_interval,
        )

    def _shortcut_payload(self, cycle: _Cycle, *, status: str, fan_mode: str, reason: str) -> dict:
        """Return the payload of a decision taken without the optimisation."""
        return self._payload(
            status=status,
            fan_mode=fan_mode,
            reason=reason,
            would_change_now="yes" if status != "Disturbed" and cycle.active_fan != fan_mode else "no",
            dead_time=cycle.dead_time,
            known_profiles=self._count_known_profiles(cycle.fan_modes, cycle.hvac_mode),
            disturbance_bias=self._disturbance_bias,
        )

    def _disturbed_payload(self, cycle: _Cycle, *, is_window_open: bool, is_defrost_active: bool) -> dict:
        """Hold the current speed: a window, a defrost or an idle unit makes the room unreadable."""
        if is_window_open:
            reason = "Window open detected: MPC paused"
        elif is_defrost_active:
            reason = "Defrost active: MPC paused"
        else:
            reason = "HVAC idle: compressor off, MPC paused"
        return self._shortcut_payload(cycle, status="Disturbed", fan_mode=cycle.active_fan, reason=reason)

    def _boost_payload(self, cycle: _Cycle) -> dict:
        """The strongest speed until back within the band (see SETPOINT_BOOST_DEMAND)."""
        return self._shortcut_payload(
            cycle,
            status="Setpoint boost",
            fan_mode=cycle.fan_modes[-1],
            reason=f"Setpoint boost: the setpoint asks for more, {cycle.current_error:.1f}°C short, strongest speed until within the band",
        )

    def _setpoint_drop_payload(self, cycle: _Cycle) -> dict:
        """The lowest speed after a genuine move of the setpoint away from the demand."""
        return self._shortcut_payload(
            cycle,
            status="Setpoint drop",
            fan_mode=cycle.fan_modes[0],
            reason=f"Setpoint drop: setpoint moved away ({cycle.current_error:.1f}°C), minimum speed",
        )

    def _simulate_candidates(self, cycle: _Cycle, overshoot: bool) -> _Selection:
        """Simulate every speed over the horizon and start the selection on the current one."""
        fan_modes = cycle.fan_modes
        hvac_mode = cycle.hvac_mode
        simulations: list[ModeSimulation] = []
        known_profiles = 0
        worst_spread = 0.0

        # Monotone-enforced slope map (built in _prepare_cycle, before the current
        # mode's own slope was resolved): higher fan modes are never assigned a
        # lower slope than lower modes. Modes without a learned profile are absent
        # and fall back to an estimate anchored on their nearest learned neighbour.
        _LOGGER.debug(
            "MPC %s profiles: fan_mode_order=%s effective_slopes_used=%s",
            hvac_mode,
            fan_modes,
            {mode: round(slope, 3) for mode, slope in cycle.monotone_slopes.items()},
        )

        # Ensure the horizon is at least dead_time + base_horizon so that
        # any mode changes are simulated for at least a full default horizon (e.g. 30 minutes)
        # of their actual candidate slope, preventing the "dead-time blindness".
        sim_horizon = max(self._horizon_minutes, int(cycle.dead_time) + self._horizon_minutes)

        mode_slopes_snapshot: dict[str, tuple[float, bool]] = {}
        for fan_mode in fan_modes:
            mode_slope, known_profile = self._get_mode_slope(
                fan_mode,
                hvac_mode,
                cycle.active_fan,
                cycle.current_effective_slope,
                fan_modes,
                cycle.monotone_slopes,
            )
            if not known_profile and fan_mode != cycle.active_fan:
                mode_slope = self._bound_by_current(mode_slope, fan_modes.index(fan_mode), cycle.current_index, cycle.current_mode_slope)
            mode_slopes_snapshot[fan_mode] = (mode_slope, known_profile)
            mode_shape = self._gap_shape(fan_mode, hvac_mode, known_profile)
            mode_floor = self._ladder_floor(fan_modes, fan_modes.index(fan_mode), cycle.learned_models) if known_profile else ()
            sim = self._simulate_mode(
                current_temp=cycle.current_temp,
                target_temp=cycle.comfort_target,
                hvac_mode=hvac_mode,
                candidate_fan=fan_mode,
                current_effective_slope=cycle.current_effective_slope,
                candidate_mode_slope=mode_slope,
                candidate_mode_shape=mode_shape,
                candidate_floor=mode_floor,
                dead_time=cycle.dead_time,
                candidate_index=fan_modes.index(fan_mode),
                current_index=cycle.current_index,
                known_profile=known_profile,
                horizon_minutes=sim_horizon,
            )
            if self._exploration_ucb and abs(cycle.current_error) <= self._deadband:
                measured_intervals = self._learning.get_mode_measured_minutes(fan_mode, hvac_mode) / SAMPLE_INTERVAL_MINUTES
                sim.total_cost -= INFO_BONUS / math.sqrt(1.0 + measured_intervals)
            simulations.append(sim)
            known_profiles += int(known_profile)
            if known_profile:
                spread = self._learning.get_profile_spread(fan_mode, hvac_mode)
                if spread is not None:
                    worst_spread = max(worst_spread, spread)

        self._last_mode_slopes = {"hvac_mode": hvac_mode, "slopes": mode_slopes_snapshot}
        current_simulation = next(sim for sim in simulations if sim.fan_mode == cycle.active_fan)
        return _Selection(
            simulations=simulations,
            slopes=mode_slopes_snapshot,
            known_profiles=known_profiles,
            worst_spread=worst_spread,
            current=current_simulation,
            best=current_simulation,
            overshoot=overshoot,
            change_allowed=cycle.change_allowed,
        )

    def _skipped_unmeasured_rung(self, cycle: _Cycle, selection: _Selection, candidate_index: int) -> str | None:
        """Return the first viable-looking, unmeasured rung a climb to *candidate_index* would skip."""
        if candidate_index <= cycle.current_index + 1:
            return None
        if cycle.current_error > self.out_of_band_error or cycle.escalation:
            return None
        for rung in cycle.fan_modes[cycle.current_index + 1 : candidate_index]:
            rung_slope, _ = selection.slopes[rung]
            if rung_slope > 0 and not self._learning.has_measured_profile(rung, cycle.hvac_mode):
                return rung
        return None

    def _rank_move_capable(self, cycle: _Cycle, selection: _Selection, sim: ModeSimulation) -> bool:
        """True when the ladder guards allow moving from the current speed to *sim*'s."""
        candidate_index = cycle.fan_modes.index(sim.fan_mode)
        if candidate_index >= cycle.current_index:
            # Upward: never skip an intermediate speed that has not been
            # measured yet and looks able to do the job -- see
            # MULTI_RANK_JUMP_ERROR.
            return self._skipped_unmeasured_rung(cycle, selection, candidate_index) is None
        if cycle.current_index - candidate_index <= 1:
            return True
        # Short of the setpoint: one rank at a time. Otherwise only to a
        # speed whose own full profile shows it sustains progress (see
        # MIN_VIABLE_MULTI_RANK_STEPDOWN_SLOPE) -- or to any speed in an
        # Overshoot, a full degree past the setpoint, where losing ground
        # is the point. Deliberately no exception just past the band: a
        # room a few tenths warm descends one rank per decision (see the
        # blocked-drop step in _apply_rank_guards), each rank observed
        # before the next, rather than diving onto a speed that cannot hold it.
        if cycle.current_error > 0:
            return False
        raw_slope = self._learning.get_mode_effective_slope(sim.fan_mode, cycle.hvac_mode)
        if raw_slope is None or self._learning.is_profile_partial(sim.fan_mode, cycle.hvac_mode):
            return selection.overshoot
        return raw_slope > MIN_VIABLE_MULTI_RANK_STEPDOWN_SLOPE

    def _apply_rank_guards(self, cycle: _Cycle, selection: _Selection) -> None:
        """Pick the cheapest speed the ladder guards allow; in an Overshoot, the lowest one."""
        fan_modes = cycle.fan_modes
        current_index = cycle.current_index
        unfiltered_best = min(selection.simulations, key=lambda item: item.total_cost)
        eligible_simulations = [sim for sim in selection.simulations if self._rank_move_capable(cycle, selection, sim)]
        selection.best = min(eligible_simulations, key=lambda item: item.total_cost)

        if unfiltered_best.fan_mode != selection.best.fan_mode:
            blocked_index = fan_modes.index(unfiltered_best.fan_mode)
            if blocked_index > current_index:
                ranks = blocked_index - current_index
                rung = self._skipped_unmeasured_rung(cycle, selection, blocked_index)
                selection.blocked_note = f"Blocked {ranks}-rank jump to {unfiltered_best.fan_mode}: {rung} has no measured profile yet and must be tried first"
            else:
                ranks = current_index - blocked_index
                blocked_slope = self._learning.get_mode_effective_slope(unfiltered_best.fan_mode, cycle.hvac_mode)
                if cycle.current_error > 0:
                    selection.blocked_note = f"Blocked {ranks}-rank drop to {unfiltered_best.fan_mode}: short of the setpoint, one rank at a time"
                elif blocked_slope is None or self._learning.is_profile_partial(unfiltered_best.fan_mode, cycle.hvac_mode):
                    selection.blocked_note = f"Blocked {ranks}-rank drop to {unfiltered_best.fan_mode}: it has no full profile yet, one rank at a time"
                else:
                    selection.blocked_note = (
                        f"Blocked {ranks}-rank drop to {unfiltered_best.fan_mode}: its own profile ({blocked_slope:.2f}C/h) can't sustain progress, one rank at a time"
                    )
                if fan_modes.index(selection.best.fan_mode) >= current_index:
                    # The guard caps the step, it does not cancel it: the
                    # cheapest allowed speed can be the current one (two
                    # strong speeds nearly tied), which held superhigh an hour
                    # while every weaker speed was the optimum. Step one rank
                    # toward the optimum, judged on the optimum's gain.
                    selection.best = selection.simulations[current_index - 1]
                    selection.gain_reference = unfiltered_best

        if selection.overshoot:
            # The lowest speed the step-down guard lets us reach, not the cost
            # optimum: the room is a full degree past the setpoint already.
            selection.best = min(eligible_simulations, key=lambda item: fan_modes.index(item.fan_mode))

    def _apply_change_gates(self, cycle: _Cycle, selection: _Selection) -> None:
        """Hold the current speed unless the min interval, the hysteresis and the step-down hold let it go.

        The min interval yields to a setpoint that raised the demand and to a
        confirmed escalation, both upward only.
        """
        best = selection.best
        if best.fan_mode == cycle.active_fan:
            return
        best_index = cycle.fan_modes.index(best.fan_mode)
        if not selection.change_allowed:
            if best_index > cycle.current_index and self._demand_raised:
                # The user asked for more: the min interval protects the
                # measurement of the last change, not a decision made for a
                # setpoint that no longer exists.
                selection.selection_note = f"Setpoint raised the demand by {self._demand_raised:.1f}C: {best.fan_mode} bypasses the min interval"
                selection.change_allowed = True
            elif best_index > cycle.current_index and cycle.escalation:
                selection.selection_note = (
                    f"Emergency escalation to {best.fan_mode}: comfort error worsened by {cycle.error_growth:.2f}C since the change bypasses the min interval"
                )
                selection.change_allowed = True
            else:
                selection.selection_note = f"Min interval holds {cycle.active_fan} until a change is allowed"
                selection.best = selection.current
            return
        if selection.overshoot:
            return
        required_gain = self._required_switch_gain(
            current_error=cycle.current_error,
            phase=cycle.phase,
            candidate_index=best_index,
            current_index=cycle.current_index,
        )
        actual_gain = selection.current.total_cost - (selection.gain_reference or best).total_cost
        if actual_gain < required_gain:
            selection.selection_note = f"Hysteresis holds {cycle.active_fan}: {best.fan_mode} only improves by {actual_gain:.2f} < {required_gain:.2f}"
            selection.best = selection.current
            return
        hold_note = self._step_down_hold_note(
            candidate=best,
            active_fan=cycle.active_fan,
            hvac_mode=cycle.hvac_mode,
            target_temp=cycle.comfort_target,
            current_error=cycle.current_error,
            candidate_index=best_index,
            current_index=cycle.current_index,
            phase=cycle.phase,
        )
        if hold_note:
            selection.selection_note = hold_note
            selection.best = selection.current

    def _apply_exploration(self, cycle: _Cycle, selection: _Selection) -> None:
        """Measure an unmeasured rung on the way up (S3), or probe one rank down (S1)."""
        fan_modes = cycle.fan_modes
        hvac_mode = cycle.hvac_mode
        best_index = fan_modes.index(selection.best.fan_mode)
        # A climb that is not a recovery (escalation, > MULTI_RANK_JUMP_ERROR, overshoot).
        ordinary_climb = (
            selection.change_allowed and best_index > cycle.current_index and not (cycle.escalation or selection.overshoot or cycle.current_error > MULTI_RANK_JUMP_ERROR)
        )
        if self._exploration_under_load and ordinary_climb:
            for rung in fan_modes[cycle.current_index + 1 : best_index]:
                rung_slope, rung_known = selection.slopes[rung]
                rung_progress = self._gap_slope(rung_slope, *self._gap_shape(rung, hvac_mode, rung_known), cycle.current_error)
                if self._learning.has_measured_profile(rung, hvac_mode) or rung_progress + self._disturbance_bias <= 0:
                    continue
                selection.best = next(sim for sim in selection.simulations if sim.fan_mode == rung)
                selection.exploration_note = f"Measuring {rung} under load on the way to {fan_modes[best_index]}"
                break
        if (
            self._exploration_probe
            and selection.change_allowed
            and selection.best.fan_mode == cycle.active_fan
            and not selection.overshoot
            and (probe := self._probe_candidate(fan_modes, cycle.current_index, hvac_mode, cycle.current_error, cycle.phase)) is not None
        ):
            selection.best = next(sim for sim in selection.simulations if sim.fan_mode == probe)
            self._learning.record_probe(probe, hvac_mode)
            self._active_probe = (probe, hvac_mode)
            selection.exploration_note = f"Exploration probe: trying {probe}, which has no measured profile, while the room holds"
        if cycle.probe_abandoned:
            selection.exploration_note = f"Exploration probe abandoned: {cycle.current_error:.2f}C short of the setpoint"

    def _apply_cold_start(self, cycle: _Cycle, selection: _Selection) -> None:
        """Replace the choice by the step law while no speed of the HVAC mode has a profile."""
        selection.cold_start = selection.known_profiles == 0 and not selection.overshoot
        if not selection.cold_start:
            return
        active_fan = cycle.active_fan
        law_fan = self._step_law_fan(cycle.fan_modes, cycle.current_index, cycle.current_error)
        selection.selection_note = ""
        selection.exploration_note = ""
        if law_fan != active_fan and not selection.change_allowed and not (cycle.fan_modes.index(law_fan) > cycle.current_index and cycle.escalation):
            selection.selection_note = f"Min interval holds {active_fan} until a change is allowed"
            law_fan = active_fan
        elif law_fan != active_fan:
            selection.change_allowed = True
        selection.best = next(sim for sim in selection.simulations if sim.fan_mode == law_fan)
        selection.blocked_note = ""

    def _decision_payload(self, cycle: _Cycle, selection: _Selection) -> dict:
        """Return the payload of an optimised decision: status, reason and predictions."""
        best = selection.best
        confidence = self._compute_confidence(selection.known_profiles, len(cycle.fan_modes), cycle.phase, selection.worst_spread)
        would_change_now = "yes" if selection.change_allowed and best.fan_mode != cycle.active_fan else "no"
        status = "Ready" if confidence >= 0.5 else "Low confidence"
        if selection.overshoot:
            status = "Overshoot"
        _LOGGER.debug(
            "MPC candidates: %s",
            [
                (
                    sim.fan_mode,
                    round(sim.total_cost, 3),
                    round(sim.predicted_temp_10m, 2),
                    round(sim.predicted_temp_30m, 2),
                    sim.known_profile,
                )
                for sim in selection.simulations
            ],
        )
        current_error = cycle.current_error
        reason = f"MPC recommends {best.fan_mode}: cost={best.total_cost:.2f}, T+10={best.predicted_temp_10m:.2f}C, T+30={best.predicted_temp_30m:.2f}C"
        if selection.cold_start:
            reason = f"Cold start: no profile yet, step law on the comfort error ({current_error:+.2f}C) gives {best.fan_mode}"
        if selection.overshoot:
            reason = f"Overshoot: {-current_error:.1f}C past the setpoint without a setpoint change, lowest allowed speed | {reason}"
        for note in (selection.blocked_note, selection.selection_note, selection.exploration_note):
            if note:
                reason += f" | {note}"
        # Surface capacity saturation: strongest fan selected yet still well short
        # of target means the HVAC system is capacity-bound, not a control issue.
        if best.fan_mode == cycle.fan_modes[-1] and current_error > self._deadband:
            reason += f" | Saturated: max fan, {current_error:.1f}C from target (capacity-bound)"
        if abs(self._disturbance_bias) >= 0.05:
            reason += f" | Bias={self._disturbance_bias:+.2f}C/h"
        if not selection.change_allowed:
            reason += f" | Min interval active ({cycle.minutes_since_change:.1f}/{cycle.effective_min_interval:.1f} min)"
            if cycle.learning_hold:
                reason += f" | Learning hold: {cycle.active_fan} has no measured profile yet"

        return self._payload(
            status=status,
            fan_mode=best.fan_mode,
            reason=reason,
            predicted_10m=best.predicted_temp_10m,
            predicted_30m=best.predicted_temp_30m,
            cost=best.total_cost,
            confidence=confidence * 100.0,
            would_change_now=would_change_now,
            dead_time=cycle.dead_time,
            known_profiles=selection.known_profiles,
            disturbance_bias=self._disturbance_bias,
        )

    def _step_law_fan(self, fan_modes: list[str], current_index: int, current_error: float) -> str:
        """Return the speed the cold-start step law asks for (see STEP_LAW_ERROR_PER_RANK)."""
        if current_error > self._deadband:
            wanted = min(len(fan_modes) - 1, math.ceil((current_error - self._deadband) / STEP_LAW_ERROR_PER_RANK - 1e-9))
            return fan_modes[max(current_index, wanted)]
        if current_error < -self._deadband:
            return fan_modes[max(0, current_index - 1)]
        return fan_modes[current_index]

    def _gap_shape(self, fan_mode: str, hvac_mode: str, known_profile: bool) -> tuple[float, float, float | None]:
        """Return (gain, reference_error, error_max) of a candidate's gap model.

        An unknown profile is flat: no gain, the reference error, no envelope.
        """
        fit = self._learning.get_mode_fit(fan_mode, hvac_mode) if known_profile else None
        if fit is None:
            return 0.0, REFERENCE_SLOPE_ERROR, None
        return fit.gain, fit.reference_error, fit.error_max

    @staticmethod
    def gate_dead_time(dead_time: float) -> float:
        """Return the dead time used by the learning gate, the phase split and the hold.

        The learned value capped at DEAD_TIME_MAX_FOR_GATE (see const.py): with a
        coarse sensor the learned dead time is mostly the wait for the sensor's
        next step, and gating on it held every unmeasured speed for ~50 minutes.
        """
        return min(dead_time, DEAD_TIME_MAX_FOR_GATE) if dead_time > 0 else dead_time

    def _probe_candidate(self, fan_modes: list[str], current_index: int, hvac_mode: str, current_error: float, phase: str) -> str | None:
        """Return the speed an opportunistic downward probe should try now, or None.

        One rank below the current speed, when the room holds inside the
        deadband in an established regime with a small disturbance bias, that
        speed has no measured profile, and it was not probed in the last
        PROBE_INTERVAL_HOURS.
        """
        if current_index == 0 or abs(current_error) > self._deadband or phase != PHASE_ESTABLISHED:
            return None
        if abs(self._disturbance_bias) >= PROBE_MAX_BIAS:
            return None
        lower = fan_modes[current_index - 1]
        if self._learning.has_measured_profile(lower, hvac_mode):
            return None
        last = self._learning.last_probe_time(lower, hvac_mode)
        if last is not None and self._learning.now() - last < PROBE_INTERVAL_HOURS * 3600.0:
            return None
        return lower

    def _learning_hold_active(
        self,
        *,
        active_fan: str,
        hvac_mode: str,
        minutes_since_change: float,
        learning_hold_minutes: float,
        current_error: float,
        error_growth_since_change: float,
    ) -> bool:
        """True while the current speed should be kept so it can be measured.

        Applies only to a speed without a measured profile (seeded values do not
        count: they are what the user guessed, not what the room did), and only
        until the learning gate has had LEARNING_HOLD_EXTRA_MINUTES to record
        samples. Released when the room is out of the band on the short side
        (past out_of_band_error: comfort first, and a speed that leaves the
        room there has already told us what it can do) or overshooting *and*
        getting worse -- the downward mirror of the emergency escalation, which
        is evaluated separately and releases the hold upward.
        """
        if self._learning.has_measured_profile(active_fan, hvac_mode):
            return False
        if minutes_since_change >= learning_hold_minutes:
            return False
        if current_error > self.out_of_band_error or current_error < THRESHOLD_TARGET_DROP:
            return False
        overshooting_and_worsening = current_error < -self._deadband and error_growth_since_change < -self.escalation_threshold
        return not overshooting_and_worsening

    def _track_setpoint(self, comfort_target: float, hvac_mode: str) -> None:
        """Follow the user's setpoint from cycle to cycle to spot a genuine drop.

        A drop is a move of the setpoint *away from the room's demand* of at
        least ``|THRESHOLD_TARGET_DROP|`` between two cycles in the same HVAC
        mode: lower in heat, higher in cool. It arms the Setpoint-drop status,
        which lasts while the comfort error stays below THRESHOLD_TARGET_DROP
        (see evaluate()) and is cancelled by any setpoint move that asks for
        more. Comparing errors instead (the previous rule) fired on any room 1
        degC past the setpoint, and with the regulated setpoint as reference it
        fired on VTherm's own regulation drift: 27 % of the active time of the
        production trace was spent in a "Setpoint drop" no user had made.
        """
        previous = self._last_comfort_target
        previous_mode = self._last_comfort_hvac_mode
        self._last_comfort_target = comfort_target
        self._last_comfort_hvac_mode = hvac_mode
        self._demand_raised = 0.0
        if previous is None or previous_mode != hvac_mode:
            self._setpoint_boost_active = False
            return
        demand_change = (comfort_target - previous) if hvac_mode == "heat" else (previous - comfort_target)
        if demand_change >= self._deadband:
            self._demand_raised = demand_change
        if demand_change >= SETPOINT_BOOST_DEMAND - 1e-9:
            self._setpoint_boost_active = True
        elif demand_change < 0:
            self._setpoint_boost_active = False
        if demand_change <= THRESHOLD_TARGET_DROP + 1e-9:
            self._setpoint_drop_active = True
            _LOGGER.debug("MPC: setpoint moved away by %.2f°C, setpoint drop armed", -demand_change)
        elif demand_change > 0:
            self._setpoint_drop_active = False

    def _count_known_profiles(self, fan_modes: list[str], hvac_mode: str) -> int:
        """Return how many fan modes have a learned profile for this hvac mode.

        Used by the return paths that skip the simulation loop (pauses, setpoint
        drop), which is where ``known_profiles`` is otherwise left at its default
        of 0 -- reading as "the model lost its learning" in the CSV and in
        VTherm's own attributes, when nothing was lost and only the optimisation
        was skipped.
        """
        return sum(1 for fan_mode in fan_modes if self._learning.get_mode_effective_slope(fan_mode, hvac_mode) is not None)

    def _get_mode_slope(
        self,
        fan_mode: str,
        hvac_mode: str,
        current_fan: str,
        current_effective_slope: float,
        fan_modes: list[str],
        monotone_slopes: dict[str, float] | None = None,
    ) -> tuple[float, bool]:
        """Return the effective slope estimate for a candidate fan mode."""
        if monotone_slopes is not None and fan_mode in monotone_slopes:
            learned = monotone_slopes[fan_mode]
        else:
            learned = self._learning.get_mode_effective_slope(fan_mode, hvac_mode)
        if learned is not None:
            _LOGGER.debug(
                "MPC slope model: using learned profile for %s/%s = %.3f",
                hvac_mode,
                fan_mode,
                learned,
            )
            return learned, True

        if fan_mode == current_fan:
            # The speed that is running right now has no profile, but it has
            # something better for the next dead time: the slope the room is
            # actually showing. Flooring it at +0.2 degC/h modelled a speed that
            # was observably losing ground as one gaining it, and on a learned
            # dead time of 25 min that kept the controller on it until the room
            # was 2 degC off target.
            _LOGGER.debug(
                "MPC slope model: using observed slope for current unlearned %s/%s = %.3f",
                hvac_mode,
                fan_mode,
                current_effective_slope,
            )
            return current_effective_slope, False

        candidate_rank = fan_modes.index(fan_mode)
        if monotone_slopes:
            # Anchor on the nearest learned neighbour and step along the ladder,
            # rather than scaling the current speed's slope by rank ratio -- which
            # near equilibrium (slope ~0, floored to 0.2) rated every unlearned
            # speed at 0.04-0.16 degC/h against a learned 1.0 and made them all
            # look useless.
            anchor = min(monotone_slopes, key=lambda fm: abs(fan_modes.index(fm) - candidate_rank))
            anchor_rank = fan_modes.index(anchor)
            scaled = monotone_slopes[anchor]
            for _ in range(abs(candidate_rank - anchor_rank)):
                scaled = self._one_rank_stronger(scaled) if candidate_rank > anchor_rank else self._one_rank_weaker(scaled)
            _LOGGER.debug(
                "MPC slope model: using ladder estimate for %s/%s = %.3f (anchor=%s)",
                hvac_mode,
                fan_mode,
                scaled,
                anchor,
            )
            return scaled, False

        baseline_slope = max(current_effective_slope, 0.2)
        current_rank = fan_modes.index(current_fan) + 1
        scaled = baseline_slope * ((candidate_rank + 1) / max(current_rank, 1))
        _LOGGER.debug(
            "MPC slope model: using fallback for %s/%s = %.3f (baseline=%.3f current_fan=%s)",
            hvac_mode,
            fan_mode,
            scaled,
            baseline_slope,
            current_fan,
        )
        return scaled, False

    def _bound_by_current(self, slope: float, candidate_rank: int, current_rank: int, current_slope: float) -> float:
        """Keep an unlearned candidate's estimate on the right side of the current speed.

        The ladder estimate of an unlearned speed is anchored on the nearest
        learned profile, while the current speed may be modelled on what the
        room is observably doing. When the two disagree -- a learned superhigh,
        an unmeasured high observably losing ground -- the estimate rated every
        weaker unlearned speed as *better* than the speed running now, and once
        energy weighed in the controller stepped down to them while the room
        warmed. A weaker speed can do at most what the current one does, one
        ladder step less per rank; a stronger one at least that much more.
        """
        bound = current_slope
        if candidate_rank < current_rank:
            for _ in range(current_rank - candidate_rank):
                bound = self._one_rank_weaker(bound)
            return min(slope, bound)
        for _ in range(candidate_rank - current_rank):
            bound = self._one_rank_stronger(bound)
        return max(slope, bound)

    @staticmethod
    def _gap_slope(
        reference_slope: float,
        gain: float,
        reference_error: float,
        error_max: float | None,
        error: float,
    ) -> float:
        """Return the modelled effective slope at a given comfort error.

        ``reference_slope`` is the representative slope at ``reference_error``
        (a + b·e_ref, see ``ProfileFit.reference_error``) and ``gain`` is b, so
        the model at ``error`` is reference_slope + b·(error − e_ref). The error
        is floored at 0 (no driving force at/below setpoint) and capped at
        ``error_max``, the largest error the profile was measured at: the line
        is never extrapolated. The result is floored at 0 for a speed that
        moves the room toward target, so the gap term never projects active
        cooling/heating away from the setpoint -- but a *negative* reference
        slope is a speed known (learned, seeded or observed) to lose ground, and
        that loss must reach the simulator: flooring it to 0 made a seeded
        silent = -0.5 degC/h look neutral and an observed -0.3 look harmless. The
        additive disturbance bias is applied separately by the caller.
        """
        error = max(error, 0.0)
        if error_max is not None:
            error = min(error, max(error_max, 0.0))
        modelled = reference_slope + gain * (error - reference_error)
        return max(min(0.0, reference_slope), modelled)

    @staticmethod
    def _ladder_floor(
        fan_modes: list[str],
        index: int,
        learned_models: dict[str, tuple[float, tuple[float, float, float | None]]],
    ) -> tuple[tuple[float, tuple[float, float, float | None]], ...]:
        """Return the models of the learned speeds weaker than ``fan_modes[index]``.

        build_monotone_slopes orders the ladder at the reference error only.
        Each profile has its own gain, so away from it the lines can cross: a
        steep strong speed fitted on cold starts (superhigh: 0.19 + 0.68·e)
        under a flat weaker one (high: 0.49 at every error) was modelled at or
        past the setpoint as heating *less* than high, and the controller held
        superhigh while the room climbed 0.6 degC past the setpoint at
        +0.9 degC/h. Flooring each speed at its weaker neighbours' slope at the
        same error keeps the order everywhere; a tie then goes to the weaker
        speed on the rank cost.
        """
        return tuple(learned_models[fm] for fm in fan_modes[:index] if fm in learned_models)

    def _enveloped_gap_slope(
        self,
        reference_slope: float,
        shape: tuple[float, float, float | None],
        floor: tuple[tuple[float, tuple[float, float, float | None]], ...],
        error: float,
    ) -> float:
        """Return the gap slope at *error*, floored at the weaker learned speeds' (see _ladder_floor)."""
        slope = self._gap_slope(reference_slope, *shape, error)
        for weaker_slope, weaker_shape in floor:
            slope = max(slope, self._gap_slope(weaker_slope, *weaker_shape, error))
        return slope

    @staticmethod
    def detect_phase(minutes_since_change: float, dead_time: float) -> str:
        """Classify the response phase since the last fan change.

        Public because the feature manager gates slope-sample collection on the
        same phase: one clock for the controller and the learner, so a sample is
        never taken while the MPC still considers the room in its dead time.
        """
        effective_dead_time = DEFAULT_DEAD_TIME if dead_time <= 0 else dead_time
        if minutes_since_change < effective_dead_time:
            return PHASE_DEAD_TIME
        if minutes_since_change < effective_dead_time * DEAD_TIME_SAFETY_FACTOR:
            return PHASE_TRANSIENT
        return PHASE_ESTABLISHED

    @staticmethod
    def _one_rank_weaker(value: float) -> float:
        """Return a slope one ladder step below *value*, strictly smaller than it.

        Scaling is multiplicative so the step tracks the magnitude of the
        neighbour, but a positive slope shrinks toward zero while a negative one
        (a speed that loses ground) grows more negative — both mean "weaker".
        """
        scaled = value / LADDER_CAPACITY_RATIO if value > 0 else value * LADDER_CAPACITY_RATIO
        if value - scaled < MIN_LADDER_SEPARATION:
            scaled = value - MIN_LADDER_SEPARATION
        return scaled

    @staticmethod
    def _one_rank_stronger(value: float) -> float:
        """Return a slope one ladder step above *value*, strictly greater than it."""
        scaled = value * LADDER_CAPACITY_RATIO if value > 0 else value / LADDER_CAPACITY_RATIO
        if scaled - value < MIN_LADDER_SEPARATION:
            scaled = value + MIN_LADDER_SEPARATION
        return scaled

    def build_monotone_slopes(
        self,
        fan_modes: list[str],
        hvac_mode: str,
        *,
        error: float = 0.0,
        regulation_offset: float | None = None,
        sample: bool = False,
    ) -> dict[str, float]:
        """Return monotone-enforced slopes for all known profiles.

        Fan modes are assumed ordered from weakest to strongest, so learned
        slopes must be non-decreasing along that order. Modes without a learned
        profile are omitted — the caller falls back to a ladder estimate.

        The ladder is a weighted **isotonic regression** (pool-adjacent-
        violators) over the speed ranks, each profile weighing its effective
        sample size (a seed weighs MIN_MODE_PROFILE_SAMPLES). Two out-of-order
        neighbours are pooled at their weighted mean, so a 10-sample estimate
        barely moves a 1 000-sample one, and a consistent ladder is returned
        untouched.

        Pooled speeds -- and any two learned at exactly the same slope -- would
        then be thermally indistinguishable, and the energy term would always
        pick the weaker one, which starves the stronger of the samples it needs
        (F11). Inside such a block the heaviest profile keeps the block value
        and the others are **separated** one LADDER_CAPACITY_RATIO step per rank
        (respaced evenly when that would pass halfway to a neighbouring block).

        With a ``regulation_offset`` (raw, regulated minus user setpoint), each
        profile's value includes its fitted offset correction at that offset and
        comfort ``error`` -- zero unless the profile identified one (see
        ``ThermalLearning.get_mode_offset_correction``). With ``sample`` (Thompson
        sampling), each value is first drawn from N(value, slope_sigma^2).
        """
        values: list[float] = []
        weights: list[float] = []
        ranked: list[str] = []
        for fm in fan_modes:
            fit = self._learning.get_mode_fit(fm, hvac_mode)
            if fit is None:
                continue
            value = fit.intercept + fit.gain * fit.reference_error
            value += self._learning.get_mode_offset_correction(fm, hvac_mode, error, regulation_offset)
            if sample and fit.slope_sigma:
                value += self._rng.gauss(0.0, fit.slope_sigma)
            ranked.append(fm)
            values.append(value)
            weights.append(max(fit.effective_samples or float(MIN_MODE_PROFILE_SAMPLES), 1e-3))
        if not ranked:
            return {}

        # Weighted pool-adjacent-violators: blocks of [start, end, value, weight].
        blocks: list[list[float]] = []
        for index, (value, weight) in enumerate(zip(values, weights)):
            blocks.append([index, index, value, weight])
            while len(blocks) > 1 and blocks[-2][2] >= blocks[-1][2] - 1e-12:
                right = blocks.pop()
                left = blocks[-1]
                total = left[3] + right[3]
                left[2] = (left[2] * left[3] + right[2] * right[3]) / total
                left[1] = right[1]
                left[3] = total

        enforced_values = [0.0] * len(ranked)
        for block_index, (first, last, block_value, _) in enumerate(blocks):
            first, last = int(first), int(last)
            # Each block may spread up to halfway to its neighbours' values, so
            # two adjacent blocks' separated members can never interleave.
            lower_bound = (blocks[block_index - 1][2] + block_value) / 2 if block_index > 0 else float("-inf")
            upper_bound = (blocks[block_index + 1][2] + block_value) / 2 if block_index + 1 < len(blocks) else float("inf")
            members = list(range(first, last + 1))
            anchor = max(members, key=lambda i: (weights[i], i))
            enforced_values[anchor] = block_value
            below = [i for i in members if i < anchor][::-1]
            above = [i for i in members if i > anchor]
            self._separate(enforced_values, below, block_value, lower_bound, weaker=True)
            self._separate(enforced_values, above, block_value, upper_bound, weaker=False)

        enforced = dict(zip(ranked, enforced_values))
        measured = dict(zip(ranked, values))
        if any(abs(enforced[fm] - measured[fm]) > 1e-9 for fm in ranked):
            _LOGGER.debug(
                "Slope ordering enforced for %s: %s -> %s (weights: %s)",
                hvac_mode,
                {fm: round(v, 3) for fm, v in measured.items()},
                {fm: round(v, 3) for fm, v in enforced.items()},
                {fm: round(w, 1) for fm, w in zip(ranked, weights)},
            )
        return enforced

    def _separate(self, out: list[float], members: list[int], start: float, bound: float, *, weaker: bool) -> None:
        """Place *members* (ordered away from the anchor) one ladder step apart from *start*.

        Steps go down (``weaker``) or up from ``start``. When the steps would
        reach ``bound`` (halfway to the neighbouring block's value), the members
        are respaced evenly between ``start`` and ``bound`` instead, so the
        ladder stays strictly ordered.
        """
        if not members:
            return
        stepped = []
        value = start
        for _ in members:
            value = self._one_rank_weaker(value) if weaker else self._one_rank_stronger(value)
            stepped.append(value)
        crosses = stepped[-1] <= bound if weaker else stepped[-1] >= bound
        if crosses and math.isfinite(bound):
            gap = bound - start
            stepped = [start + gap * (k + 1) / (len(members) + 1) for k in range(len(members))]
        for index, value in zip(members, stepped):
            out[index] = value

    def _update_disturbance_bias(
        self,
        *,
        observed_effective_slope: float,
        expected_effective_slope: float,
        known_profile: bool,
        phase: str,
        is_window_open: bool,
        is_defrost_active: bool = False,
        is_hvac_idle: bool = False,
        saturated: bool = False,
    ) -> None:
        """Track slow external disturbances such as solar gains or occupancy.

        While *saturated* -- the strongest speed running short of the setpoint,
        outside the band or on its edge reading, i.e. a boost -- a positive
        residual counts as 0. The room then rises on the unit's full output at
        errors where the profile mostly holds samples taken while the speed was
        holding the room (~0 degC/h): the residual measures that, not an
        external gain. Learned, it was added to every candidate, and the first
        weaker speed looked able to finish the climb (heat/High predicted at
        +1.1 degC/h for +0.27): the controller stepped down 0.2 degC short and
        the room fell back, evening after evening. A negative residual is
        learned as usual: a load the strongest speed cannot beat is a real
        disturbance, and it is what keeps a weaker speed from being chosen too
        early (freezing the bias outright left the room short longer under a
        heavy load).
        """
        if is_window_open or is_defrost_active or is_hvac_idle:
            self._disturbance_bias *= DISTURBANCE_DECAY
            if is_window_open:
                decay_reason = "window is open"
            elif is_defrost_active:
                decay_reason = "defrost is active"
            else:
                decay_reason = "HVAC compressor is idle"
            _LOGGER.debug(
                "MPC disturbance bias decayed to %.3f because %s",
                self._disturbance_bias,
                decay_reason,
            )
            return

        if not known_profile or phase != PHASE_ESTABLISHED:
            self._disturbance_bias *= DISTURBANCE_DECAY
            _LOGGER.debug(
                "MPC disturbance bias decayed to %.3f because known_profile=%s phase=%s",
                self._disturbance_bias,
                known_profile,
                phase,
            )
            return

        residual = observed_effective_slope - expected_effective_slope
        if saturated:
            residual = min(residual, 0.0)
        updated = ((1 - DISTURBANCE_EMA_ALPHA) * self._disturbance_bias) + (DISTURBANCE_EMA_ALPHA * residual)
        self._disturbance_bias = max(-MAX_DISTURBANCE_BIAS, min(MAX_DISTURBANCE_BIAS, updated))
        _LOGGER.debug(
            "MPC disturbance bias updated to %.3f (observed=%.3f expected=%.3f residual=%.3f)",
            self._disturbance_bias,
            observed_effective_slope,
            expected_effective_slope,
            residual,
        )

    def _simulate_mode(
        self,
        *,
        current_temp: float,
        target_temp: float,
        hvac_mode: str,
        candidate_fan: str,
        current_effective_slope: float,
        candidate_mode_slope: float,
        candidate_mode_shape: tuple[float, float, float | None] = (0.0, REFERENCE_SLOPE_ERROR, None),
        candidate_floor: tuple[tuple[float, tuple[float, float, float | None]], ...] = (),
        dead_time: float,
        candidate_index: int,
        current_index: int,
        known_profile: bool,
        horizon_minutes: int | None = None,
    ) -> ModeSimulation:
        """Simulate one fan mode over the prediction horizon.

        The candidate's effective slope is gap-dependent: at each step it is
        recomputed from the simulated comfort error by ``_gap_slope`` with the
        candidate's ``(gain, reference_error, error_max)`` shape, plus the
        disturbance bias. This makes the projection
        decelerate realistically as the room approaches the setpoint instead of
        cooling/heating at a constant rate, eliminating the phantom overshoot that a
        constant-slope model produces past the target.

        ``candidate_floor`` holds the weaker learned speeds' models: at every
        step the candidate's slope is at least theirs (see _ladder_floor).
        """
        horizon = horizon_minutes if horizon_minutes is not None else self._horizon_minutes
        steps = max(1, int(horizon / SIMULATION_STEP_MINUTES))
        step_hours = SIMULATION_STEP_MINUTES / 60.0
        sim_temp = current_temp
        predicted_10m = None
        predicted_30m = None
        cost = 0.0
        thermal_power = current_effective_slope
        # Every candidate -- the current speed included -- runs on the observed
        # slope for the first dead_time minutes, then on its own model. Staying
        # used to switch to its model at once while switching kept the observed
        # slope: whenever observation and model disagreed (a load change, a
        # throttled compressor, a bias not yet converged), the two families of
        # candidates started from different trajectories for a reason that had
        # nothing to do with the candidates.
        change_delay = dead_time
        # Hold zone: within one deadband of the setpoint we optimise for holding
        # equilibrium (match the compressor's steady output) rather than for the
        # lowest fan rank. See the HOLD_EQUILIBRIUM constant block for rationale.
        hold_active = HOLD_EQUILIBRIUM and abs(self._temperature_error(current_temp, target_temp, hvac_mode)) <= self._deadband
        undershoot_tolerance = HOLD_UNDERSHOOT_TOLERANCE if hold_active else 0.0

        for step in range(1, steps + 1):
            elapsed = step * SIMULATION_STEP_MINUTES
            if elapsed <= change_delay:
                target_effective_slope = current_effective_slope
            else:
                step_error = self._temperature_error(sim_temp, target_temp, hvac_mode)
                target_effective_slope = self._enveloped_gap_slope(candidate_mode_slope, candidate_mode_shape, candidate_floor, step_error) + self._disturbance_bias

            thermal_power += THERMAL_POWER_BLEND * (target_effective_slope - thermal_power)
            raw_slope = -thermal_power if hvac_mode == "cool" else thermal_power
            sim_temp += step_hours * raw_slope

            if elapsed >= 10 and predicted_10m is None:
                predicted_10m = sim_temp
            if elapsed >= 30 and predicted_30m is None:
                predicted_30m = sim_temp

            error = self._temperature_error(sim_temp, target_temp, hvac_mode)
            comfort_error = max(abs(error) - self._deadband, 0.0)
            overshoot = max(-error - undershoot_tolerance, 0.0)
            # The short side: below the setpoint in heat, above it in cool, from
            # the setpoint on (see the cost-function weights above).
            floor_violation = max(error, 0.0)

            # Step-by-step urgency weight calculated dynamically based on current simulated step comfort error
            step_urgency_weight = 1.0 + comfort_error * URGENCY_SENSITIVITY
            cost += COMFORT_ERROR_WEIGHT * comfort_error * step_urgency_weight
            cost += OVERSHOOT_QUADRATIC_WEIGHT * overshoot * overshoot
            cost += FLOOR_VIOLATION_LINEAR_WEIGHT * floor_violation * step_urgency_weight
            cost += FLOOR_VIOLATION_QUADRATIC_WEIGHT * floor_violation * floor_violation
            cost += self._tracking_cost(error)

        cost /= steps
        cost += MODE_CHANGE_DISTANCE_COST * abs(candidate_index - current_index)
        # Apply a non-linear economic mode-ranking cost representing physical power
        # scaling. Relative power grows geometrically with the mode rank so every
        # mode is differentiated regardless of how many the climate entity exposes
        # (a 4-mode system reproduces the previous 1.0 / 1.8 / 3.3 / 6.0 ramp).
        relative_power = MODE_POWER_RATIO**candidate_index
        rank_scale = HOLD_RANK_SCALE if hold_active else 1.0
        cost += MODE_RANK_COST * relative_power * rank_scale

        return ModeSimulation(
            fan_mode=candidate_fan,
            total_cost=cost,
            predicted_temp_10m=current_temp if predicted_10m is None else predicted_10m,
            predicted_temp_30m=current_temp if predicted_30m is None else predicted_30m,
            known_profile=known_profile,
        )

    @staticmethod
    def _tracking_cost(error: float) -> float:
        """Huber cost of a predicted comfort error around the tracking target.

        *error* is positive on the short side (see _temperature_error); the
        target sits TRACKING_TARGET_OFFSET inside the band on the other side.
        """
        tracked = error + TRACKING_TARGET_OFFSET
        magnitude = abs(tracked)
        if magnitude <= TRACKING_HUBER_DELTA:
            huber = 0.5 * magnitude * magnitude
        else:
            huber = TRACKING_HUBER_DELTA * (magnitude - 0.5 * TRACKING_HUBER_DELTA)
        return TRACKING_WEIGHT * (TRACKING_SHORTFALL_FACTOR if tracked > 0 else 1.0) * huber

    def _required_switch_gain(
        self,
        *,
        current_error: float,
        phase: str,
        candidate_index: int,
        current_index: int,
    ) -> float:
        """Return the minimum cost gain required before switching fan mode."""
        if current_error < -self._deadband:
            margin = BASE_SWITCH_GAIN_MARGIN
        elif current_error > (self._deadband * 2):
            margin = BASE_SWITCH_GAIN_MARGIN
        elif current_error > self._deadband:
            margin = APPROACHING_TARGET_SWITCH_GAIN_MARGIN
        else:
            margin = NEAR_TARGET_SWITCH_GAIN_MARGIN

        if phase != PHASE_ESTABLISHED:
            margin += PHASE_SWITCH_MARGIN_BONUS

        margin += STEP_SWITCH_MARGIN * abs(candidate_index - current_index)

        # Short of the tracking target, not only of the setpoint.
        shortfall = current_error + TRACKING_TARGET_OFFSET
        if candidate_index < current_index and shortfall > 0:
            margin += UNDER_TARGET_STEPDOWN_GAIN_MARGIN
            margin += UNDER_TARGET_STEPDOWN_GAIN_PER_DEG * shortfall

        return margin

    def _step_down_hold_note(
        self,
        *,
        candidate: ModeSimulation,
        active_fan: str,
        hvac_mode: str,
        target_temp: float,
        current_error: float,
        candidate_index: int,
        current_index: int,
        phase: str,
    ) -> str | None:
        """Return a note when a downward switch should be held despite lower cost."""
        if candidate_index >= current_index:
            return None
        # Within the band (or short of it), a weaker speed that the model itself
        # sees losing ground after the dead time is not taken. The cost judges
        # it harmless because it stays in the band over the horizon, but by the
        # time the coarse reading shows the drift and a stronger speed lands,
        # the room is past the band: on both closed-loop plants, most of the
        # mid-day time spent too warm began that way.
        if current_error > -self._deadband:
            error_10m = self._temperature_error(candidate.predicted_temp_10m, target_temp, hvac_mode)
            error_30m = self._temperature_error(candidate.predicted_temp_30m, target_temp, hvac_mode)
            if error_30m > error_10m + 1e-6:
                return f"Within the band: holding {active_fan} because {candidate.fan_mode} would let the room drift back out"
        if current_error + TRACKING_TARGET_OFFSET <= 0:
            return None

        if phase != PHASE_ESTABLISHED:
            return f"Below target: holding {active_fan} until the current response is established"

        predicted_error_10m = self._temperature_error(candidate.predicted_temp_10m, target_temp, hvac_mode)
        reserve = max(self._deadband * 0.5, UNDER_TARGET_SHORTFALL_RESERVE)
        if predicted_error_10m + TRACKING_TARGET_OFFSET > reserve:
            return f"Below target: holding {active_fan} because {candidate.fan_mode} still leaves {predicted_error_10m:.2f}C shortfall at 10 min"

        return None

    def _compute_confidence(self, known_profiles: int, total_profiles: int, phase: str, worst_spread: float = 0.0) -> float:
        """Return a coarse confidence score for the current recommendation.

        Confidence is driven primarily by per-mode profile *coverage* and
        *quality* (spread), not by the global readiness flag.  Previously the
        global ``is_ready()`` threshold (240 samples) halved the score, so a
        controller with every per-mode profile fully learned could still be
        stuck reporting "Low confidence" until that global count was reached —
        which never happened for an HVAC mode used only part of the year.

        - coverage  : fraction of fan modes with a learned profile (main driver).
        - readiness : small bonus once the global sample threshold is reached.
        - phase     : transient/dead-time phases attenuate confidence.
        - penalties : sustained disturbance bias and high profile spread.

        worst_spread is the maximum MAD/median ratio across all known profiles.
        Profiles with high spread (> 0.15) reduce confidence proportionally,
        capped at a 0.20 penalty.
        """
        coverage = known_profiles / max(total_profiles, 1)
        coverage_score = 0.3 + 0.7 * coverage
        readiness_bonus = 0.1 if self._learning.is_ready() else 0.0
        phase_factor = 1.0 if phase == PHASE_ESTABLISHED else 0.85
        disturbance_penalty = min(abs(self._disturbance_bias) / MAX_DISTURBANCE_BIAS, 0.35)
        spread_penalty = min(max(worst_spread - 0.15, 0.0) * 0.4, 0.20)
        return max(0.1, min(1.0, (coverage_score + readiness_bonus) * phase_factor - disturbance_penalty - spread_penalty))

    def _payload(
        self,
        *,
        status: str,
        fan_mode: str | None,
        reason: str,
        predicted_10m: float | None = None,
        predicted_30m: float | None = None,
        cost: float | None = None,
        confidence: float | None = None,
        would_change_now: str = "no",
        dead_time: float | None = None,
        known_profiles: int = 0,
        disturbance_bias: float | None = None,
    ) -> dict:
        """Build the MPC payload injected into sensors and CSV logs.

        Every ``evaluate()`` return path -- the full simulation as well as the
        early pauses (window/defrost/idle, setpoint drop, hvac_mode off) --
        funnels through here, so this is the one place that must log the
        result: status, reason, cost and would_change_now no longer have
        their own sensor entities (see sensor.py), and this DEBUG line is
        what keeps them inspectable.
        """
        payload = {
            "mpc_status": status,
            "mpc_fan_mode": fan_mode,
            "mpc_reason": reason,
            "mpc_predicted_temperature_10m": round(predicted_10m, 2) if predicted_10m is not None else None,
            "mpc_predicted_temperature_30m": round(predicted_30m, 2) if predicted_30m is not None else None,
            "mpc_cost": round(cost, 3) if cost is not None else None,
            "mpc_confidence": round(confidence, 1) if confidence is not None else None,
            "mpc_would_change_now": would_change_now,
            "mpc_dead_time": round(dead_time, 2) if dead_time is not None else None,
            "mpc_known_profiles": known_profiles,
            "mpc_disturbance_bias": round(disturbance_bias, 3) if disturbance_bias is not None else None,
        }
        payload["mpc_exploration_probes"] = self._learning.probe_count
        for key, value in self._cycle_extras.items():
            payload[f"mpc_{key}"] = round(value, 3) if isinstance(value, float) else value
        _LOGGER.debug(
            "MPC decision: status=%s fan_mode=%s would_change_now=%s cost=%s confidence=%s known_profiles=%d dead_time=%s bias=%s reason=%s",
            status,
            fan_mode,
            would_change_now,
            payload["mpc_cost"],
            payload["mpc_confidence"],
            known_profiles,
            payload["mpc_dead_time"],
            payload["mpc_disturbance_bias"],
            reason,
        )
        return payload

    @staticmethod
    def _temperature_error(temp: float, target_temp: float, hvac_mode: str) -> float:
        """Return the signed comfort error aligned with the active HVAC mode."""
        return (temp - target_temp) if hvac_mode == "cool" else (target_temp - temp)
