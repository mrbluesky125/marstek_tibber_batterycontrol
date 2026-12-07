# Marstek Tibber Battery Control (Home Assistant Custom Integration)

Lokale, preisbasierte Eigensteuerung und Simulation für den **Marstek Venus E 3.0** Akkuspeicher (5,12 kWh) auf Basis dynamischer **Tibber-Strompreise** und eines **Shelly 3EM** Smart Meters.

> **Sicherheits-Standard in v1:** Die Integration startet standardmäßig im **Simulationsmodus (Dry-Run)**. Solange dieser aktiv ist, werden **garantiert keine Schreibbefehle** an den Speicher gesendet. Ein integrierter digitaler Akku-Zwilling simuliert stattdessen mit deinen echten Tibber-Preisen und deiner echten Shelly-3EM-Hauslast, wie viel Euro du gespart hättest.

---

## Features

- **HACS-kompatible Home Assistant Custom Integration** mit grafischem Einrichtungs- & Options-Dialog (Deutsch & Englisch, kein YAML erforderlich).
- **Tibber 15-Minuten- & Stundenpreise:** Ruft die Day-Ahead-Preise für heute und morgen direkt über die Tibber GraphQL API (`QUARTER_HOURLY`, automatischer Fallback auf `HOURLY`) inkl. schonendem Caching ab.
- **Wirtschaftlicher & kausaler Optimierer (`SpreadSlotStrategy`):**
  - Berechnet den optimalen 24–48h-Fahrplan per dynamischer Programmierung (1D-DP) unter Berücksichtigung von **Round-Trip-Wirkungsgrad** (Standard 80 %), **Batterie-Zyklenkosten** (Standard 0,04 €/kWh) und **Mindestmarge**.
  - **Streng kausal:** Plant Entladungen nur mit tatsächlich verfügbarer Energie, erkennt mehrere lohnende Zyklen pro Tag (z. B. Nacht-Tief + Mittags-Tief) und nutzt negative Strompreise aus.
  - Schützt bereits gespeicherte Energie davor, unter ihrem gewichteten Einkaufspreis entladen zu werden.
- **Digitaler Akku-Zwilling + Ersparnis-Tracking mit Shelly 3EM:**
  - Liest deine bestehende Shelly-3EM-Netzleistungs-Entität in Home Assistant mit.
  - Simuliert SoC, Lade-/Entladeleistung, gewichteten Speicher-Einkaufspreis sowie **tägliche und gesamte Ersparnis in €** (persistent über HA-Neustarts hinweg).
- **Lokale WLAN-Anbindung an den Marstek Venus E 3.0 (UDP Open API, Port 30000):**
  - Keine Marstek-Cloud erforderlich; strikt sequentielle Requests mit Rate-Limiting zum Schutz des WLAN-Moduls.
  - Kann in v1 komplett **ohne** konfigurierte Marstek-IP (reine Offline-Simulation) oder **Read-Only** zum Mitlesen des echten Akku-SoC betrieben werden.
- **Dashboard- & Graph-fertig:** Alle Sensoren unterstützen HA-Langzeitstatistiken; zusätzlich enthalten `Planned Action` und `Current Electricity Price` kompakte Zeitreihen-Attribute für **ApexCharts** / **Plotly**.

---

## Erweiterbare Architektur

Die Codebasis trennt strikt zwischen Home Assistant, Kernlogik und Hardware-/Preis-Adaptern:

- `core/optimizer.py` (`OptimizationStrategy` Protocol): Heute `SpreadSlotStrategy`, später einfach erweiterbar um PV-Prognosen oder Lastprofile über `OptimizationContext`.
- `core/simulator.py` & `core/savings.py`: Digitaler Zwilling & Buchhaltung des gewichteten Einstandspreises.
- `drivers/base.py` (`BatteryDriver` Protocol): Heute `MarstekUdpDriver` (WLAN UDP Port 30000), später nahtlos erweiterbar um z. B. `MarstekModbusDriver` (LAN Port 502).
- `providers/base.py` (`PriceProvider` Protocol): Heute `TibberGraphQLProvider`, später erweiterbar für weitere dynamische Stromanbieter.

---

## Installation in Home Assistant

### Über HACS (empfohlen)
1. Öffne **HACS → Integrationen → ⋮ (Menü oben rechts) → Benutzerdefinierte Repositories**.
2. Füge die URL dieses Repositories als Typ **Integration** hinzu.
3. Installiere **Marstek Tibber Battery Control** und starte Home Assistant neu.

### Manuell
Kopiere den Ordner `custom_components/marstek_tibber_batterycontrol` in dein Home-Assistant-Konfigurationsverzeichnis unter `/config/custom_components/` und starte Home Assistant neu.

---

## Einrichtung

1. **Tibber API Token besorgen:** Unter [developer.tibber.com](https://developer.tibber.com/) anmelden und einen Personal Access Token erzeugen.
2. **Optional – Marstek Open API aktivieren:**
   - Dem Venus E 3.0 im Router eine feste IP (DHCP-Reservierung) geben.
   - In der Marstek-App unter *Einstellungen → Open API* die lokale API aktivieren (Standard-UDP-Port `30000`, Firmware ≥ 150 empfohlen).
   - *Hinweis:* Wenn du zuerst nur trocken mit Tibber + Shelly 3EM simulieren möchtest, kannst du das IP-Feld bei der Einrichtung einfach **leer lassen**.
3. **Integration hinzufügen:** In Home Assistant unter **Einstellungen → Geräte & Dienste → Integration hinzufügen** nach **Marstek Tibber Battery Control** suchen:
   - Tibber API Token eingeben
   - Optional: Marstek IP & Port (`30000`) eintragen
   - Optional (empfohlen): Deinen **Shelly 3EM Leistungs-Sensor** (Gesamtleistung in W, z. B. `sensor.shellyem3_total_power`) auswählen.
4. **Dashboard anlegen:** Eine fertige Vorlage (Standard-History-Graphen + optionale ApexCharts-Fahrplanvorschau) liegt in [`docs/dashboard_example.yaml`](docs/dashboard_example.yaml).

---

## Entwicklung & Tests

Die gesamte Kernlogik, der Tibber-Provider und der Marstek-UDP-Treiber sind ohne Home-Assistant-Installation lokal testbar:

```bash
pytest
ruff check .
```