"""Config flow and options flow for Marstek Tibber Battery Control."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_ADAPTIVE_LOAD_PROFILE,
    CONF_ASSUMED_DISCHARGE_LOAD_W,
    CONF_BATTERY_PURCHASE_PRICE_EUR,
    CONF_CALIBRATION_INTERVAL_DAYS,
    CONF_CAPACITY_KWH,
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
    CONF_TIBBER_HOME_NAME,
    CONF_TIBBER_TOKEN,
    DEFAULT_ADAPTIVE_LOAD_PROFILE,
    DEFAULT_ASSUMED_DISCHARGE_LOAD_W,
    DEFAULT_BATTERY_PURCHASE_PRICE_EUR,
    DEFAULT_CALIBRATION_INTERVAL_DAYS,
    DEFAULT_CAPACITY_KWH,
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
    MARSTEK_DISCOVERY_TIMEOUT_SECONDS,
)
from .drivers.base import BatteryDriverError
from .drivers.marstek_udp import (
    DiscoveredMarstekDevice,
    MarstekUdpDriver,
    async_discover_marstek_devices,
)
from .providers.base import (
    PriceHome,
    PriceProviderAuthError,
    PriceProviderConnectionError,
    PriceProviderError,
)
from .providers.shelly_udp_emulator import parse_udp_ports
from .providers.tibber import TibberGraphQLProvider
from .providers.tibber_pulse_local import (
    PulseLocalAuthError,
    PulseLocalConnectionError,
    PulseLocalError,
    PulseLocalParseError,
    TibberPulseLocalClient,
    normalize_pulse_host,
)

_LOGGER = logging.getLogger(__name__)


async def _async_validate_pulse_settings(
    *,
    session: Any,
    host: str,
    api_token: str,
    password: str,
    node_id: int,
) -> str | None:
    """Validate optional Tibber Pulse Local settings; return translation error key or None."""
    if not host:
        return None
    if not api_token and not password:
        return "missing_pulse_credentials"

    client = TibberPulseLocalClient(
        host=host,
        session=session,
        api_token=api_token,
        password=password,
        node_id=node_id,
        timeout_s=6.0,
        max_retries=2,
    )
    try:
        await client.async_test_connection()
    except PulseLocalAuthError as err:
        _LOGGER.warning("Tibber Pulse Local auth failed at %s: %s", host, err)
        return "invalid_pulse_auth"
    except PulseLocalParseError as err:
        _LOGGER.warning("Tibber Pulse Local returned unreadable data at %s: %s", host, err)
        return "pulse_no_data"
    except (PulseLocalConnectionError, PulseLocalError) as err:
        _LOGGER.warning("Tibber Pulse Local not reachable at %s: %s", host, err)
        return "cannot_connect_pulse"
    return None


class MarstekTibberConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a UI config flow for Marstek Tibber Battery Control."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize temporary flow state."""
        self._user_input: dict[str, Any] = {}
        self._homes: list[PriceHome] = []
        self._discovered_devices: list[DiscoveredMarstekDevice] = []
        self._discovery_done: bool = False

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial configuration step."""
        errors: dict[str, str] = {}

        if user_input is None and not self._discovery_done:
            self._discovered_devices = await async_discover_marstek_devices(
                timeout_s=MARSTEK_DISCOVERY_TIMEOUT_SECONDS
            )
            self._discovery_done = True

        if user_input is not None:
            token = str(user_input[CONF_TIBBER_TOKEN]).strip()
            host = str(user_input.get(CONF_MARSTEK_HOST, "") or "").strip()
            port = int(user_input.get(CONF_MARSTEK_PORT, DEFAULT_MARSTEK_PORT))
            grid_entity = str(user_input.get(CONF_GRID_POWER_ENTITY) or "").strip()
            pulse_host = normalize_pulse_host(str(user_input.get(CONF_PULSE_HOST, "") or ""))
            pulse_api_token = str(user_input.get(CONF_PULSE_API_TOKEN, "") or "").strip()
            pulse_password = str(user_input.get(CONF_PULSE_PASSWORD, "") or "").strip()
            pulse_node_id = max(
                1, int(user_input.get(CONF_PULSE_NODE_ID, DEFAULT_PULSE_NODE_ID))
            )

            session = async_get_clientsession(self.hass)
            provider = TibberGraphQLProvider(access_token=token, session=session)

            try:
                homes = await provider.async_get_homes()
            except PriceProviderAuthError:
                errors["base"] = "invalid_auth"
            except PriceProviderConnectionError:
                errors["base"] = "cannot_connect_tibber"
            except PriceProviderError as err:
                _LOGGER.warning("Unexpected Tibber error during config flow: %s", err)
                errors["base"] = "cannot_connect_tibber"
            else:
                if not homes:
                    errors["base"] = "no_tibber_homes"

            # Optional reachability check if user entered/selected a Marstek IP
            if not errors and host:
                driver = MarstekUdpDriver(host=host, port=port, timeout_s=3.0)
                try:
                    await driver.async_ping()
                except BatteryDriverError as err:
                    _LOGGER.warning(
                        "Marstek Venus E 3.0 not reachable at %s:%s during setup: %s",
                        host,
                        port,
                        err,
                    )
                    errors["base"] = "cannot_connect_marstek"

            # Optional reachability & decode check if user entered a Tibber Pulse Bridge host
            if not errors and pulse_host:
                pulse_err = await _async_validate_pulse_settings(
                    session=session,
                    host=pulse_host,
                    api_token=pulse_api_token,
                    password=pulse_password,
                    node_id=pulse_node_id,
                )
                if pulse_err:
                    errors["base"] = pulse_err

            if not errors:
                shelly_emulator_enabled = bool(
                    user_input.get(
                        CONF_SHELLY_EMULATOR_ENABLED, DEFAULT_SHELLY_EMULATOR_ENABLED
                    )
                )
                self._user_input = {
                    CONF_TIBBER_TOKEN: token,
                    CONF_MARSTEK_HOST: host,
                    CONF_MARSTEK_PORT: port,
                    CONF_GRID_POWER_ENTITY: grid_entity,
                    CONF_PULSE_HOST: pulse_host,
                    CONF_PULSE_API_TOKEN: pulse_api_token,
                    CONF_PULSE_PASSWORD: pulse_password,
                    CONF_PULSE_NODE_ID: pulse_node_id,
                    CONF_SHELLY_EMULATOR_ENABLED: shelly_emulator_enabled
                    and bool(pulse_host or grid_entity),
                }
                self._homes = homes
                if len(homes) == 1:
                    return await self._async_create_entry_for_home(homes[0])
                return await self.async_step_select_home()

        if self._discovered_devices:
            marstek_options = [
                {"value": dev.host, "label": dev.display_label}
                for dev in self._discovered_devices
            ]
            marstek_options.append(
                {"value": "", "label": "None (Offline simulation / enter IP manually)"}
            )
            marstek_host_selector: Any = SelectSelector(
                SelectSelectorConfig(
                    options=marstek_options,
                    mode=SelectSelectorMode.DROPDOWN,
                    custom_value=True,
                )
            )
            default_marstek_host = self._discovered_devices[0].host
        else:
            marstek_host_selector = TextSelector(
                TextSelectorConfig(type=TextSelectorType.TEXT)
            )
            default_marstek_host = ""

        schema = vol.Schema(
            {
                vol.Required(CONF_TIBBER_TOKEN): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
                vol.Optional(
                    CONF_MARSTEK_HOST, default=default_marstek_host
                ): marstek_host_selector,
                vol.Optional(
                    CONF_MARSTEK_PORT, default=DEFAULT_MARSTEK_PORT
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1024, max=65535, step=1, mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Optional(CONF_GRID_POWER_ENTITY): EntitySelector(
                    EntitySelectorConfig(domain="sensor", device_class="power")
                ),
                vol.Optional(CONF_PULSE_HOST, default=""): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.TEXT)
                ),
                vol.Optional(CONF_PULSE_API_TOKEN, default=""): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
                vol.Optional(CONF_PULSE_PASSWORD, default=""): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
                vol.Optional(
                    CONF_PULSE_NODE_ID, default=DEFAULT_PULSE_NODE_ID
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1, max=25, step=1, mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Optional(
                    CONF_SHELLY_EMULATOR_ENABLED,
                    default=DEFAULT_SHELLY_EMULATOR_ENABLED,
                ): BooleanSelector(),
            }
        )

        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_select_home(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user choose a Tibber home when multiple homes exist."""
        if user_input is not None:
            selected_id = str(user_input[CONF_TIBBER_HOME_ID])
            home = next(
                (h for h in self._homes if h.home_id == selected_id), self._homes[0]
            )
            return await self._async_create_entry_for_home(home)

        options = [
            {"value": h.home_id, "label": f"{h.name} ({h.home_id[:8]})"}
            for h in self._homes
        ]
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_TIBBER_HOME_ID, default=self._homes[0].home_id
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=options, mode=SelectSelectorMode.DROPDOWN
                    )
                )
            }
        )
        return self.async_show_form(step_id="select_home", data_schema=schema)

    async def _async_create_entry_for_home(self, home: PriceHome) -> ConfigFlowResult:
        """Finalize creation of the Home Assistant config entry."""
        await self.async_set_unique_id(f"marstek_tibber_{home.home_id}")
        self._abort_if_unique_id_configured()

        initial_emulator_enabled = bool(
            self._user_input.get(
                CONF_SHELLY_EMULATOR_ENABLED, DEFAULT_SHELLY_EMULATOR_ENABLED
            )
        )
        data = {
            **self._user_input,
            CONF_TIBBER_HOME_ID: home.home_id,
            CONF_TIBBER_HOME_NAME: home.name,
        }
        title = f"Marstek Tibber ({home.name})"
        return self.async_create_entry(
            title=title,
            data=data,
            options={
                CONF_SIMULATION_MODE: DEFAULT_SIMULATION_MODE,
                CONF_SHELLY_EMULATOR_ENABLED: initial_emulator_enabled,
                CONF_SHELLY_EMULATOR_PORTS: DEFAULT_SHELLY_EMULATOR_PORTS,
                CONF_SHELLY_EMULATOR_POWER_OFFSET_W: DEFAULT_SHELLY_EMULATOR_POWER_OFFSET_W,
                CONF_ADAPTIVE_LOAD_PROFILE: DEFAULT_ADAPTIVE_LOAD_PROFILE,
                CONF_MANUAL_OVERRIDE_TIMEOUT_HOURS: DEFAULT_MANUAL_OVERRIDE_TIMEOUT_HOURS,
                CONF_BATTERY_PURCHASE_PRICE_EUR: DEFAULT_BATTERY_PURCHASE_PRICE_EUR,
                CONF_CAPACITY_KWH: DEFAULT_CAPACITY_KWH,
                CONF_DAILY_CONSUMPTION_KWH: DEFAULT_DAILY_CONSUMPTION_KWH,
                CONF_MAX_CHARGE_CYCLES_PER_DAY: DEFAULT_MAX_CHARGE_CYCLES_PER_DAY,
                CONF_MIN_SOC_PCT: DEFAULT_MIN_SOC_PCT,
                CONF_MAX_SOC_PCT: DEFAULT_MAX_SOC_PCT,
                CONF_MAX_CHARGE_POWER_W: DEFAULT_MAX_CHARGE_POWER_W,
                CONF_MAX_DISCHARGE_POWER_W: DEFAULT_MAX_DISCHARGE_POWER_W,
                CONF_ROUND_TRIP_EFFICIENCY: DEFAULT_ROUND_TRIP_EFFICIENCY,
                CONF_CYCLE_COST_EUR_KWH: DEFAULT_CYCLE_COST_EUR_KWH,
                CONF_MIN_PROFIT_MARGIN_EUR_KWH: DEFAULT_MIN_PROFIT_MARGIN_EUR_KWH,
                CONF_ASSUMED_DISCHARGE_LOAD_W: DEFAULT_ASSUMED_DISCHARGE_LOAD_W,
                CONF_DISCHARGE_MODE: DEFAULT_DISCHARGE_MODE,
                CONF_POLL_INTERVAL_SECONDS: DEFAULT_POLL_INTERVAL_SECONDS,
                CONF_INITIAL_SIM_SOC_PCT: DEFAULT_INITIAL_SIM_SOC_PCT,
            },
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow handler."""
        return MarstekTibberOptionsFlow()


class MarstekTibberOptionsFlow(OptionsFlow):
    """Allow tuning hardware, Tibber Pulse Local, Shelly 3EM UDP emulator, economics and simulation settings in UI."""

    def _current(self, key: str, default: Any) -> Any:
        if key in self.config_entry.options:
            return self.config_entry.options[key]
        if key in self.config_entry.data:
            return self.config_entry.data[key]
        return default

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Display and save the options form."""
        errors: dict[str, str] = {}

        if user_input is not None:
            merged = dict(self.config_entry.options)
            merged.update(user_input)
            merged[CONF_MARSTEK_HOST] = str(merged.get(CONF_MARSTEK_HOST, "") or "").strip()
            merged[CONF_MARSTEK_PORT] = int(
                merged.get(CONF_MARSTEK_PORT, DEFAULT_MARSTEK_PORT)
            )
            new_pulse_host = normalize_pulse_host(str(merged.get(CONF_PULSE_HOST, "") or ""))
            new_pulse_token = str(merged.get(CONF_PULSE_API_TOKEN, "") or "").strip()
            new_pulse_password = str(merged.get(CONF_PULSE_PASSWORD, "") or "").strip()
            new_pulse_node_id = max(
                1, int(merged.get(CONF_PULSE_NODE_ID, DEFAULT_PULSE_NODE_ID))
            )
            merged[CONF_PULSE_HOST] = new_pulse_host
            merged[CONF_PULSE_API_TOKEN] = new_pulse_token
            merged[CONF_PULSE_PASSWORD] = new_pulse_password
            merged[CONF_PULSE_NODE_ID] = new_pulse_node_id

            raw_shelly_ports = str(
                merged.get(CONF_SHELLY_EMULATOR_PORTS, DEFAULT_SHELLY_EMULATOR_PORTS)
                or DEFAULT_SHELLY_EMULATOR_PORTS
            ).strip()
            try:
                parsed_ports = parse_udp_ports(raw_shelly_ports)
                merged[CONF_SHELLY_EMULATOR_PORTS] = ",".join(str(p) for p in parsed_ports)
            except ValueError:
                errors["base"] = "invalid_shelly_ports"

            merged[CONF_SHELLY_EMULATOR_ENABLED] = bool(
                merged.get(CONF_SHELLY_EMULATOR_ENABLED, DEFAULT_SHELLY_EMULATOR_ENABLED)
            )
            merged[CONF_SHELLY_EMULATOR_POWER_OFFSET_W] = float(
                merged.get(
                    CONF_SHELLY_EMULATOR_POWER_OFFSET_W,
                    DEFAULT_SHELLY_EMULATOR_POWER_OFFSET_W,
                )
            )
            merged[CONF_ADAPTIVE_LOAD_PROFILE] = bool(
                merged.get(CONF_ADAPTIVE_LOAD_PROFILE, DEFAULT_ADAPTIVE_LOAD_PROFILE)
            )
            merged[CONF_MANUAL_OVERRIDE_TIMEOUT_HOURS] = max(
                0.0,
                float(
                    merged.get(
                        CONF_MANUAL_OVERRIDE_TIMEOUT_HOURS,
                        DEFAULT_MANUAL_OVERRIDE_TIMEOUT_HOURS,
                    )
                ),
            )
            merged[CONF_BATTERY_PURCHASE_PRICE_EUR] = max(
                0.0,
                float(
                    merged.get(
                        CONF_BATTERY_PURCHASE_PRICE_EUR,
                        DEFAULT_BATTERY_PURCHASE_PRICE_EUR,
                    )
                ),
            )

            merged[CONF_DYNAMIC_CHARGE_PACING] = bool(
                merged.get(CONF_DYNAMIC_CHARGE_PACING, DEFAULT_DYNAMIC_CHARGE_PACING)
            )
            merged[CONF_CALIBRATION_INTERVAL_DAYS] = max(
                0,
                min(
                    90,
                    int(
                        round(
                            float(
                                merged.get(
                                    CONF_CALIBRATION_INTERVAL_DAYS,
                                    DEFAULT_CALIBRATION_INTERVAL_DAYS,
                                )
                            )
                        )
                    ),
                ),
            )
            raw_fb = str(
                merged.get(CONF_TIBBER_FALLBACK_MODE, DEFAULT_TIBBER_FALLBACK_MODE)
            )
            merged[CONF_TIBBER_FALLBACK_MODE] = (
                raw_fb
                if raw_fb in ("auto_self_consumption", "hold")
                else DEFAULT_TIBBER_FALLBACK_MODE
            )

            merged[CONF_MAX_CHARGE_CYCLES_PER_DAY] = int(
                round(
                    float(
                        merged.get(
                            CONF_MAX_CHARGE_CYCLES_PER_DAY,
                            DEFAULT_MAX_CHARGE_CYCLES_PER_DAY,
                        )
                    )
                )
            )
            merged[CONF_POLL_INTERVAL_SECONDS] = int(
                merged.get(CONF_POLL_INTERVAL_SECONDS, DEFAULT_POLL_INTERVAL_SECONDS)
            )
            if CONF_GRID_POWER_ENTITY not in user_input:
                merged[CONF_GRID_POWER_ENTITY] = ""

            prev_pulse_host = normalize_pulse_host(str(self._current(CONF_PULSE_HOST, "") or ""))
            prev_pulse_token = str(self._current(CONF_PULSE_API_TOKEN, "") or "").strip()
            prev_pulse_password = str(self._current(CONF_PULSE_PASSWORD, "") or "").strip()
            prev_pulse_node_id = max(
                1, int(self._current(CONF_PULSE_NODE_ID, DEFAULT_PULSE_NODE_ID))
            )
            pulse_changed = (
                new_pulse_host != prev_pulse_host
                or new_pulse_token != prev_pulse_token
                or new_pulse_password != prev_pulse_password
                or new_pulse_node_id != prev_pulse_node_id
            )

            if not errors and new_pulse_host and not (new_pulse_token or new_pulse_password):
                errors["base"] = "missing_pulse_credentials"
            elif not errors and new_pulse_host and pulse_changed:
                session = async_get_clientsession(self.hass)
                pulse_err = await _async_validate_pulse_settings(
                    session=session,
                    host=new_pulse_host,
                    api_token=new_pulse_token,
                    password=new_pulse_password,
                    node_id=new_pulse_node_id,
                )
                if pulse_err:
                    errors["base"] = pulse_err

            if not errors:
                return self.async_create_entry(title="", data=merged)

        current_grid_entity = self._current(CONF_GRID_POWER_ENTITY, "")
        grid_field = (
            vol.Optional(CONF_GRID_POWER_ENTITY, default=current_grid_entity)
            if current_grid_entity
            else vol.Optional(CONF_GRID_POWER_ENTITY)
        )

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_SIMULATION_MODE,
                    default=bool(self._current(CONF_SIMULATION_MODE, DEFAULT_SIMULATION_MODE)),
                ): BooleanSelector(),
                vol.Optional(
                    CONF_MARSTEK_HOST,
                    default=str(self._current(CONF_MARSTEK_HOST, "") or ""),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                vol.Required(
                    CONF_MARSTEK_PORT,
                    default=int(self._current(CONF_MARSTEK_PORT, DEFAULT_MARSTEK_PORT)),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1024, max=65535, step=1, mode=NumberSelectorMode.BOX
                    )
                ),
                grid_field: EntitySelector(
                    EntitySelectorConfig(domain="sensor", device_class="power")
                ),
                vol.Optional(
                    CONF_PULSE_HOST,
                    default=str(self._current(CONF_PULSE_HOST, "") or ""),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                vol.Optional(
                    CONF_PULSE_API_TOKEN,
                    default=str(self._current(CONF_PULSE_API_TOKEN, "") or ""),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                vol.Optional(
                    CONF_PULSE_PASSWORD,
                    default=str(self._current(CONF_PULSE_PASSWORD, "") or ""),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                vol.Required(
                    CONF_PULSE_NODE_ID,
                    default=int(self._current(CONF_PULSE_NODE_ID, DEFAULT_PULSE_NODE_ID)),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1, max=25, step=1, mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Required(
                    CONF_SHELLY_EMULATOR_ENABLED,
                    default=bool(
                        self._current(
                            CONF_SHELLY_EMULATOR_ENABLED, DEFAULT_SHELLY_EMULATOR_ENABLED
                        )
                    ),
                ): BooleanSelector(),
                vol.Required(
                    CONF_SHELLY_EMULATOR_PORTS,
                    default=str(
                        self._current(
                            CONF_SHELLY_EMULATOR_PORTS, DEFAULT_SHELLY_EMULATOR_PORTS
                        )
                        or DEFAULT_SHELLY_EMULATOR_PORTS
                    ),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                vol.Required(
                    CONF_SHELLY_EMULATOR_POWER_OFFSET_W,
                    default=float(
                        self._current(
                            CONF_SHELLY_EMULATOR_POWER_OFFSET_W,
                            DEFAULT_SHELLY_EMULATOR_POWER_OFFSET_W,
                        )
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=-500, max=500, step=5, unit_of_measurement="W", mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Required(
                    CONF_ADAPTIVE_LOAD_PROFILE,
                    default=bool(
                        self._current(
                            CONF_ADAPTIVE_LOAD_PROFILE, DEFAULT_ADAPTIVE_LOAD_PROFILE
                        )
                    ),
                ): BooleanSelector(),
                vol.Required(
                    CONF_MANUAL_OVERRIDE_TIMEOUT_HOURS,
                    default=float(
                        self._current(
                            CONF_MANUAL_OVERRIDE_TIMEOUT_HOURS,
                            DEFAULT_MANUAL_OVERRIDE_TIMEOUT_HOURS,
                        )
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0.0, max=24.0, step=0.5, unit_of_measurement="h", mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Required(
                    CONF_BATTERY_PURCHASE_PRICE_EUR,
                    default=float(
                        self._current(
                            CONF_BATTERY_PURCHASE_PRICE_EUR,
                            DEFAULT_BATTERY_PURCHASE_PRICE_EUR,
                        )
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0.0, max=25000.0, step=50.0, unit_of_measurement="EUR", mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Required(
                    CONF_CAPACITY_KWH,
                    default=float(self._current(CONF_CAPACITY_KWH, DEFAULT_CAPACITY_KWH)),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1.0, max=30.0, step=0.01, unit_of_measurement="kWh", mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Required(
                    CONF_DAILY_CONSUMPTION_KWH,
                    default=float(
                        self._current(
                            CONF_DAILY_CONSUMPTION_KWH, DEFAULT_DAILY_CONSUMPTION_KWH
                        )
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1.0, max=60.0, step=0.5, unit_of_measurement="kWh", mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Required(
                    CONF_MAX_CHARGE_CYCLES_PER_DAY,
                    default=int(
                        self._current(
                            CONF_MAX_CHARGE_CYCLES_PER_DAY,
                            DEFAULT_MAX_CHARGE_CYCLES_PER_DAY,
                        )
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1, max=5, step=1, mode=NumberSelectorMode.SLIDER
                    )
                ),
                vol.Required(
                    CONF_MIN_SOC_PCT,
                    default=float(self._current(CONF_MIN_SOC_PCT, DEFAULT_MIN_SOC_PCT)),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=5, max=50, step=1, unit_of_measurement="%", mode=NumberSelectorMode.SLIDER
                    )
                ),
                vol.Required(
                    CONF_MAX_SOC_PCT,
                    default=float(self._current(CONF_MAX_SOC_PCT, DEFAULT_MAX_SOC_PCT)),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=50, max=100, step=1, unit_of_measurement="%", mode=NumberSelectorMode.SLIDER
                    )
                ),
                vol.Required(
                    CONF_MAX_CHARGE_POWER_W,
                    default=float(
                        self._current(CONF_MAX_CHARGE_POWER_W, DEFAULT_MAX_CHARGE_POWER_W)
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=200, max=2500, step=50, unit_of_measurement="W", mode=NumberSelectorMode.SLIDER
                    )
                ),
                vol.Required(
                    CONF_MAX_DISCHARGE_POWER_W,
                    default=float(
                        self._current(CONF_MAX_DISCHARGE_POWER_W, DEFAULT_MAX_DISCHARGE_POWER_W)
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=200, max=2500, step=50, unit_of_measurement="W", mode=NumberSelectorMode.SLIDER
                    )
                ),
                vol.Required(
                    CONF_ROUND_TRIP_EFFICIENCY,
                    default=float(
                        self._current(CONF_ROUND_TRIP_EFFICIENCY, DEFAULT_ROUND_TRIP_EFFICIENCY)
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0.55, max=0.98, step=0.01, mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Required(
                    CONF_CYCLE_COST_EUR_KWH,
                    default=float(
                        self._current(CONF_CYCLE_COST_EUR_KWH, DEFAULT_CYCLE_COST_EUR_KWH)
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0.0, max=0.25, step=0.005, unit_of_measurement="EUR/kWh", mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Required(
                    CONF_MIN_PROFIT_MARGIN_EUR_KWH,
                    default=float(
                        self._current(
                            CONF_MIN_PROFIT_MARGIN_EUR_KWH, DEFAULT_MIN_PROFIT_MARGIN_EUR_KWH
                        )
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0.0, max=0.20, step=0.005, unit_of_measurement="EUR/kWh", mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Required(
                    CONF_ASSUMED_DISCHARGE_LOAD_W,
                    default=float(
                        self._current(
                            CONF_ASSUMED_DISCHARGE_LOAD_W, DEFAULT_ASSUMED_DISCHARGE_LOAD_W
                        )
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=50, max=2500, step=25, unit_of_measurement="W", mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Required(
                    CONF_DISCHARGE_MODE,
                    default=str(self._current(CONF_DISCHARGE_MODE, DEFAULT_DISCHARGE_MODE)),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            {
                                "value": "auto_self_consumption",
                                "label": "Auto (Shelly 3EM Zero-Feed Self-Consumption)",
                            },
                            {
                                "value": "passive_power",
                                "label": "Passive (Dynamic Power via Grid Meter)",
                            },
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(
                    CONF_DYNAMIC_CHARGE_PACING,
                    default=bool(
                        self._current(
                            CONF_DYNAMIC_CHARGE_PACING, DEFAULT_DYNAMIC_CHARGE_PACING
                        )
                    ),
                ): BooleanSelector(),
                vol.Required(
                    CONF_CALIBRATION_INTERVAL_DAYS,
                    default=int(
                        self._current(
                            CONF_CALIBRATION_INTERVAL_DAYS,
                            DEFAULT_CALIBRATION_INTERVAL_DAYS,
                        )
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0, max=90, step=1, unit_of_measurement="d", mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Required(
                    CONF_TIBBER_FALLBACK_MODE,
                    default=str(
                        self._current(
                            CONF_TIBBER_FALLBACK_MODE, DEFAULT_TIBBER_FALLBACK_MODE
                        )
                    ),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            {
                                "value": "auto_self_consumption",
                                "label": "Auto (Self-Consumption via Shelly / CT)",
                            },
                            {
                                "value": "hold",
                                "label": "Hold (Passive 0 W Standby)",
                            },
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(
                    CONF_POLL_INTERVAL_SECONDS,
                    default=int(
                        self._current(CONF_POLL_INTERVAL_SECONDS, DEFAULT_POLL_INTERVAL_SECONDS)
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=15, max=300, step=5, unit_of_measurement="s", mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Required(
                    CONF_INITIAL_SIM_SOC_PCT,
                    default=float(
                        self._current(CONF_INITIAL_SIM_SOC_PCT, DEFAULT_INITIAL_SIM_SOC_PCT)
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=10, max=100, step=5, unit_of_measurement="%", mode=NumberSelectorMode.SLIDER
                    )
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
