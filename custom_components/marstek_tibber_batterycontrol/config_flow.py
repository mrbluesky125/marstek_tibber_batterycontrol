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
    CONF_ASSUMED_DISCHARGE_LOAD_W,
    CONF_CAPACITY_KWH,
    CONF_CYCLE_COST_EUR_KWH,
    CONF_DAILY_CONSUMPTION_KWH,
    CONF_DISCHARGE_MODE,
    CONF_GRID_POWER_ENTITY,
    CONF_INITIAL_SIM_SOC_PCT,
    CONF_MARSTEK_HOST,
    CONF_MARSTEK_PORT,
    CONF_MAX_CHARGE_CYCLES_PER_DAY,
    CONF_MAX_CHARGE_POWER_W,
    CONF_MAX_DISCHARGE_POWER_W,
    CONF_MAX_SOC_PCT,
    CONF_MIN_PROFIT_MARGIN_EUR_KWH,
    CONF_MIN_SOC_PCT,
    CONF_POLL_INTERVAL_SECONDS,
    CONF_ROUND_TRIP_EFFICIENCY,
    CONF_SIMULATION_MODE,
    CONF_TIBBER_HOME_ID,
    CONF_TIBBER_HOME_NAME,
    CONF_TIBBER_TOKEN,
    DEFAULT_ASSUMED_DISCHARGE_LOAD_W,
    DEFAULT_CAPACITY_KWH,
    DEFAULT_CYCLE_COST_EUR_KWH,
    DEFAULT_DAILY_CONSUMPTION_KWH,
    DEFAULT_DISCHARGE_MODE,
    DEFAULT_INITIAL_SIM_SOC_PCT,
    DEFAULT_MARSTEK_PORT,
    DEFAULT_MAX_CHARGE_CYCLES_PER_DAY,
    DEFAULT_MAX_CHARGE_POWER_W,
    DEFAULT_MAX_DISCHARGE_POWER_W,
    DEFAULT_MAX_SOC_PCT,
    DEFAULT_MIN_PROFIT_MARGIN_EUR_KWH,
    DEFAULT_MIN_SOC_PCT,
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_ROUND_TRIP_EFFICIENCY,
    DEFAULT_SIMULATION_MODE,
    DOMAIN,
)
from .drivers.base import BatteryDriverError
from .drivers.marstek_udp import MarstekUdpDriver
from .providers.base import (
    PriceHome,
    PriceProviderAuthError,
    PriceProviderConnectionError,
    PriceProviderError,
)
from .providers.tibber import TibberGraphQLProvider

_LOGGER = logging.getLogger(__name__)


class MarstekTibberConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a UI config flow for Marstek Tibber Battery Control."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize temporary flow state."""
        self._user_input: dict[str, Any] = {}
        self._homes: list[PriceHome] = []

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial configuration step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            token = str(user_input[CONF_TIBBER_TOKEN]).strip()
            host = str(user_input.get(CONF_MARSTEK_HOST, "") or "").strip()
            port = int(user_input.get(CONF_MARSTEK_PORT, DEFAULT_MARSTEK_PORT))
            grid_entity = user_input.get(CONF_GRID_POWER_ENTITY) or ""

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

            # Optional reachability check if user entered a Marstek IP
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

            if not errors:
                self._user_input = {
                    CONF_TIBBER_TOKEN: token,
                    CONF_MARSTEK_HOST: host,
                    CONF_MARSTEK_PORT: port,
                    CONF_GRID_POWER_ENTITY: str(grid_entity) if grid_entity else "",
                }
                self._homes = homes
                if len(homes) == 1:
                    return await self._async_create_entry_for_home(homes[0])
                return await self.async_step_select_home()

        schema = vol.Schema(
            {
                vol.Required(CONF_TIBBER_TOKEN): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
                vol.Optional(CONF_MARSTEK_HOST, default=""): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.TEXT)
                ),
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
    """Allow tuning hardware, Shelly 3EM entity, economics and simulation settings in UI."""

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
        if user_input is not None:
            merged = dict(self.config_entry.options)
            merged.update(user_input)
            merged[CONF_MARSTEK_HOST] = str(merged.get(CONF_MARSTEK_HOST, "") or "").strip()
            merged[CONF_MARSTEK_PORT] = int(
                merged.get(CONF_MARSTEK_PORT, DEFAULT_MARSTEK_PORT)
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
                                "label": "Auto (Shelly 3EM Zero-Feed / Nulleinspeisung)",
                            },
                            {
                                "value": "passive_power",
                                "label": "Passive (Dynamic Power via HA Shelly 3EM)",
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
        return self.async_show_form(step_id="init", data_schema=schema)
