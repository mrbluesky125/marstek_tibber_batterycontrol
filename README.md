# Marstek Tibber Battery Control (Home Assistant Custom Integration)

Local, price-driven control and simulation for the **Marstek Venus E 3.0** home battery storage (5.12 kWh) using dynamic **Tibber** electricity prices and live smart meter telemetry via **Tibber Pulse Local** (direct LAN/Wi-Fi Bridge polling) and/or **Shelly 3EM**.

> **Safe default:** The integration starts in **Simulation Mode (Dry-Run)** by default. While simulation mode is enabled, **no write commands are ever transmitted** to your battery. Instead, a built-in digital twin simulates charge/discharge behavior and real EUR savings using your live Tibber prices and measured household load.

---

## Features

- **HACS-compatible Home Assistant Custom Integration** with a full UI Config Flow & Options Flow (no YAML required) and bundled local Home Assistant brand icons (`brand/`).
- **Tibber 15-Minute & Hourly Prices:** Fetches day-ahead prices for today and tomorrow directly from the Tibber GraphQL API (`QUARTER_HOURLY` with automatic fallback to `HOURLY`) and smart two-tier caching (automatically checking for tomorrow's prices after 13:00).
- **Direct Local Tibber Pulse Bridge Support (Zero Cloud Dependency):**
  - Polls your **Tibber Pulse Bridge** directly over the local network via HTTP (no WebSocket contention with other integrations, no external PyPI dependencies).
  - Supports both **classic Bridge firmware** (`/data.json`, `/metrics.json`, Basic Auth `admin:<password>`) and **newer Bridge firmware ≥ 1794 / 2062** (`/node_data.json`, `/node_metrics.json`, Bearer API Token), with automatic firmware detection.
  - Built-in pure-Python **SML 1.04** (with CRC-16/X.25 verification and transient buffer retry), **IEC 62056-21 / Logarex plaintext OBIS**, and **JSON** decoders.
  - Exposes live **Total Grid Power (W)**, **Per-Phase Power L1/L2/L3 (W)**, **Phase Voltages L1/L2/L3 (V)**, **Phase Currents L1/L2/L3 (A)**, **Grid Frequency (Hz)**, **Total Grid Import & Export (kWh)**, plus diagnostic **Pulse Battery (%)**, **Signal Strength (dBm / LQI)**, and **Tibber Pulse Connected** status whenever a Pulse Bridge host is configured.
  - Feeds live signed grid power directly into both `LiveMeteringTracker` and `BatterySimulator`, with automatic fallback to an optional Shelly 3EM / HA grid power entity.
  - Local bridge protocol design inspired by [`marq24/ha-tibber-pulse-local`](https://github.com/marq24/ha-tibber-pulse-local).
- **Built-In Shelly Pro 3EM UDP Emulator (Virtual Smart Meter for Marstek):**
  - Re-serves live **Tibber Pulse Local** readings directly as a **virtual Shelly Pro 3EM** over local UDP JSON-RPC (`EM.GetStatus`, `EM1.GetStatus`, `EMData.GetStatus`, `Shelly.GetDeviceInfo`, `Shelly.GetStatus`, `EM.GetCTTypes`) on ports **`1010` and `2220`** simultaneously (configurable), plus best-effort mDNS (`_shelly._tcp.local.`) advertisement via Home Assistant's built-in Zeroconf.
  - Uses a fast ~1.5 s single-flight live cache against the local Pulse Bridge and per-battery duplicate-poll coalescing so your **Marstek Venus E 3.0** can run smooth local **Zero-Feed Self-Consumption (`Auto` mode)** directly from your Tibber Pulse — without needing a physical Shelly Pro 3EM or extra CT clamps.
  - Includes a live **Shelly 3EM UDP Emulator** switch, an optional configurable **power offset (W)**, and a diagnostic **Shelly 3EM Emulator Active** binary sensor showing bound ports, device ID, last polling battery IP, request counter, and last sent power.
- **Economic & Causal Optimizer (`SpreadSlotStrategy`):**
  - Solves the optimal 24–48 h schedule via dynamic programming, accounting for **battery storage size** (`capacity_kwh`, default 5.12 kWh), **average daily household consumption** (`daily_consumption_kwh` mapped to a realistic 24 h residential load profile), **round-trip efficiency** (default 80%), **battery cycle wear cost** (default 0.04 EUR/kWh), and **minimum profit margin**.
  - **Hard daily charge cycle limit (default: max 2 cycles/day, configurable 1–5):** Tracks charge cycles already completed today, prevents rapid toggling, and automatically selects the most profitable charge windows when multiple price valleys occur.
  - **Strictly causal & cost-preserving:** Never schedules discharges without stored energy, protects already-stored energy against discharging below its weighted purchase cost, and automatically exploits negative electricity prices.
- **Live Operation with Real EUR Savings (`LiveMeteringTracker`):**
  - Strictly decoupled from dry-run simulation: disabling Simulation Mode immediately switches planning to the **real Marstek SoC** and **live weighted stored-energy cost**, recalculating the schedule on the spot.
  - Integrates real measured Marstek power (`marstek_power`), reconstructs true household load from your grid meter (`house_load = grid_power − marstek_power`), and tracks real **Daily Savings (Live)** and **Total Savings (Live)** in EUR.
- **Switching Log & Future Schedule Visualization:**
  - Persistent switching log (`Last Switch Time` + `history` attribute) showing exactly when charging or discharging turned on/off (timestamp, `LIVE`/`SIM` mode, price, SoC, and send status).
  - Binary timeline sensors (`Charging Active`, `Discharging Active`, `Marstek Connected`, and optional `Tibber Pulse Connected` / `Shelly 3EM Emulator Active`) plus `Next Charge Start` and `Next Discharge Start` timestamps.
  - Future schedule (`schedule` + grouped `planned_windows`) ready out of the box for **[Statistics Graph Chart Card](https://github.com/cataseven/Statistics-Graph-Chart-Card)** (`data_attribute: schedule` with price step line, shaded green charge & orange discharge step areas, dashed projected SoC curve, and a date picker reaching into tomorrow) as well as standard Home Assistant Markdown cards.
- **Digital Twin Dry-Run Simulator:**
  - Uses your live **Tibber Pulse Local** reading or existing **Shelly 3EM** total power entity in Home Assistant to simulate SoC, power flow, and net EUR savings safely before enabling live control.
- **Local Wi-Fi Control for Marstek Venus E 3.0 (UDP Open API, Port 30000):**
  - 100% local, no Marstek cloud required; sequential request locking and write rate-limiting protect the battery's Wi-Fi stack.
  - Works without a configured Marstek IP (pure offline simulation), read-only alongside simulation, or in full live control mode.

---

## Extensible Architecture

The codebase cleanly separates Home Assistant glue code from pure-Python core logic and pluggable hardware/price adapters:

- `core/optimizer.py` (`OptimizationStrategy` protocol): Ships with `SpreadSlotStrategy`; easily extensible for future PV or custom load forecasts via `OptimizationContext`.
- `core/live_metering.py`, `core/simulator.py`, `core/savings.py`: Separate live metering, digital twin simulation, and weighted stored-energy cost accounting.
- `drivers/base.py` (`BatteryDriver` protocol): Ships with `MarstekUdpDriver` (local Wi-Fi UDP port 30000); ready for additional transports such as Modbus TCP.
- `providers/base.py` (`PriceProvider` protocol): Ships with `TibberGraphQLProvider` (dynamic prices), `providers/tibber_pulse_local.py` (`TibberPulseLocalClient` for direct local Tibber Pulse Bridge polling and SML/OBIS decoding), and `providers/shelly_udp_emulator.py` (`ShellyPro3EmUdpEmulator` for local Shelly Pro 3EM UDP JSON-RPC emulation).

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

1. **Get a Tibber API Token:** Sign in at [developer.tibber.com](https://developer.tibber.com/) and create a Personal Access Token (for day-ahead prices).
2. **Optional – Enable Marstek Local Open API:**
   - Assign a static IP (DHCP reservation) to your Venus E 3.0 in your router.
   - Enable the Local Open API in the Marstek mobile app (*Settings → Open API*, default UDP port `30000`, firmware ≥ 150 recommended).
   - *Tip:* Leave the Marstek IP field empty if you want to run a pure dry-run simulation first.
   - *Before enabling live mode:* Disable all Manual schedules and AI mode in the Marstek app and keep **Auto (self-consumption with Shelly 3EM)** as the fallback mode.
3. **Optional – Enable Local Access on your Tibber Pulse Bridge:**
   - Enable the Bridge's local web interface (if not already active) and assign a static IP in your router (or use `tibber-bridge`).
   - On **Bridge firmware ≥ 2062 (Dec 2026+)**, create a local **API Token** in the Bridge web UI; on **classic firmware**, use the **Bridge admin password** printed on the device.
   - To expose per-phase power (L1/L2/L3), voltages, currents, and frequency, ensure your digital electricity meter's extended info (`INF = ON`) is unlocked with your grid operator's PIN.
4. **Optional – Pair Virtual Shelly Pro 3EM with Marstek Venus E 3.0:**
   - Enable **Emulate Shelly Pro 3EM over UDP** in the integration options or via the **Shelly 3EM UDP Emulator** switch (listens on UDP ports `1010` and `2220` by default).
   - In the Marstek app, go to **CT / Energy Meter → Shelly Pro 3EM** (ensure Home Assistant and the Marstek battery are on the same LAN/subnet so UDP broadcast/mDNS discovery works).
   - Check the attributes of `binary_sensor.<device_prefix>_shelly_3em_emulator_active` to verify `bound_ports`, `last_client_ip`, and `requests_served`.
5. **Add the Integration:** Go to **Settings → Devices & Services → Add Integration** and search for **Marstek Tibber Battery Control**:
   - Enter your Tibber API Token
   - Optional: enter your Marstek IP & UDP port (`30000`)
   - Optional: select a **Shelly 3EM / HA grid power sensor** (in W, e.g. `sensor.shellyem3_total_power`)
   - Optional: enter your **Tibber Pulse Bridge IP/hostname**, **API Token** or **Admin Password**, **Node ID** (usually `1`), and optionally enable the **Shelly Pro 3EM UDP Emulator**
6. **Create a Dashboard:** A ready-to-use dashboard template built for **[Statistics Graph Chart Card](https://github.com/cataseven/Statistics-Graph-Chart-Card)** (future schedule graph with prices, shaded charge/discharge areas & SoC, 24 h live history with `state_strip` timelines, planned windows, switching log, and a dedicated **Grid & Phases (Pulse Local)** tab) is provided in [`docs/dashboard_example.yaml`](docs/dashboard_example.yaml).

---

## Development & Tests

All core optimization, simulation, live metering, Tibber price provider, Tibber Pulse Local SML/OBIS decoder, Shelly Pro 3EM UDP emulator, and Marstek UDP driver tests run locally without requiring a Home Assistant installation:

```bash
pytest
ruff check .
```