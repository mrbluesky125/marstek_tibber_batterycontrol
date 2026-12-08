"""DataUpdateCoordinator combining Tibber prices, Tibber Pulse Local / Shelly 3EM load, Marstek UDP, live metering & simulator."""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ADAPTIVE_LOAD_PROFILE,
    CONF_ASSUMED_DISCHARGE_LOAD_W,
    CONF_BATTERY_PURCHASE_PRICE_EUR,
    CONF_CALIBRATION_INTERVAL_DAYS,
    CONF_CAPACITY_KWH,
    CONF_CONTROLLER_ENABLED,
    CONF_CYCLE_COST_EUR_KWH,
    CONF_DAILY_CONSUMPTION_KWH,
    CONF_DISCHARGE_MODE,
    CONF_DYNAMIC_CHARGE_PACING,
    CONF_GRID_POWER_ENTITY,
    CONF_INITIAL_SIM_SOC_PCT,
    CONF_MANUAL_OVERRIDE_TIMEOUT_HOURS,
    CONF_MARSTEK_HOST,
    CONF_MARSTEK_PORT,
    CONF_MAX_CHARGE_CYCLES_PER_DAY,
    CONF_MAX_CHARGE_POWER_W,
    CONF_MAX_DISCHARGE_POWER_W,
    CONF_MAX_SOC_PCT,
    CONF_MIN_PROFIT_MARGIN_EUR_KWH,
    CONF_MIN_SOC_PCT,
    CONF_POLL_INTERVAL_SECONDS,
    CONF_PULSE_API_TOKEN,
    CONF_PULSE_HOST,
    CONF_PULSE_NODE_ID,
    CONF_PULSE_PASSWORD,
    CONF_ROUND_TRIP_EFFICIENCY,
    CONF_SHELLY_EMULATOR_ENABLED,
    CONF_SHELLY_EMULATOR_PORTS,
    CONF_SHELLY_EMULATOR_POWER_OFFSET_W,
    CONF_SIMULATION_MODE,
    CONF_TIBBER_FALLBACK_MODE,
    CONF_TIBBER_HOME_ID,
    CONF_TIBBER_TOKEN,
    DEFAULT_ADAPTIVE_LOAD_PROFILE,
    DEFAULT_ASSUMED_DISCHARGE_LOAD_W,
    DEFAULT_BATTERY_PURCHASE_PRICE_EUR,
    DEFAULT_CALIBRATION_INTERVAL_DAYS,
    DEFAULT_CAPACITY_KWH,
    DEFAULT_CONTROLLER_ENABLED,
    DEFAULT_CYCLE_COST_EUR_KWH,
    DEFAULT_DAILY_CONSUMPTION_KWH,
    DEFAULT_DISCHARGE_MODE,
    DEFAULT_DYNAMIC_CHARGE_PACING,
    DEFAULT_INITIAL_SIM_SOC_PCT,
    DEFAULT_MANUAL_OVERRIDE_TIMEOUT_HOURS,
    DEFAULT_MARSTEK_PORT,
    DEFAULT_MAX_CHARGE_CYCLES_PER_DAY,
    DEFAULT_MAX_CHARGE_POWER_W,
    DEFAULT_MAX_DISCHARGE_POWER_W,
    DEFAULT_MAX_SOC_PCT,
    DEFAULT_MIN_PROFIT_MARGIN_EUR_KWH,
    DEFAULT_MIN_SOC_PCT,
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_PULSE_NODE_ID,
    DEFAULT_ROUND_TRIP_EFFICIENCY,
    DEFAULT_SHELLY_EMULATOR_ENABLED,
    DEFAULT_SHELLY_EMULATOR_PORTS,
    DEFAULT_SHELLY_EMULATOR_POWER_OFFSET_W,
    DEFAULT_SIMULATION_MODE,
    DEFAULT_TIBBER_FALLBACK_MODE,
    DOMAIN,
    MARSTEK_OFFLINE_REPAIR_MINUTES,
    MAX_SWITCH_HISTORY,
    STORAGE_KEY_PREFIX,
    STORAGE_VERSION,
)
from .core.live_metering import LiveMeteringTracker
from .core.load_profile import AdaptiveLoadProfile
from .core.metrics import ChannelMetricsSnapshot
from .core.models import (
    BatteryCommand,
    BatteryStatus,
    CalibrationState,
    ControlAction,
    ControllerConfig,
    DischargeMode,
    ManualOverrideMode,
    ManualOverrideState,
    OptimizationContext,
    OptimizationPlan,
    PriceSlot,
    PulseLocalStatus,
    SavingsState,
    ShellyEmulatorStatus,
    SwitchingEvent,
    TibberFallbackMode,
)
from .core.optimizer import OptimizationStrategy, SpreadSlotStrategy
from .core.savings import SavingsTracker
from .core.simulator import BatterySimulator
from .drivers.base import BatteryDriver, BatteryDriverError
from .drivers.marstek_udp import MarstekUdpDriver
from .providers.base import PriceProvider, PriceProviderAuthError, PriceProviderError
from .providers.shelly_udp_emulator import (
    ShellyPro3EmUdpEmulator,
    create_pulse_backed_shelly_emulator,
    parse_udp_ports,
)
from .providers.tibber import AsyncHttpSession, TibberGraphQLProvider
from .providers.tibber_pulse_local import TibberPulseLocalClient, normalize_pulse_host
from .repairs import (
    ISSUE_MARSTEK_OFFLINE,
    ISSUE_SHELLY_EMULATOR_BIND_FAILED,
    ISSUE_TIBBER_AUTH_FAILED,
    ISSUE_TIBBER_PRICES_EXPIRED,
    clear_repair_issue,
    report_repair_issue,
)

_LOGGER = logging.getLogger(__name__)
_PERSIST_INTERVAL_SECONDS = 300.0


def _read_metrics_snapshot(obj: Any) -> ChannelMetricsSnapshot:
    """Safely extract a ChannelMetricsSnapshot from a driver or provider."""
    getter = getattr(obj, "get_metrics", None)
    if callable(getter):
        snap = getter()
        if isinstance(snap, ChannelMetricsSnapshot):
            return snap
    return ChannelMetricsSnapshot()


@dataclass(slots=True)
class CoordinatorData:
    """Snapshot exposed to all Home Assistant entities."""

    plan: OptimizationPlan
    battery_status: BatteryStatus
    sim_savings: SavingsState
    live_savings: SavingsState
    config: ControllerConfig
    pulse_status: PulseLocalStatus = field(default_factory=PulseLocalStatus)
    shelly_emulator_status: ShellyEmulatorStatus = field(
        default_factory=ShellyEmulatorStatus
    )
    load_profile: AdaptiveLoadProfile = field(default_factory=AdaptiveLoadProfile)
    manual_override: ManualOverrideState = field(default_factory=ManualOverrideState)
    calibration_state: CalibrationState = field(default_factory=CalibrationState)
    calibration_due: bool = False
    active_roi: dict[str, Any] = field(default_factory=dict)
    prices: list[PriceSlot] = field(default_factory=list)
    grid_power_w: float | None = None
    grid_power_source: str = "none"
    last_command: BatteryCommand | None = None
    switch_history: list[SwitchingEvent] = field(default_factory=list)
    price_resolution: str = "QUARTER_HOURLY"
    last_error: str | None = None
    marstek_udp_metrics: ChannelMetricsSnapshot = field(
        default_factory=ChannelMetricsSnapshot
    )
    marstek_consecutive_failures: int = 0
    shelly_udp_metrics: ChannelMetricsSnapshot = field(
        default_factory=ChannelMetricsSnapshot
    )
    pulse_http_metrics: ChannelMetricsSnapshot = field(
        default_factory=ChannelMetricsSnapshot
    )
    tibber_api_metrics: ChannelMetricsSnapshot = field(
        default_factory=ChannelMetricsSnapshot
    )

    @property
    def savings(self) -> SavingsState:
        """Backward-compatible alias for simulation savings state."""
        return self.sim_savings


class MarstekTibberCoordinator(DataUpdateCoordinator[CoordinatorData]):
    """Coordinates price fetching, local smart meter & battery telemetry, Shelly UDP emulation, optimization, live metering and dry-run simulation."""

    def __init__(
        self,
        *,
        hass: HomeAssistant,
        entry: ConfigEntry,
        session: AsyncHttpSession,
        strategy: OptimizationStrategy | None = None,
        price_provider: PriceProvider | None = None,
        battery_driver: BatteryDriver | None = None,
        pulse_client: TibberPulseLocalClient | None = None,
        shelly_emulator: ShellyPro3EmUdpEmulator | None = None,
    ) -> None:
        """Initialize the coordinator."""
        self.entry = entry
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY_PREFIX}_{entry.entry_id}"
        )
        self._last_persist_monotonic: float = 0.0

        self._host = str(self._get_setting(CONF_MARSTEK_HOST, "") or "").strip()
        self._port = int(self._get_setting(CONF_MARSTEK_PORT, DEFAULT_MARSTEK_PORT))
        self._poll_interval = max(
            15, int(self._get_setting(CONF_POLL_INTERVAL_SECONDS, DEFAULT_POLL_INTERVAL_SECONDS))
        )
        self._grid_power_entity = str(
            self._get_setting(CONF_GRID_POWER_ENTITY, "") or ""
        ).strip()
        self._pulse_host = normalize_pulse_host(
            str(self._get_setting(CONF_PULSE_HOST, "") or "")
        )
        self._pulse_api_token = str(
            self._get_setting(CONF_PULSE_API_TOKEN, "") or ""
        ).strip()
        self._pulse_password = str(
            self._get_setting(CONF_PULSE_PASSWORD, "") or ""
        ).strip()
        self._pulse_node_id = max(
            1, int(self._get_setting(CONF_PULSE_NODE_ID, DEFAULT_PULSE_NODE_ID))
        )
        try:
            self._shelly_emulator_ports = parse_udp_ports(
                str(
                    self._get_setting(
                        CONF_SHELLY_EMULATOR_PORTS, DEFAULT_SHELLY_EMULATOR_PORTS
                    )
                    or DEFAULT_SHELLY_EMULATOR_PORTS
                )
            )
        except ValueError:
            self._shelly_emulator_ports = parse_udp_ports(DEFAULT_SHELLY_EMULATOR_PORTS)

        self.price_provider: PriceProvider = (
            price_provider
            if price_provider is not None
            else TibberGraphQLProvider(
                access_token=str(entry.data[CONF_TIBBER_TOKEN]),
                session=session,
            )
        )
        self.battery_driver: BatteryDriver = (
            battery_driver
            if battery_driver is not None
            else MarstekUdpDriver(host=self._host, port=self._port)
        )
        self.pulse_client: TibberPulseLocalClient = (
            pulse_client
            if pulse_client is not None
            else TibberPulseLocalClient(
                host=self._pulse_host,
                session=session,  # type: ignore[arg-type]
                api_token=self._pulse_api_token,
                password=self._pulse_password,
                node_id=self._pulse_node_id,
            )
        )
        # Preserve exact v1.0.0 device seed when Pulse is configured so paired batteries stay bound
        emulator_seed = (
            f"{entry.entry_id}:{self._pulse_host}:{self._pulse_node_id}"
            if self._pulse_host
            else f"{entry.entry_id}:ha:{self._grid_power_entity}"
        )
        self.shelly_emulator: ShellyPro3EmUdpEmulator = (
            shelly_emulator
            if shelly_emulator is not None
            else create_pulse_backed_shelly_emulator(
                pulse_client=self.pulse_client,
                fallback_power_reader=self._read_grid_power_w,
                ports=self._shelly_emulator_ports,
                device_seed=emulator_seed,
                power_offset_w=float(
                    self._get_setting(
                        CONF_SHELLY_EMULATOR_POWER_OFFSET_W,
                        DEFAULT_SHELLY_EMULATOR_POWER_OFFSET_W,
                    )
                ),
            )
        )
        self._emulator_lock = asyncio.Lock()
        self._mdns_service_info: Any = None
        self._mdns_zeroconf: Any = None

        self.strategy: OptimizationStrategy = (
            strategy if strategy is not None else SpreadSlotStrategy()
        )

        # Strictly separated accounting for dry-run simulation vs. real live operation
        self.sim_tracker = SavingsTracker()
        self.simulator = BatterySimulator(self.sim_tracker)
        self.live_tracker = SavingsTracker()
        self.live_metering = LiveMeteringTracker(self.live_tracker)

        # Self-learning weekday/weekend 24h load profile, manual override & LFP calibration
        self.load_profile = AdaptiveLoadProfile()
        self.manual_override = ManualOverrideState()
        self.calibration = CalibrationState()
        self._marstek_offline_since: datetime | None = None

        # Persistent chronological log of ON/OFF switching transitions (newest first)
        self.switch_history: list[SwitchingEvent] = []
        self._last_recorded_action: ControlAction | None = None
        self._last_recorded_is_live: bool | None = None

        self.runtime_config: ControllerConfig = self._build_controller_config()
        self._force_price_refresh = False

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=timedelta(seconds=self._poll_interval),
        )

    @property
    def pulse_enabled(self) -> bool:
        """Return True when a local Tibber Pulse Bridge is configured."""
        return self.pulse_client.configured

    @property
    def shelly_emulator_available(self) -> bool:
        """Return True when either Tibber Pulse Local or an HA grid power entity can feed the emulator."""
        return self.pulse_enabled or bool(
            str(self._get_setting(CONF_GRID_POWER_ENTITY, "") or "").strip()
        )

    @property
    def shelly_emulator_enabled(self) -> bool:
        """Return True when the virtual Shelly Pro 3EM UDP emulator option is enabled."""
        return bool(
            self._get_setting(
                CONF_SHELLY_EMULATOR_ENABLED, DEFAULT_SHELLY_EMULATOR_ENABLED
            )
        )

    def _get_setting(self, key: str, default: Any) -> Any:
        """Read a setting from entry.options with fallback to entry.data and default."""
        if key in self.entry.options:
            return self.entry.options[key]
        if key in self.entry.data:
            return self.entry.data[key]
        return default

    def _build_controller_config(self) -> ControllerConfig:
        """Build a sanitized ControllerConfig from current config entry data/options."""
        raw_discharge_mode = str(
            self._get_setting(CONF_DISCHARGE_MODE, DEFAULT_DISCHARGE_MODE)
        )
        try:
            discharge_mode = DischargeMode(raw_discharge_mode)
        except ValueError:
            discharge_mode = DischargeMode.AUTO_SELF_CONSUMPTION

        raw_fallback_mode = str(
            self._get_setting(CONF_TIBBER_FALLBACK_MODE, DEFAULT_TIBBER_FALLBACK_MODE)
        )
        try:
            tibber_fallback_mode = TibberFallbackMode(raw_fallback_mode)
        except ValueError:
            tibber_fallback_mode = TibberFallbackMode.AUTO_SELF_CONSUMPTION

        return ControllerConfig(
            capacity_kwh=float(self._get_setting(CONF_CAPACITY_KWH, DEFAULT_CAPACITY_KWH)),
            daily_consumption_kwh=float(
                self._get_setting(CONF_DAILY_CONSUMPTION_KWH, DEFAULT_DAILY_CONSUMPTION_KWH)
            ),
            max_charge_cycles_per_day=int(
                round(
                    float(
                        self._get_setting(
                            CONF_MAX_CHARGE_CYCLES_PER_DAY, DEFAULT_MAX_CHARGE_CYCLES_PER_DAY
                        )
                    )
                )
            ),
            min_soc_pct=float(self._get_setting(CONF_MIN_SOC_PCT, DEFAULT_MIN_SOC_PCT)),
            max_soc_pct=float(self._get_setting(CONF_MAX_SOC_PCT, DEFAULT_MAX_SOC_PCT)),
            max_charge_power_w=float(
                self._get_setting(CONF_MAX_CHARGE_POWER_W, DEFAULT_MAX_CHARGE_POWER_W)
            ),
            max_discharge_power_w=float(
                self._get_setting(CONF_MAX_DISCHARGE_POWER_W, DEFAULT_MAX_DISCHARGE_POWER_W)
            ),
            round_trip_efficiency=float(
                self._get_setting(
                    CONF_ROUND_TRIP_EFFICIENCY, DEFAULT_ROUND_TRIP_EFFICIENCY
                )
            ),
            cycle_cost_eur_kwh=float(
                self._get_setting(CONF_CYCLE_COST_EUR_KWH, DEFAULT_CYCLE_COST_EUR_KWH)
            ),
            min_profit_margin_eur_kwh=float(
                self._get_setting(
                    CONF_MIN_PROFIT_MARGIN_EUR_KWH, DEFAULT_MIN_PROFIT_MARGIN_EUR_KWH
                )
            ),
            assumed_discharge_load_w=float(
                self._get_setting(
                    CONF_ASSUMED_DISCHARGE_LOAD_W, DEFAULT_ASSUMED_DISCHARGE_LOAD_W
                )
            ),
            discharge_mode=discharge_mode,
            simulation_mode=bool(
                self._get_setting(CONF_SIMULATION_MODE, DEFAULT_SIMULATION_MODE)
            ),
            controller_enabled=bool(
                self._get_setting(CONF_CONTROLLER_ENABLED, DEFAULT_CONTROLLER_ENABLED)
            ),
            adaptive_load_profile=bool(
                self._get_setting(CONF_ADAPTIVE_LOAD_PROFILE, DEFAULT_ADAPTIVE_LOAD_PROFILE)
            ),
            battery_purchase_price_eur=float(
                self._get_setting(
                    CONF_BATTERY_PURCHASE_PRICE_EUR, DEFAULT_BATTERY_PURCHASE_PRICE_EUR
                )
            ),
            manual_override_timeout_hours=float(
                self._get_setting(
                    CONF_MANUAL_OVERRIDE_TIMEOUT_HOURS, DEFAULT_MANUAL_OVERRIDE_TIMEOUT_HOURS
                )
            ),
            dynamic_charge_pacing=bool(
                self._get_setting(
                    CONF_DYNAMIC_CHARGE_PACING, DEFAULT_DYNAMIC_CHARGE_PACING
                )
            ),
            calibration_interval_days=int(
                round(
                    float(
                        self._get_setting(
                            CONF_CALIBRATION_INTERVAL_DAYS, DEFAULT_CALIBRATION_INTERVAL_DAYS
                        )
                    )
                )
            ),
            tibber_fallback_mode=tibber_fallback_mode,
        ).sanitized()

    def reload_runtime_config(self) -> None:
        """Re-read mutable runtime config parameters from the ConfigEntry."""
        prev_sim = self.runtime_config.simulation_mode
        self.runtime_config = self._build_controller_config()
        if prev_sim != self.runtime_config.simulation_mode:
            # Reset driver write cache and pause inactive tracker timestamp anchor
            reset_fn = getattr(self.battery_driver, "reset_live_state", None)
            if callable(reset_fn):
                reset_fn()
            if self.runtime_config.simulation_mode:
                self.live_metering.pause()
            else:
                self.sim_tracker.state.last_updated = None
                self.sim_tracker.state.last_power_w = 0.0

    def needs_reload_for_options(self, entry: ConfigEntry) -> bool:
        """Return True if transport/polling/Pulse/grid-sensor/UDP-port parameters changed and require a full reload."""
        new_host = str(
            entry.options.get(CONF_MARSTEK_HOST, entry.data.get(CONF_MARSTEK_HOST, "")) or ""
        ).strip()
        new_port = int(
            entry.options.get(
                CONF_MARSTEK_PORT, entry.data.get(CONF_MARSTEK_PORT, DEFAULT_MARSTEK_PORT)
            )
        )
        new_poll = max(
            15,
            int(
                entry.options.get(
                    CONF_POLL_INTERVAL_SECONDS,
                    entry.data.get(CONF_POLL_INTERVAL_SECONDS, DEFAULT_POLL_INTERVAL_SECONDS),
                )
            ),
        )
        new_grid_entity = str(
            entry.options.get(
                CONF_GRID_POWER_ENTITY, entry.data.get(CONF_GRID_POWER_ENTITY, "")
            )
            or ""
        ).strip()
        new_pulse_host = normalize_pulse_host(
            str(entry.options.get(CONF_PULSE_HOST, entry.data.get(CONF_PULSE_HOST, "")) or "")
        )
        new_pulse_token = str(
            entry.options.get(
                CONF_PULSE_API_TOKEN, entry.data.get(CONF_PULSE_API_TOKEN, "")
            )
            or ""
        ).strip()
        new_pulse_password = str(
            entry.options.get(
                CONF_PULSE_PASSWORD, entry.data.get(CONF_PULSE_PASSWORD, "")
            )
            or ""
        ).strip()
        new_pulse_node_id = max(
            1,
            int(
                entry.options.get(
                    CONF_PULSE_NODE_ID,
                    entry.data.get(CONF_PULSE_NODE_ID, DEFAULT_PULSE_NODE_ID),
                )
            ),
        )
        raw_shelly_ports = str(
            entry.options.get(
                CONF_SHELLY_EMULATOR_PORTS,
                entry.data.get(CONF_SHELLY_EMULATOR_PORTS, DEFAULT_SHELLY_EMULATOR_PORTS),
            )
            or DEFAULT_SHELLY_EMULATOR_PORTS
        )
        try:
            new_shelly_ports = parse_udp_ports(raw_shelly_ports)
        except ValueError:
            new_shelly_ports = self._shelly_emulator_ports

        return (
            new_host != self._host
            or new_port != self._port
            or new_poll != self._poll_interval
            or bool(new_grid_entity) != bool(self._grid_power_entity)
            or new_pulse_host != self._pulse_host
            or new_pulse_token != self._pulse_api_token
            or new_pulse_password != self._pulse_password
            or new_pulse_node_id != self._pulse_node_id
            or new_shelly_ports != self._shelly_emulator_ports
        )

    async def _async_register_shelly_mdns(self) -> None:
        """Best-effort mDNS _shelly._tcp.local. advertisement via Home Assistant zeroconf."""
        if self._mdns_service_info is not None:
            return
        try:
            from homeassistant.components.network import async_get_source_ip
            from homeassistant.components.zeroconf import async_get_async_instance
            from zeroconf.asyncio import AsyncServiceInfo

            source_ip = await async_get_source_ip(self.hass)
            if not source_ip:
                return
            aiozc = await async_get_async_instance(self.hass)
            device_id = self.shelly_emulator.device_id
            info = AsyncServiceInfo(
                "_shelly._tcp.local.",
                f"{device_id}._shelly._tcp.local.",
                addresses=[socket.inet_aton(source_ip)],
                port=80,
                properties={
                    b"gen": b"2",
                    b"app": b"Pro3EM",
                    b"id": device_id.encode("utf-8"),
                    b"ver": b"1.1.0",
                },
                server=f"{device_id}.local.",
            )
            await aiozc.async_register_service(info, allow_name_change=True)
            self._mdns_zeroconf = aiozc
            self._mdns_service_info = info
            self.shelly_emulator.set_mdns_registered(True)
            _LOGGER.info(
                "Advertised virtual Shelly Pro 3EM via mDNS (%s @ %s)",
                device_id,
                source_ip,
            )
        except Exception as err:
            self.shelly_emulator.set_mdns_registered(False)
            _LOGGER.debug("Optional Shelly mDNS registration skipped: %s", err)

    async def _async_unregister_shelly_mdns(self) -> None:
        """Unregister optional mDNS service cleanly."""
        if self._mdns_service_info is None or self._mdns_zeroconf is None:
            self.shelly_emulator.set_mdns_registered(False)
            return
        try:
            await self._mdns_zeroconf.async_unregister_service(self._mdns_service_info)
        except Exception as err:
            _LOGGER.debug("Optional Shelly mDNS unregistration warning: %s", err)
        finally:
            self._mdns_service_info = None
            self._mdns_zeroconf = None
            self.shelly_emulator.set_mdns_registered(False)

    async def async_sync_shelly_emulator(self) -> None:
        """Start, update, or stop the Shelly Pro 3EM UDP emulator to match current options."""
        async with self._emulator_lock:
            offset_w = float(
                self._get_setting(
                    CONF_SHELLY_EMULATOR_POWER_OFFSET_W,
                    DEFAULT_SHELLY_EMULATOR_POWER_OFFSET_W,
                )
            )
            self.shelly_emulator.set_power_offset_w(offset_w)

            should_run = self.shelly_emulator_available and self.shelly_emulator_enabled
            if should_run and not self.shelly_emulator.running:
                try:
                    await self.shelly_emulator.start()
                    await self._async_register_shelly_mdns()
                    clear_repair_issue(
                        self.hass,
                        entry_id=self.entry.entry_id,
                        issue_key=ISSUE_SHELLY_EMULATOR_BIND_FAILED,
                    )
                except OSError as err:
                    report_repair_issue(
                        self.hass,
                        entry_id=self.entry.entry_id,
                        issue_key=ISSUE_SHELLY_EMULATOR_BIND_FAILED,
                        severity="error",
                        placeholders={
                            "ports": ", ".join(str(p) for p in self._shelly_emulator_ports),
                            "error": str(err),
                        },
                    )
                    _LOGGER.error(
                        "Failed to start Shelly Pro 3EM UDP emulator on ports %s: %s",
                        self._shelly_emulator_ports,
                        err,
                    )
            elif not should_run:
                clear_repair_issue(
                    self.hass,
                    entry_id=self.entry.entry_id,
                    issue_key=ISSUE_SHELLY_EMULATOR_BIND_FAILED,
                )
                if self.shelly_emulator.running:
                    await self._async_unregister_shelly_mdns()
                    await self.shelly_emulator.stop()

    async def async_stop_shelly_emulator(self) -> None:
        """Unconditionally stop the Shelly Pro 3EM UDP emulator and release UDP sockets."""
        async with self._emulator_lock:
            await self._async_unregister_shelly_mdns()
            if self.shelly_emulator.running:
                await self.shelly_emulator.stop()

    async def async_initialize(self) -> None:
        """Restore persisted simulation, live savings, load profile, override, calibration, and history."""
        stored = await self._store.async_load()
        if isinstance(stored, dict):
            if stored.get("schema") == 2:
                if isinstance(stored.get("simulation"), dict):
                    self.sim_tracker.state = SavingsState.from_dict(stored["simulation"])
                if isinstance(stored.get("live"), dict):
                    self.live_tracker.state = SavingsState.from_dict(stored["live"])
                if isinstance(stored.get("load_profile"), dict):
                    self.load_profile = AdaptiveLoadProfile.from_dict(stored["load_profile"])
                    self.load_profile.pause()
                if isinstance(stored.get("manual_override"), dict):
                    self.manual_override = ManualOverrideState.from_dict(
                        stored["manual_override"]
                    )
                if isinstance(stored.get("calibration"), dict):
                    self.calibration = CalibrationState.from_dict(stored["calibration"])
                raw_history = stored.get("switch_history")
                if isinstance(raw_history, list):
                    restored_events: list[SwitchingEvent] = []
                    for item in raw_history[:MAX_SWITCH_HISTORY]:
                        if isinstance(item, dict) and item.get("timestamp"):
                            try:
                                restored_events.append(SwitchingEvent.from_dict(item))
                            except (ValueError, TypeError):
                                continue
                    self.switch_history = restored_events
                    if self.switch_history:
                        latest = self.switch_history[0]
                        try:
                            self._last_recorded_action = ControlAction(latest.to_action)
                        except ValueError:
                            self._last_recorded_action = None
                        self._last_recorded_is_live = latest.is_live
            else:
                # Seamless migration from v0.1.0 flat SavingsState payload
                self.sim_tracker.state = SavingsState.from_dict(stored)
                _LOGGER.info("Migrated v0.1.0 simulation state to schema v2")
        else:
            initial_soc = float(
                self._get_setting(CONF_INITIAL_SIM_SOC_PCT, DEFAULT_INITIAL_SIM_SOC_PCT)
            )
            self.sim_tracker.state.soc_pct = max(0.0, min(100.0, initial_soc))

    async def async_persist_state(self, *, force: bool = False) -> None:
        """Persist simulation, live accounting, load profile, override, calibration, and history."""
        now_mono = time.monotonic()
        if not force and (now_mono - self._last_persist_monotonic) < _PERSIST_INTERVAL_SECONDS:
            return
        payload = {
            "schema": 2,
            "simulation": self.sim_tracker.state.to_dict(),
            "live": self.live_tracker.state.to_dict(),
            "switch_history": [ev.to_dict() for ev in self.switch_history[:MAX_SWITCH_HISTORY]],
            "load_profile": self.load_profile.to_dict(),
            "manual_override": self.manual_override.to_dict(),
            "calibration": self.calibration.to_dict(),
        }
        await self._store.async_save(payload)
        self._last_persist_monotonic = now_mono

    async def async_set_option(self, key: str, value: Any) -> None:
        """Update a single option in the ConfigEntry and immediately recompute."""
        new_options = dict(self.entry.options)
        new_options[key] = value
        self.hass.config_entries.async_update_entry(self.entry, options=new_options)
        self.reload_runtime_config()
        if key in (CONF_SHELLY_EMULATOR_ENABLED, CONF_SHELLY_EMULATOR_POWER_OFFSET_W):
            await self.async_sync_shelly_emulator()
        await self.async_request_refresh()

    async def async_set_manual_override(self, mode: ManualOverrideMode) -> None:
        """Activate or clear a manual control override with optional auto-reset timer."""
        now = dt_util.now()
        if mode == ManualOverrideMode.AUTO:
            self.manual_override = ManualOverrideState(
                mode=ManualOverrideMode.AUTO, expires_at=None
            )
        else:
            timeout_h = self.runtime_config.manual_override_timeout_hours
            expires_at = now + timedelta(hours=timeout_h) if timeout_h > 0.0 else None
            self.manual_override = ManualOverrideState(mode=mode, expires_at=expires_at)

        # Allow immediate command execution when the user explicitly toggles an override
        reset_fn = getattr(self.battery_driver, "reset_live_state", None)
        if callable(reset_fn):
            reset_fn()

        await self.async_persist_state(force=True)
        await self.async_request_refresh()

    async def async_force_refresh_prices(self) -> None:
        """Force an immediate refresh from the Tibber API on the next update."""
        self._force_price_refresh = True
        await self.async_request_refresh()

    async def async_reset_simulation(self) -> None:
        """Reset simulated battery SoC and simulated savings counters only."""
        initial_soc = float(
            self._get_setting(CONF_INITIAL_SIM_SOC_PCT, DEFAULT_INITIAL_SIM_SOC_PCT)
        )
        if (
            self.data
            and self.data.battery_status.available
            and self.data.battery_status.soc is not None
        ):
            initial_soc = self.data.battery_status.soc

        ref_price = self.data.plan.current_price_eur_kwh if self.data else None
        self.sim_tracker.reset(
            initial_soc_pct=initial_soc,
            reference_price_eur_kwh=ref_price,
            round_trip_efficiency=self.runtime_config.round_trip_efficiency,
        )
        await self.async_persist_state(force=True)
        await self.async_request_refresh()

    async def async_reset_live_stats(self) -> None:
        """Reset live savings counters and re-anchor live stored energy cost."""
        live_soc = (
            self.data.battery_status.soc
            if self.data and self.data.battery_status.available and self.data.battery_status.soc is not None
            else self.live_tracker.state.soc_pct
        )
        ref_price = self.data.plan.current_price_eur_kwh if self.data else None
        self.live_tracker.reset(
            initial_soc_pct=live_soc,
            reference_price_eur_kwh=ref_price,
            round_trip_efficiency=self.runtime_config.round_trip_efficiency,
        )
        await self.async_persist_state(force=True)
        await self.async_request_refresh()

    def _read_grid_power_w(self) -> float | None:
        """Read current house grid power (Watts) from the configured HA grid power entity."""
        entity_id = self._get_setting(CONF_GRID_POWER_ENTITY, None)
        if not entity_id:
            return None
        state = self.hass.states.get(str(entity_id))
        if state is None or state.state in ("unknown", "unavailable", "", None):
            return None
        try:
            value = float(state.state)
        except (ValueError, TypeError):
            return None

        unit = str(state.attributes.get("unit_of_measurement", "W") or "W").strip()
        if unit.lower() == "kw":
            return value * 1000.0
        return value

    def _resolve_grid_power_w(self, pulse_status: PulseLocalStatus) -> tuple[float | None, str]:
        """Resolve signed net grid power (W) preferring local Tibber Pulse with HA entity fallback."""
        if pulse_status.available and pulse_status.total_power_w is not None:
            return pulse_status.total_power_w, "tibber_pulse_local"
        entity_power_w = self._read_grid_power_w()
        if entity_power_w is not None:
            return entity_power_w, "grid_power_entity"
        return None, "none"

    def _record_switch_event_if_changed(
        self,
        *,
        now: Any,
        new_action: ControlAction,
        is_live: bool,
        command: BatteryCommand | None,
        price_eur_kwh: float | None,
        soc_pct: float | None,
        reason: str,
    ) -> bool:
        """Append a SwitchingEvent whenever the action or live/simulation mode changes."""
        if (
            self._last_recorded_action == new_action
            and self._last_recorded_is_live == is_live
        ):
            return False

        from_label = (
            self._last_recorded_action.value
            if self._last_recorded_action is not None
            else "startup"
        )
        event = SwitchingEvent(
            timestamp=now,
            from_action=from_label,
            to_action=new_action.value,
            is_live=is_live,
            command_mode=command.mode if command else None,
            command_power_w=command.power_w if command else None,
            price_eur_kwh=price_eur_kwh,
            soc_pct=soc_pct,
            reason=reason,
            sent=bool(command.sent) if command else False,
        )
        self.switch_history.insert(0, event)
        del self.switch_history[MAX_SWITCH_HISTORY:]
        self._last_recorded_action = new_action
        self._last_recorded_is_live = is_live
        return True

    @staticmethod
    def _build_outage_fallback_plan(
        *,
        now: datetime,
        config: ControllerConfig,
        used_cycles_today: int,
        detail: str | None = None,
    ) -> OptimizationPlan:
        """Construct a safe fallback plan when Tibber prices are unavailable past cache expiry."""
        suffix = f" ({detail})" if detail else ""
        if not config.controller_enabled:
            action = ControlAction.IDLE
            reason = f"Controller disabled (Tibber prices unavailable){suffix}"
        elif config.tibber_fallback_mode == TibberFallbackMode.AUTO_SELF_CONSUMPTION:
            action = ControlAction.DISCHARGE
            reason = f"Tibber outage fallback: Auto self-consumption{suffix}"
        else:
            action = ControlAction.HOLD
            reason = f"Tibber outage fallback: Hold (Passive 0 W){suffix}"

        return OptimizationPlan(
            generated_at=now,
            current_action=action,
            current_reason=reason,
            current_price_eur_kwh=None,
            break_even_discharge_price_eur_kwh=None,
            cheapest_price_eur_kwh=None,
            most_expensive_price_eur_kwh=None,
            daily_spread_eur_kwh=None,
            next_charge_start=None,
            next_discharge_start=None,
            expected_profit_eur=0.0,
            planned_charge_cycles_today=used_cycles_today,
            recommended_charge_power_w=None,
            fallback_active=True,
            calibration_active=False,
            slots=[],
            windows=[],
        )

    async def _async_update_data(self) -> CoordinatorData:
        """Fetch Tibber prices, local Pulse & Marstek status, run optimizer, step active tracker & apply control."""
        now = dt_util.now()
        self.reload_runtime_config()
        cfg = self.runtime_config
        is_live = not cfg.simulation_mode

        home_id = self.entry.data.get(CONF_TIBBER_HOME_ID)
        force_refresh = self._force_price_refresh
        self._force_price_refresh = False

        prices: list[PriceSlot] = []
        tibber_error: str | None = None
        try:
            prices = await self.price_provider.async_get_prices(
                home_id=str(home_id) if home_id else None,
                now=now,
                force_refresh=force_refresh,
            )
            clear_repair_issue(
                self.hass,
                entry_id=self.entry.entry_id,
                issue_key=ISSUE_TIBBER_AUTH_FAILED,
            )
        except PriceProviderAuthError as err:
            tibber_error = str(err)
            report_repair_issue(
                self.hass,
                entry_id=self.entry.entry_id,
                issue_key=ISSUE_TIBBER_AUTH_FAILED,
                severity="error",
                placeholders={"error": tibber_error},
            )
            _LOGGER.error(
                "Tibber authentication failed (%s); entering safe fallback mode (%s)",
                err,
                cfg.tibber_fallback_mode.value,
            )
        except PriceProviderError as err:
            tibber_error = str(err)
            clear_repair_issue(
                self.hass,
                entry_id=self.entry.entry_id,
                issue_key=ISSUE_TIBBER_AUTH_FAILED,
            )
            _LOGGER.warning(
                "Tibber prices unavailable (%s); entering safe fallback mode (%s)",
                err,
                cfg.tibber_fallback_mode.value,
            )

        battery_status = await self.battery_driver.async_get_status()
        pulse_status = await self.pulse_client.async_get_status()
        grid_power_w, grid_power_source = self._resolve_grid_power_w(pulse_status)

        # Proactive HA Repair Issue when Marstek stays offline for >= 15 min in live mode
        if is_live and self.battery_driver.is_configured and not battery_status.available:
            if self._marstek_offline_since is None:
                self._marstek_offline_since = now
            offline_minutes = (now - self._marstek_offline_since).total_seconds() / 60.0
            if offline_minutes >= MARSTEK_OFFLINE_REPAIR_MINUTES:
                report_repair_issue(
                    self.hass,
                    entry_id=self.entry.entry_id,
                    issue_key=ISSUE_MARSTEK_OFFLINE,
                    severity="warning",
                    placeholders={
                        "host": self._host,
                        "minutes": str(int(round(offline_minutes))),
                    },
                )
        else:
            self._marstek_offline_since = None
            clear_repair_issue(
                self.hass,
                entry_id=self.entry.entry_id,
                issue_key=ISSUE_MARSTEK_OFFLINE,
            )

        # Learn actual household consumption separately for weekday vs. weekend
        if grid_power_w is not None:
            if battery_status.available and battery_status.power_w is not None:
                house_load_w = max(0.0, float(grid_power_w) - float(battery_status.power_w))
            else:
                house_load_w = max(0.0, float(grid_power_w))
            self.load_profile.observe(now=now, house_load_w=house_load_w)
        else:
            self.load_profile.pause()

        current_price_slot = next((s for s in prices if s.contains(now)), None)
        has_valid_prices = any(s.ends_at > now for s in prices)
        ref_price = (
            current_price_slot.total
            if current_price_slot
            else (prices[0].total if has_valid_prices else None)
        )

        # Update live metering FIRST in live mode so the optimizer sees the real live
        # SoC, up-to-date weighted stored-energy cost and today's completed live charge cycles!
        if is_live:
            self.live_metering.step(
                now=now,
                battery_status=battery_status,
                price_eur_kwh=ref_price,
                grid_power_w=grid_power_w,
                config=cfg,
            )
            if battery_status.available and battery_status.soc is not None:
                planning_soc = battery_status.soc
            else:
                planning_soc = self.live_tracker.state.soc_pct
            stored_price_for_plan = self.live_tracker.state.avg_stored_price_eur_kwh
            cycles_used_today = self.live_tracker.state.daily_charge_cycles
            currently_charging = self.live_tracker.state.in_charge_cycle
        else:
            self.sim_tracker.ensure_daily_reset(now)
            self.sim_tracker.initialize_stored_price_if_needed(
                ref_price, cfg.round_trip_efficiency
            )
            planning_soc = self.sim_tracker.state.soc_pct
            stored_price_for_plan = self.sim_tracker.state.avg_stored_price_eur_kwh
            cycles_used_today = self.sim_tracker.state.daily_charge_cycles
            currently_charging = self.sim_tracker.state.in_charge_cycle

        # Periodic LFP 100% cell-balancing / BMS SoC calibration
        calibration_changed = self.calibration.record_soc(soc_pct=planning_soc, now=now)
        calibration_due = self.calibration.is_due(
            now=now,
            interval_days=cfg.calibration_interval_days,
            max_soc_pct=cfg.max_soc_pct,
        )
        planning_cfg = replace(cfg, max_soc_pct=100.0) if calibration_due else cfg

        if not has_valid_prices:
            report_repair_issue(
                self.hass,
                entry_id=self.entry.entry_id,
                issue_key=ISSUE_TIBBER_PRICES_EXPIRED,
                severity="warning",
                placeholders={"fallback_mode": cfg.tibber_fallback_mode.value},
            )
            plan = self._build_outage_fallback_plan(
                now=now,
                config=cfg,
                used_cycles_today=cycles_used_today,
                detail=tibber_error or "no active or future price slots",
            )
        else:
            clear_repair_issue(
                self.hass,
                entry_id=self.entry.entry_id,
                issue_key=ISSUE_TIBBER_PRICES_EXPIRED,
            )
            load_forecast = (
                self.load_profile.build_forecast_for_slots(
                    prices, daily_consumption_kwh=cfg.daily_consumption_kwh
                )
                if cfg.adaptive_load_profile and self.load_profile.has_learned_data and prices
                else None
            )
            context = OptimizationContext(
                load_forecast_w_by_slot=load_forecast,
                current_grid_power_w=grid_power_w,
                charge_cycles_used_today=cycles_used_today,
                currently_charging=currently_charging,
            )
            plan = self.strategy.plan(
                now=now,
                prices=prices,
                current_soc_pct=planning_soc,
                stored_energy_price_eur_kwh=stored_price_for_plan,
                config=planning_cfg,
                context=context,
            )
            if calibration_due:
                plan.calibration_active = True
                if plan.current_action == ControlAction.CHARGE:
                    plan.current_reason = f"{plan.current_reason} [LFP 100% calibration]"

        # Apply manual override (if active) while preserving SoC safety limits and dry-run guard
        override_expired = self.manual_override.clear_if_expired(now)
        override_active = self.manual_override.is_active(now)
        if override_active:
            overridden_action, overridden_reason = self.manual_override.resolve_action(
                planned_action=plan.current_action,
                planned_reason=plan.current_reason,
                now=now,
                current_soc_pct=planning_soc,
                config=planning_cfg,
            )
            plan.current_action = overridden_action
            plan.current_reason = overridden_reason
            plan.recommended_charge_power_w = None

        effective_charge_w = (
            plan.recommended_charge_power_w
            if (plan.current_action == ControlAction.CHARGE and not override_active)
            else None
        )

        # Step digital twin only in simulation mode
        if cfg.simulation_mode:
            self.simulator.step(
                now=now,
                action=plan.current_action,
                price_eur_kwh=plan.current_price_eur_kwh,
                grid_power_w=grid_power_w,
                config=planning_cfg,
                charge_power_w=effective_charge_w,
            )

        last_command: BatteryCommand | None = None
        default_emulator_source = (
            "tibber_pulse_local"
            if self.pulse_enabled
            else ("ha_entity" if self.shelly_emulator_available else "none")
        )
        shelly_emulator_status = self.shelly_emulator.get_status(
            enabled=self.shelly_emulator_available and self.shelly_emulator_enabled,
            default_source=default_emulator_source,
        )
        last_error: str | None = (
            tibber_error
            or battery_status.last_error
            or pulse_status.last_error
            or shelly_emulator_status.last_error
        )
        command_cfg = (
            replace(planning_cfg, discharge_mode=DischargeMode.AUTO_SELF_CONSUMPTION)
            if (
                plan.fallback_active
                and not override_active
                and cfg.tibber_fallback_mode == TibberFallbackMode.AUTO_SELF_CONSUMPTION
            )
            else planning_cfg
        )
        try:
            if cfg.simulation_mode or battery_status.available:
                last_command = await self.battery_driver.async_apply_action(
                    action=plan.current_action,
                    config=command_cfg,
                    grid_power_w=grid_power_w,
                    charge_power_w=effective_charge_w,
                    dry_run=cfg.simulation_mode,
                )
        except BatteryDriverError as err:
            last_error = str(err)
            _LOGGER.warning("Marstek command execution failed: %s", err)

        state_changed = self._record_switch_event_if_changed(
            now=now,
            new_action=plan.current_action,
            is_live=is_live,
            command=last_command,
            price_eur_kwh=plan.current_price_eur_kwh,
            soc_pct=planning_soc,
            reason=plan.current_reason,
        )
        await self.async_persist_state(
            force=state_changed or override_expired or calibration_changed
        )

        active_savings_state = (
            self.sim_tracker.state if cfg.simulation_mode else self.live_tracker.state
        )
        active_roi = active_savings_state.compute_roi(
            now=now,
            purchase_price_eur=cfg.battery_purchase_price_eur,
        )

        resolution = getattr(self.price_provider, "last_resolution", "QUARTER_HOURLY")
        return CoordinatorData(
            plan=plan,
            battery_status=battery_status,
            sim_savings=self.sim_tracker.state,
            live_savings=self.live_tracker.state,
            config=cfg,
            pulse_status=pulse_status,
            shelly_emulator_status=shelly_emulator_status,
            load_profile=self.load_profile,
            manual_override=ManualOverrideState(
                mode=self.manual_override.mode,
                expires_at=self.manual_override.expires_at,
            ),
            calibration_state=CalibrationState(
                last_calibrated_at=self.calibration.last_calibrated_at,
                initialized_at=self.calibration.initialized_at,
            ),
            calibration_due=calibration_due,
            active_roi=active_roi,
            prices=prices,
            grid_power_w=grid_power_w,
            grid_power_source=grid_power_source,
            last_command=last_command,
            switch_history=list(self.switch_history),
            price_resolution=str(resolution),
            last_error=last_error,
            marstek_udp_metrics=_read_metrics_snapshot(self.battery_driver),
            marstek_consecutive_failures=int(
                getattr(self.battery_driver, "consecutive_failures", 0)
            ),
            shelly_udp_metrics=_read_metrics_snapshot(self.shelly_emulator),
            pulse_http_metrics=_read_metrics_snapshot(self.pulse_client),
            tibber_api_metrics=_read_metrics_snapshot(self.price_provider),
        )
