# Marstek Tibber Battery Control

A Home Assistant custom integration for running a home battery (built for the Marstek Venus E 3.0, 5.12 kWh) on a dynamic Tibber electricity tariff.

The idea is simple: use the battery to smooth out fluctuating electricity prices. Charge from the grid when Tibber prices are low or negative, sit idle in between, and discharge to cover household load when prices spike. Everything runs locally in one integration, so you don't have to stitch together separate Tibber Pulse bridges, Shelly emulators, and brittle YAML automations.

## Why this exists

I bought a home battery storage (special thanks to the government for preferring to build gas power plants instead of battery storage) and quickly found the whole integration setup pretty fiddly.

On top of that, Marstek's built-in AI mode turned out to be a cloud black box with a pretty awful implementation that regularly charges and discharges at the wrong times. Putting everything into one local, predictable Home Assistant integration where you can see the exact numbers and adjust every threshold turned out to be much simpler and far more reliable.

By default, the integration starts in **Simulation Mode (Dry-Run)**. As long as simulation mode is on, it never sends write commands to the battery. You can watch what it would do and check simulated EUR savings against your real household consumption before handing over live control.

## What it does

- **Tibber day-ahead prices:** Pulls 15-minute prices from the Tibber GraphQL API (falling back to hourly if needed) and starts checking for tomorrow's prices after 13:00.
- **Price-spread scheduling & self-learning load profile:** Plans charge, hold, and discharge windows over the available 24–48 h horizon using your battery capacity, round-trip efficiency (default 80%), wear/cycle cost (default 0.04 EUR/kWh), and daily cycle cap (default max 2 charge cycles/day). When a grid power sensor is available, it automatically learns your household's actual 24-hour consumption separately for weekdays and weekends and blends it into the forecast instead of relying only on a static curve. It won't discharge below the weighted purchase price of the energy currently in the battery, and it automatically charges when prices go negative.
- **Local Marstek Venus E 3.0 control with LAN discovery:** Talks directly to the battery over local Wi-Fi UDP (port `30000`, no Marstek cloud) and broadcasts `Marstek.GetDevice` during setup so batteries on your LAN show up directly in the dropdown. Also works read-only or completely offline without a battery IP if you just want to simulate first.
- **Manual override with auto-reset:** Need to charge before an EV trip or hold the battery full for a few hours? Switch `Manual Control Override` to `Force Charge`, `Force Hold`, or `Force Discharge`. It still respects your Min/Max SoC limits and Simulation Mode, and automatically falls back to `Auto` after a configurable timeout (default 2 hours, `0` disables auto-reset).
- **Live savings, tariff comparison & ROI tracking:** Tracks daily, monthly, yearly, and total EUR savings separately for live operation and dry-run simulation, along with your effective average electricity price *with* vs. *without* the battery and an optional payback-time estimate once you enter your battery purchase price in the options. Every state transition is logged in a persistent switching history.

## Local Tibber Pulse & Virtual Shelly Pro 3EM

If you have a **Tibber Pulse Bridge**, the integration can poll it directly over your local network via HTTP (inspired by [marq24/ha-tibber-pulse-local](https://github.com/marq24/ha-tibber-pulse-local)), with no external Python packages and without taking up the bridge's single WebSocket slot:

- Works with both classic bridge firmware (`/data.json`, `/metrics.json`, Basic Auth) and newer firmware ≥ 1794/2062 (`/node_data.json`, `/node_metrics.json`, Bearer API token).
- Decodes binary SML 1.04 (with CRC-16 check and retry on broken frames), IEC 62056-21 / Logarex plaintext OBIS, and JSON payloads.
- Exposes total grid power, per-phase power (L1/L2/L3), voltages, currents, grid frequency, total import/export kWh, and Pulse battery/signal diagnostics. These entities are only created when a Pulse Bridge host is configured.
- Uses the Pulse reading directly as the live grid power source, falling back to an optional Shelly 3EM / HA power entity if configured.

### Built-in Shelly Pro 3EM UDP Emulator

You can turn on the **Shelly 3EM UDP Emulator** switch whenever **either** Tibber Pulse Local **or** any Home Assistant grid power sensor (Tasmota/Hichi IR reader, Fronius, SMA, Sungrow, DSMR, etc.) is configured. It re-serves your live grid power as a virtual Shelly Pro 3EM on UDP ports `1010` and `2220` (plus mDNS `_shelly._tcp.local.` via Home Assistant's Zeroconf), preferring Tibber Pulse Local when present and falling back to the HA grid sensor automatically.

This lets the Marstek Venus E 3.0 run native local zero-feed self-consumption (`Auto` mode) straight from your existing smart meter without installing a physical Shelly Pro 3EM or extra CT clamps. Pulse requests go through a fast ~1.5 s live cache so the battery's regulation loop gets fresh readings without overloading the ESP32 bridge. You can also set a small watt offset (e.g. `-20 W`) if you want to bias the zero-feed target, and inspect `binary_sensor.<device_prefix>_shelly_3em_emulator_active` to see the active source, bound ports, polling battery IP, and request count.

## Installation

### HACS
1. Go to **HACS → Integrations → ⋮ → Custom repositories**.
2. Add this repository URL as an **Integration**.
3. Install **Marstek Tibber Battery Control** and restart Home Assistant.

### Manual
Copy `custom_components/marstek_tibber_batterycontrol` into `/config/custom_components/` and restart Home Assistant.

## Setup

1. **Tibber API token:** Create a Personal Access Token at [developer.tibber.com](https://developer.tibber.com/).
2. **Marstek Venus E 3.0 (optional):**
   - Give the battery a fixed IP in your router and enable the local Open API in the Marstek app (*Settings → Open API*, UDP port `30000`, firmware ≥ 150 recommended).
   - During setup, the integration scans your LAN automatically so you can pick the battery from the dropdown, type an IP manually, or leave it blank to simulate first.
   - Before turning off Simulation Mode, disable manual schedules and AI mode in the Marstek app and leave **Auto (self-consumption)** as the fallback.
3. **Tibber Pulse Bridge (optional):**
   - Make sure the bridge's local web interface is enabled and assign it a static IP (or use `tibber-bridge`).
   - Use a local API token on bridge firmware ≥ 2062 (Dec 2026+), or the admin password printed on the bridge for classic firmware.
   - To get L1/L2/L3 phase power, voltage, current, and frequency, unlock extended info (`INF = ON`) on your electricity meter with your grid operator's PIN.
4. **Add the integration:** Go to **Settings → Devices & Services → Add Integration → Marstek Tibber Battery Control** and fill in your Tibber token plus whichever optional devices you have (auto-discovered Marstek battery, HA grid power sensor, and/or Tibber Pulse Bridge).
5. **Pair the virtual Shelly Pro 3EM (optional):** Enable the **Shelly 3EM UDP Emulator** switch (or option), then open the Marstek app and select **CT / Energy Meter → Shelly Pro 3EM**. Home Assistant and the battery need to be on the same LAN/subnet.

## Dashboard

There is a ready-to-paste dashboard example in [`docs/dashboard_example.yaml`](docs/dashboard_example.yaml) with three tabs (Live & Schedule, Simulation, and Grid & Phases). The graphs use the HACS [Statistics Graph Chart Card](https://github.com/cataseven/Statistics-Graph-Chart-Card) to plot today's and tomorrow's Tibber prices alongside shaded charge/discharge areas, projected SoC, 24 h history strips, and 3-phase meter data.

## Code layout & tests

The core logic and device/protocol adapters don't depend on Home Assistant:

- `core/` – optimizer (`optimizer.py`), self-learning load profile (`load_profile.py`), live metering (`live_metering.py`), dry-run simulator (`simulator.py`), savings & ROI accounting (`savings.py`), and data models (`models.py`).
- `drivers/` – local Marstek UDP driver and LAN auto-discovery (`marstek_udp.py`).
- `providers/` – Tibber GraphQL client (`tibber.py`), local Tibber Pulse Bridge client + SML/OBIS decoder (`tibber_pulse_local.py`), and the Shelly Pro 3EM UDP emulator (`shelly_udp_emulator.py`).

Run the test suite and linter locally without needing Home Assistant installed:

```bash
pytest
ruff check .
```

## Kudos

Special kudos to [marq24](https://github.com/marq24) for [ha-tibber-pulse-local](https://github.com/marq24/ha-tibber-pulse-local) and all the reverse-engineering work on the local Tibber Pulse Bridge endpoints, firmware quirks, and OBIS mappings that made the local Pulse integration here possible.