# Marstek Tibber Battery Control (Home Assistant Custom Integration)

Local, price-driven control and simulation for the **Marstek Venus E 3.0** home battery storage (5.12 kWh) using dynamic **Tibber** electricity prices and a **Shelly 3EM** smart meter.

> **Safe default:** The integration starts in **Simulation Mode (Dry-Run)** by default. While simulation mode is enabled, **no write commands are ever transmitted** to your battery. Instead, a built-in digital twin simulates charge/discharge behavior and real EUR savings using your live Tibber prices and Shelly 3EM household load.

---

## Features

- **HACS-compatible Home Assistant Custom Integration** with a full UI Config Flow & Options Flow (no YAML required) and bundled local Home Assistant brand icons (`brand/`).
- **Tibber 15-Minute & Hourly Prices:** Fetches day-ahead prices for today and tomorrow directly from the Tibber GraphQL API (`QUARTER_HOURLY` with automatic fallback to `HOURLY`) and smart two-tier caching.
- **Economic & Causal Optimizer (`SpreadSlotStrategy`):**
  - Solves the optimal 24–48 h schedule via dynamic programming, accounting for **battery storage size** (`capacity_kwh`, default 5.12 kWh), **average daily household consumption** (`daily_consumption_kwh` mapped to a realistic 24 h residential load profile), **round-trip efficiency** (default 80%), **battery cycle wear cost** (default 0.04 EUR/kWh), and **minimum profit margin**.
  - **Hard daily charge cycle limit (default: max 2 cycles/day, configurable 1–5):** Tracks charge cycles already completed today, prevents rapid toggling, and automatically selects the most profitable charge windows when multiple price valleys occur.
  - **Strictly causal & cost-preserving:** Never schedules discharges without stored energy, protects already-stored energy against discharging below its weighted purchase cost, and automatically exploits negative electricity prices.
- **Live Operation with Real EUR Savings (`LiveMeteringTracker`):**
  - Strictly decoupled from dry-run simulation: disabling Simulation Mode immediately switches planning to the **real Marstek SoC** and **live weighted stored-energy cost**, recalculating the schedule on the spot.
  - Integrates real measured Marstek power (`marstek_power`), reconstructs true household load from Shelly 3EM (`house_load = shelly − marstek`), and tracks real **Daily Savings (Live)** and **Total Savings (Live)** in EUR.
- **Switching Log & Future Schedule Visualization:**
  - Persistent switching log (`Last Switch Time` + `history` attribute) showing exactly when charging or discharging turned on/off (timestamp, `LIVE`/`SIM` mode, price, SoC, and send status).
  - Binary timeline sensors (`Charging Active`, `Discharging Active`, `Marstek Connected`) plus `Next Charge Start` and `Next Discharge Start` timestamps.
  - Future schedule (`schedule` + grouped `planned_windows`) ready out of the box for **[Statistics Graph Chart Card](https://github.com/cataseven/Statistics-Graph-Chart-Card)** (`data_attribute: schedule` with price step line, green charge bars, orange discharge bars, projected SoC curve, and a date picker reaching into tomorrow) as well as standard Home Assistant Markdown cards.
- **Digital Twin Dry-Run Simulator (Shelly 3EM):**
  - Uses your existing Shelly 3EM total power entity in Home Assistant to simulate SoC, power flow, and net EUR savings safely before enabling live control.
- **Local Wi-Fi Control for Marstek Venus E 3.0 (UDP Open API, Port 30000):**
  - 100% local, no Marstek cloud required; sequential request locking and write rate-limiting protect the battery's Wi-Fi stack.
  - Works without a configured Marstek IP (pure offline simulation), read-only alongside simulation, or in full live control mode.

---

## Extensible Architecture

The codebase cleanly separates Home Assistant glue code from pure-Python core logic and pluggable hardware/price adapters:

- `core/optimizer.py` (`OptimizationStrategy` protocol): Ships with `SpreadSlotStrategy`; easily extensible for future PV or custom load forecasts via `OptimizationContext`.
- `core/live_metering.py`, `core/simulator.py`, `core/savings.py`: Separate live metering, digital twin simulation, and weighted stored-energy cost accounting.
- `drivers/base.py` (`BatteryDriver` protocol): Ships with `MarstekUdpDriver` (local Wi-Fi UDP port 30000); ready for additional transports such as Modbus TCP.
- `providers/base.py` (`PriceProvider` protocol): Ships with `TibberGraphQLProvider`; extensible for other dynamic electricity providers.

---

## Installation in Home Assistant

### Via HACS (Recommended)
1. Open **HACS → Integrations → ⋮ (top right menu) → Custom repositories**.
2. Add this repository URL with category **Integration**.
3. Download **Marstek Tibber Battery Control** (latest versioned release) and perform a full Home Assistant restart.

### Manual Installation
Copy `custom_components/marstek_tibber_batterycontrol` into your Home Assistant `/config/custom_components/` directory and restart Home Assistant.

---

## Setup

1. **Get a Tibber API Token:** Sign in at [developer.tibber.com](https://developer.tibber.com/) and create a Personal Access Token.
2. **Optional – Enable Marstek Local Open API:**
   - Assign a static IP (DHCP reservation) to your Venus E 3.0 in your router.
   - Enable the Local Open API in the Marstek mobile app (*Settings → Open API*, default UDP port `30000`, firmware ≥ 150 recommended).
   - *Tip:* Leave the Marstek IP field empty if you want to run a pure dry-run simulation using Tibber + Shelly 3EM first.
   - *Before enabling live mode:* Disable all Manual schedules and AI mode in the Marstek app and keep **Auto (self-consumption with Shelly 3EM)** as the fallback mode.
3. **Add the Integration:** Go to **Settings → Devices & Services → Add Integration** and search for **Marstek Tibber Battery Control**:
   - Enter your Tibber API Token
   - Optional: enter your Marstek IP & UDP port (`30000`)
   - Optional (recommended): select your **Shelly 3EM total grid power sensor** (in W, e.g. `sensor.shellyem3_total_power`)
4. **Create a Dashboard:** A ready-to-use dashboard template built for **[Statistics Graph Chart Card](https://github.com/cataseven/Statistics-Graph-Chart-Card)** (future schedule graph with prices, charge/discharge bars & SoC, plus 24 h live history with `state_strip` timelines, planned windows, and switching log) is provided in [`docs/dashboard_example.yaml`](docs/dashboard_example.yaml).

---

## Development & Tests

All core optimization, simulation, live metering, Tibber provider, and Marstek UDP driver tests run locally without requiring a Home Assistant installation:

```bash
pytest
ruff check .
```