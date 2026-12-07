"""Constants for the Marstek Tibber Battery Control integration."""

from __future__ import annotations

DOMAIN = "marstek_tibber_batterycontrol"
NAME = "Marstek Tibber Battery Control"
VERSION = "1.1.0"

# Config & options keys
CONF_TIBBER_TOKEN = "tibber_token"
CONF_TIBBER_HOME_ID = "tibber_home_id"
CONF_TIBBER_HOME_NAME = "tibber_home_name"
CONF_MARSTEK_HOST = "marstek_host"
CONF_MARSTEK_PORT = "marstek_port"
CONF_GRID_POWER_ENTITY = "grid_power_entity"
CONF_PULSE_HOST = "pulse_host"
CONF_PULSE_API_TOKEN = "pulse_api_token"
CONF_PULSE_PASSWORD = "pulse_password"
CONF_PULSE_NODE_ID = "pulse_node_id"
CONF_SHELLY_EMULATOR_ENABLED = "shelly_emulator_enabled"
CONF_SHELLY_EMULATOR_PORTS = "shelly_emulator_ports"
CONF_SHELLY_EMULATOR_POWER_OFFSET_W = "shelly_emulator_power_offset_w"
CONF_ADAPTIVE_LOAD_PROFILE = "adaptive_load_profile"
CONF_BATTERY_PURCHASE_PRICE_EUR = "battery_purchase_price_eur"
CONF_MANUAL_OVERRIDE_TIMEOUT_HOURS = "manual_override_timeout_hours"

CONF_CAPACITY_KWH = "capacity_kwh"
CONF_DAILY_CONSUMPTION_KWH = "daily_consumption_kwh"
CONF_MAX_CHARGE_CYCLES_PER_DAY = "max_charge_cycles_per_day"
CONF_MIN_SOC_PCT = "min_soc_pct"
CONF_MAX_SOC_PCT = "max_soc_pct"
CONF_MAX_CHARGE_POWER_W = "max_charge_power_w"
CONF_MAX_DISCHARGE_POWER_W = "max_discharge_power_w"
CONF_ROUND_TRIP_EFFICIENCY = "round_trip_efficiency"
CONF_CYCLE_COST_EUR_KWH = "cycle_cost_eur_kwh"
CONF_MIN_PROFIT_MARGIN_EUR_KWH = "min_profit_margin_eur_kwh"
CONF_ASSUMED_DISCHARGE_LOAD_W = "assumed_discharge_load_w"
CONF_DISCHARGE_MODE = "discharge_mode"
CONF_POLL_INTERVAL_SECONDS = "poll_interval_seconds"
CONF_SIMULATION_MODE = "simulation_mode"
CONF_CONTROLLER_ENABLED = "controller_enabled"
CONF_INITIAL_SIM_SOC_PCT = "initial_sim_soc_pct"

# Defaults tuned for Marstek Venus E 3.0 (5.12 kWh AC battery)
DEFAULT_MARSTEK_PORT = 30000
DEFAULT_PULSE_NODE_ID = 1
DEFAULT_SHELLY_EMULATOR_ENABLED = False
DEFAULT_SHELLY_EMULATOR_PORTS = "1010,2220"
DEFAULT_SHELLY_EMULATOR_POWER_OFFSET_W = 0.0
DEFAULT_ADAPTIVE_LOAD_PROFILE = True
DEFAULT_BATTERY_PURCHASE_PRICE_EUR = 0.0
DEFAULT_MANUAL_OVERRIDE_TIMEOUT_HOURS = 2.0
DEFAULT_CAPACITY_KWH = 5.12
DEFAULT_DAILY_CONSUMPTION_KWH = 10.0
DEFAULT_MAX_CHARGE_CYCLES_PER_DAY = 2
DEFAULT_MIN_SOC_PCT = 10.0
DEFAULT_MAX_SOC_PCT = 95.0
DEFAULT_MAX_CHARGE_POWER_W = 2500.0
DEFAULT_MAX_DISCHARGE_POWER_W = 800.0
DEFAULT_ROUND_TRIP_EFFICIENCY = 0.80
DEFAULT_CYCLE_COST_EUR_KWH = 0.04
DEFAULT_MIN_PROFIT_MARGIN_EUR_KWH = 0.01
DEFAULT_ASSUMED_DISCHARGE_LOAD_W = 350.0
DEFAULT_DISCHARGE_MODE = "auto_self_consumption"
DEFAULT_POLL_INTERVAL_SECONDS = 30
DEFAULT_SIMULATION_MODE = True
DEFAULT_CONTROLLER_ENABLED = True
DEFAULT_INITIAL_SIM_SOC_PCT = 20.0

# Storage (keep HA Store version 1 and version payload schema internally for cross-HA compatibility)
STORAGE_VERSION = 1
STORAGE_KEY_PREFIX = f"{DOMAIN}_state"
MAX_SWITCH_HISTORY = 50

# Tibber API
TIBBER_API_URL = "https://api.tibber.com/v1-beta/gql"
TIBBER_PRICE_CACHE_TTL_SECONDS = 3600
TIBBER_TOMORROW_RETRY_HOUR = 13

# Tibber Pulse Local Bridge HTTP polling
PULSE_HTTP_TIMEOUT_SECONDS = 8.0
PULSE_METRICS_INTERVAL_SECONDS = 900.0
PULSE_NODES_INTERVAL_SECONDS = 120.0
PULSE_MAX_READ_RETRIES = 3

# Virtual Shelly Pro 3EM UDP Emulator (fed from Tibber Pulse Local or HA grid sensor)
SHELLY_EMULATOR_LIVE_CACHE_SECONDS = 1.5
SHELLY_EMULATOR_STALE_LIMIT_SECONDS = 15.0

# Marstek UDP Open API defaults
MARSTEK_UDP_TIMEOUT_SECONDS = 4.0
MARSTEK_DISCOVERY_TIMEOUT_SECONDS = 1.6
MARSTEK_MIN_SET_MODE_INTERVAL_SECONDS = 15.0
MARSTEK_PASSIVE_CD_TIME_SECONDS = 120

PLATFORMS = ["sensor", "binary_sensor", "switch", "number", "button", "select"]
