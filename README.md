# Marstek Tibber Battery Control (Home Assistant Custom Integration)

Lokale, preisbasierte Eigensteuerung und Simulation für den **Marstek Venus E 3.0** Akkuspeicher (5,12 kWh) auf Basis dynamischer **Tibber-Strompreise** und eines **Shelly 3EM** Smart Meters.

> **Sicherheits-Standard in v1:** Die Integration startet standardmäßig im **Simulationsmodus (Dry-Run)**. Solange dieser aktiv ist, werden **garantiert keine Schreibbefehle** an den Speicher gesendet. Ein integrierter digitaler Akku-Zwilling simuliert stattdessen mit deinen echten Tibber-Preisen und deiner echten Shelly-3EM-Hauslast, wie viel Euro du gespart hättest.

---

## Features

- **HACS-kompatible Home Assistant Custom Integration** mit grafischem Einrichtungs- & Options-Dialog (Deutsch & Englisch, kein YAML erforderlich).
- **Tibber 15-Minuten- & Stundenpreise:** Ruft die Day-Ahead-Preise für heute und morgen direkt über die Tibber GraphQL API (`QUARTER_HOURLY`, automatischer Fallback auf `HOURLY`) inkl. schonendem Caching ab.
- **Wirtschaftlicher & kausaler Optimierer (`SpreadSlotStrategy`):**
  - Berechnet den optimalen 24–48h-Fahrplan per dynamischer Programmierung unter Berücksichtigung von **Batteriespeicher-Größe** (z. B. 5,12 kWh), **durchschnittlichem Tagesverbrauch** (umgerechnet in ein realistisches 24h-Haushalts-Lastprofil), **Round-Trip-Wirkungsgrad** (Standard 80 %), **Batterie-Zyklenkosten** (Standard 0,04 €/kWh) und **Mindestmarge**.
  - **Harte Begrenzung auf maximal 2 Ladezyklen pro Tag (konfigurierbar 1–5):** Berücksichtigt bereits heute durchgeführte Ladezyklen, verhindert nervöses Hin- und Herschalten und wählt bei mehreren Preistälern automatisch die profitabelsten Ladeblöcke.
  - **Streng kausal & bestandsschützend:** Plant Entladungen nur mit tatsächlich verfügbarer Energie, schützt bereits gespeicherte Energie unterhalb ihres gewichteten Einkaufspreises und nutzt negative Strompreise aus.
- **Live-Betrieb mit echter Ersparnis-Messung (`LiveMeteringTracker`):**
  - Komplett getrennt von der Simulation: Sobald du den Simulationsmodus ausschaltest, schaltet die Planung sofort auf den **echten Marstek-SoC** und den **echten Live-Einstandspreis** um und rechnet den Fahrplan direkt neu aus.
  - Berechnet aus der real gemessenen Marstek-Leistung (`marstek_power`), dem Shelly 3EM (`echte Hauslast = Shelly − Marstek`) und dem Tibber-Preis deine **echte Live-Tagesersparnis** und **Live-Gesamtersparnis in €**.
- **Schaltprotokoll & Zukunfts-Visualisierung:**
  - Persistentes Schaltprotokoll (`Letzter Schaltzeitpunkt` + Attribut `history`): zeigt exakt, wann Laden/Entladen ein- und ausgeschaltet wurde (Uhrzeit, Modus `LIVE`/`SIM`, Preis, SoC, Status).
  - Ein-/Aus-Zeitleisten über `binary_sensor` (`Ladevorgang aktiv`, `Entladevorgang aktiv`, `Marstek erreichbar`) sowie Zeitstempel für `Nächster Ladestart` & `Nächster Entladestart`.
  - Zukunfts-Fahrplan (`schedule` + zusammengefasste `planned_windows`) direkt kompatibel mit der **[Statistics Graph Chart Card](https://github.com/cataseven/Statistics-Graph-Chart-Card)** (`data_attribute: schedule` – Preislinie, grüne Ladebalken, orange Entladebalken, SoC-Prognose & Date-Picker bis morgen) sowie einer Standard-Markdown-Tabelle.
- **Digitaler Akku-Zwilling (Dry-Run-Simulation mit Shelly 3EM):**
  - Liest deine bestehende Shelly-3EM-Netzleistungs-Entität in Home Assistant mit und simuliert SoC, Leistung und Ersparnis risikofrei im Trockenlauf.
- **Lokale WLAN-Anbindung an den Marstek Venus E 3.0 (UDP Open API, Port 30000):**
  - Keine Marstek-Cloud erforderlich; strikt sequentielle Requests mit Rate-Limiting zum Schutz des WLAN-Moduls.
  - Kann komplett **ohne** konfigurierte Marstek-IP (reine Offline-Simulation), **Read-Only** oder im **Live-Betrieb** betrieben werden.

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
4. **Dashboard anlegen:** Eine fertige Vorlage für die **[Statistics Graph Chart Card](https://github.com/cataseven/Statistics-Graph-Chart-Card)** (Zukunftsplan mit Preis, Lade-/Entladebalken & SoC sowie Live-Verlauf mit `state_strip` Ein-/Aus-Zeitleisten) liegt in [`docs/dashboard_example.yaml`](docs/dashboard_example.yaml).

---

## Entwicklung & Tests

Die gesamte Kernlogik, der Tibber-Provider und der Marstek-UDP-Treiber sind ohne Home-Assistant-Installation lokal testbar:

```bash
pytest
ruff check .
```