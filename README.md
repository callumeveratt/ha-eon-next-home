<p align="center">
  <img src="icon.png" alt="E.ON Next Home" width="160"/>
</p>

<h1 align="center">E.ON Next Home</h1>
<h3 align="center">Home Assistant Integration</h3>

<p align="center">
  <a href="https://github.com/hacs/integration"><img src="https://img.shields.io/badge/HACS-Custom-orange.svg" alt="HACS Custom"/></a>
  <a href="https://github.com/callumeveratt/ha-eon-next-home/releases"><img src="https://img.shields.io/github/v/release/callumeveratt/ha-eon-next-home" alt="GitHub Release"/></a>
  <a href="https://github.com/callumeveratt/ha-eon-next-home/blob/master/LICENSE"><img src="https://img.shields.io/github/license/callumeveratt/ha-eon-next-home" alt="License"/></a>
  <img src="https://img.shields.io/badge/HA-2025.11%2B-blue" alt="Home Assistant 2025.11+"/>
</p>

---

> [!WARNING]
> This integration uses the **private E.ON Next / Kraken API**, reverse-engineered from the E.ON Next Home mobile app. It is not officially supported or endorsed by E.ON Next. It may break without warning if E.ON Next updates their app or API.

> [!NOTE]
> E.ON Next's smart charging backend is built on [Octopus Energy's Kraken platform](https://kraken.tech) — the same technology behind Intelligent Octopus Go. This integration covers **EV smart charging**, **smart meter usage and cost** for the Energy dashboard, and **tariff rates**.

---

## Features

### ⚡ Energy dashboard

If you have a smart meter, the integration imports your half-hourly electricity and gas usage, and what E.ON Next charged for it, into Home Assistant's long-term statistics. No extra hardware is needed.

E.ON Next only receives meter readings once a day, so the data is **1–2 days behind**. That's why it's imported as statistics against the half-hour it belongs to, rather than as a live sensor. On first setup it backfills everything back to when your E.ON Next supply started, which can take a minute. If that first import is interrupted, the next run carries on where it stopped. After that it checks for new readings once a day (and on each Home Assistant start), and re-imports the last 3 days each time so late or corrected readings are picked up.

To use it, go to **Settings → Dashboards → Energy**:

1. Under **Electricity grid → Add consumption**, choose **E.ON Next Electricity Consumption**. Under cost, pick **Use an entity tracking the total costs** and choose **E.ON Next Electricity Cost**
2. Under **Gas consumption**, choose **E.ON Next Gas Consumption** and **E.ON Next Gas Cost** the same way

Costs are E.ON Next's own half-hourly figures at your tariff's rates, VAT included. They don't include the standing charge. Recent days will be empty until E.ON Next receives the readings.

### 🔋 Sensors

| Entity | Description | Category |
|--------|-------------|----------|
| Smart Charge Status | Device registration status (`Live` / `Suspended`) | — |
| Smart Charge State | What E.ON's app shows for the car, from Kraken's device state: e.g. `smart_control_capable` (home and plugged in, nothing scheduled yet), `smart_control_in_progress` (smart charging scheduled or running), `smart_control_not_available` (away or unplugged), `lost_connection`. Attribute `suspended` | — |
| Vehicle | Your registered EV name (e.g. Audi Q4 e-tron) | Diagnostic |
| Smart Charge Window Start | Start time of the next planned charging window. Attributes `slots` (every planned slot: `start`, `end`, `energy_kwh`, `source`) and `slot_count` | — |
| Smart Charge Window End | End time of the last planned charging window | — |
| Smart Charge Energy | Total kWh planned for the upcoming session | — |
| Battery Capacity | Vehicle battery size (kWh) | Diagnostic |
| Charger Max Power | Charger rated power (kW) | Diagnostic |
| Last Charging Session | kWh added in the most recent finished charging session (E.ON lists a session once it ends; brief connections that added nothing are skipped). Attributes `start`, `end`, `soc_change`, `soc_final` and `recent_sessions` (the last 10, including any that added nothing). Updated every 30 minutes | — |
| Charged Last 24 Hours | kWh delivered in E.ON's completed charging slots over the last 24 hours. Attribute `slots` (each with `energy_kwh` and `location`: `at_home` / `away`). Updated every 30 minutes | — |
| Electricity Current Rate | Unit rate right now (GBP/kWh, inc. VAT). Attributes list the upcoming time-of-use windows | — |
| Electricity Effective Rate | The rate the whole home is actually paying now: the same as Electricity Current Rate, except during one of E.ON's smart-charging slots, when it's the off-peak rate (see Electricity Cheap Rate). Use it to price your usage. Attribute `reason`. Only created on tariffs with a cheaper off-peak rate |
| Electricity Standing Charge | Daily standing charge (GBP/day, inc. VAT) | — |
| Electricity Readings Up To | End of the latest half-hour E.ON Next has a reading for | Diagnostic |
| Gas Current Rate / Standing Charge / Readings Up To | As above, for gas (only if you have gas with E.ON Next) | — |

On time-of-use tariffs such as Next Drive, the current rate changes at the exact start and end of each window, including around the clocks changing. Day/night (Economy 7) tariffs aren't supported for rate sensors yet. Usage and cost import still works on those tariffs.

### 💡 Binary Sensors

| Entity | Description |
|--------|-------------|
| Charger Online | Whether the smart charger has an active connection to E.ON Next's servers |
| Smart Charging Scheduled | Whether dispatch windows are currently planned |
| Smart Charge Slot Active | On only while now is inside one of the planned slots (so gaps between split slots read as off). Switches exactly at each slot boundary. Attributes `current_slot_end`, `next_slot_start` |
| Smart Charge Plan Late | On when E.ON's planned charging finishes after the ready-by time, so the car won't be ready in time (changing the target charge and back usually makes E.ON plan again). The deadline is the first ready-by time after the plan's first slot starts, using that day's time. Off when nothing is planned; unknown if E.ON holds no ready-by times. Attributes `plan_end`, `ready_by` and `minutes_late` |
| Smart Charge Device Active | Whether the Kraken device is registered and live |
| Vehicle Link Problem | On when E.ON reports a problem with its link to the car: one of its alert messages, a lost connection or a failed authorisation with the car maker. Until it's fixed E.ON plans no charging. Attributes `details`, `alerts` (message and time) and `reauthentication_supported`. A repair also appears under Settings → Repairs while it's on |
| Ready For Smart Charging | On when E.ON can smart-charge the car now: home, plugged in and controllable (`smart_control_capable`, `smart_control_in_progress` or `boosting`). Off when the app would show the car as unplugged or unavailable, even before any slot is planned. Unknown if E.ON doesn't report a state |
| Electricity Off-Peak | On during the tariff's cheapest window (e.g. 00:00–06:00 on Next Drive). Only created on tariffs with a cheaper off-peak rate |
| Electricity Cheap Rate | On whenever the whole home is on the off-peak rate: in the off-peak window, or while one of E.ON's smart-charging slots is running. On [Next Drive Smart](https://www.eonnext.com/tariffs/next-drive/smart) E.ON bills the whole home at the off-peak rate during its smart-charging slots, day or night; boost charging is billed at the normal rate, so boost slots don't count. Attribute `reason` (`off_peak`, `smart_charge_slot` or none). Only created on tariffs with a cheaper off-peak rate |

### 🔘 Switches

| Entity | Description |
|--------|-------------|
| Boost Charge | Start or cancel an immediate full-rate charge |
| Smart Charging | On while E.ON smart-controls the car (normal). Turn off to suspend smart control, the same as pausing it in the E.ON Next app, e.g. while you're away or want to charge on your own terms. Turn back on to resume |

### 🔢 Numbers

| Entity | Description | Range | Category |
|--------|-------------|-------|----------|
| Target Charge | Target state of charge for autopilot charging | 10–100 % (step 5) | Config |

### 🕐 Times

| Entity | Description | Category |
|--------|-------------|----------|
| Ready By | Time the car should be fully charged by | Config |

E.ON keeps the target charge and ready-by time together, so changing one sends the other back as E.ON holds it right now (read fresh, not from the last poll). Every change is then read back from E.ON: if E.ON doesn't keep it, you get an error saying what it shows instead.

### ▶️ Actions

| Action | What it does |
|--------|--------------|
| `eon_next_home.set_charge_preferences` | Sets the target charge (`target_charge`, 10–100% in steps of 5), the ready-by time (`ready_by`, hours and minutes: seconds are dropped) or both in one call, then checks E.ON kept them. A value you leave out stays as E.ON holds it. Returns what E.ON now holds |
| `eon_next_home.replan` | Asks E.ON to plan the charging again by moving the target charge 5% and straight back, the same trick that works by hand in the app when E.ON's slots don't line up with the ready-by time. Returns what E.ON holds afterwards. Refuses if E.ON holds no charging preferences, rather than creating some |

Both take an optional `config_entry_id`, only needed if you have more than one E.ON Next account set up. For example, to charge to 100% by 04:00:

```yaml
action: eon_next_home.set_charge_preferences
data:
  target_charge: 100
  ready_by: "04:00"
```

Both also take `wait_for_plan`. With it on, the action waits for E.ON to re-plan: it checks E.ON's planned slots every 30 seconds, for up to 10 minutes, until they change and two checks in a row agree. The response then has a `plan` with `changed`, `start` (first slot), `end` (last slot), `energy_kwh` and the `slots`. `changed` is false if E.ON kept the same slots, or didn't re-plan in time. For example, to say when the car will charge:

```yaml
- action: eon_next_home.set_charge_preferences
  data:
    target_charge: 80
    ready_by: "07:00"
    wait_for_plan: true
  response_variable: result
- action: notify.mobile_app_phone
  data:
    message: >
      {% if result.plan.start %}Charging {{ result.plan.energy_kwh }} kWh from
      {{ as_timestamp(result.plan.start) | timestamp_custom('%H:%M') }}{% else %}Nothing planned yet{% endif %}
```

### 📣 Events

`eon_next_home_plan_changed` fires whenever a poll finds E.ON's planned charging slots have changed: a slot added, removed or moved. A slot whose kWh alone changes doesn't count, as E.ON recalculates that as the car charges. The event data has `start`, `end`, `energy_kwh` and `slots` (as `wait_for_plan` returns them), the same as `previous_start`, `previous_end`, `previous_energy_kwh` and `previous_slots`, and `vehicle`, `device_id` and `config_entry_id`. As with the event below, nothing fires on the first poll or when E.ON switches to another car.

`eon_next_home_preferences_changed` fires whenever the target charge or ready-by time changes. `changed_by` says who changed it:

- `home_assistant`: this integration, once E.ON has confirmed the change
- `outside_home_assistant`: the E.ON Next app, or E.ON itself. E.ON sometimes resets a car to its own defaults (e.g. 80% by 08:00) after syncing with it, which this catches at the next poll, or straight away if it happens to a change Home Assistant has just made

The event data also has `target_charge`, `ready_by`, `same_every_day`, `previous_target_charge`, `previous_ready_by`, `vehicle`, `device_id` and `config_entry_id`. Nothing fires on the first poll after start-up or when E.ON switches to another car. To put your settings back when E.ON changes them:

```yaml
triggers:
  - trigger: event
    event_type: eon_next_home_preferences_changed
    event_data:
      changed_by: outside_home_assistant
actions:
  - action: eon_next_home.set_charge_preferences
    data:
      target_charge: 100
      ready_by: "04:00"
```

---

## Installation

### Via HACS (Recommended)

1. Open **HACS** in Home Assistant
2. Go to **Integrations**
3. Click the **⋮** menu → **Custom repositories**
4. Enter this repository URL and set the category to **Integration**
5. Click **Add**, then find and click **Download** on the E.ON Next Home card
6. Restart Home Assistant

### Manual

1. Download this repository as a ZIP and extract it
2. Copy the `custom_components/eon_next_home/` folder into your HA config directory at `config/custom_components/eon_next_home/`
3. Restart Home Assistant

---

## Setup

1. Go to **Settings → Devices & Services → Add Integration**
2. Search for **E.ON Next Home**
3. Enter your E.ON Next account **API key** (starts with `sk_live_`)
4. Click **Submit** — the integration will authenticate and discover your account. If your login can see more than one account (for example a solar export account), you will be asked to choose one. To switch later, use **Reconfigure** on the integration

> Your API key is stored locally in Home Assistant's config store and is only used to authenticate with the E.ON Next API.

### Getting your API key

In October 2026 E.ON Next moved sign-in to a new verification-code login and stopped accepting email and password from integrations. You now need an account API key. E.ON Next's website doesn't display it, so this repo includes a small script that reads it, or creates one, using your signed-in browser session:

1. Sign in at [eonnext.com](https://www.eonnext.com) and open your browser's developer tools (F12) on the **Network** tab
2. Click around your account until a request to `api.eonnext-kraken.energy/v1/graphql/` appears, and copy the value of its **Authorization** request header (it's valid for about an hour)
3. Run the script and paste the header when asked:

   ```bash
   python scripts/get_api_key.py
   ```

4. Copy the `sk_live_…` key it prints into Home Assistant

An account has **one** live API key. If you already use one elsewhere (e.g. Predbat or EnergyDock), use that same key. Creating a new one stops the old key working everywhere.

### Upgrading from 1.1.4 or earlier

After updating, Home Assistant will show a **Re-authenticate** card for E.ON Next Home under **Settings → Devices & Services**. Enter your API key there. Your entities and history are kept, and the old saved email and password are removed.

---

## Requirements

- An E.ON Next account
- For EV features: an EV registered for smart charging, with a compatible smart charger connected to the E.ON Next Home app (e.g. Ohme Home Pro)
- For the Energy dashboard: a smart meter sending half-hourly readings
- Home Assistant **2025.11** or newer (needed for the long-term statistics import)

---

## How it works

- All reads and writes use the **Kraken GraphQL API** (`api.eonnext-kraken.energy`) — the same endpoint E.ON Next's app backend is built on
- EV data is polled on a configurable interval (default **15 minutes**, minimum 2 minutes). Tariffs are refreshed hourly and meter readings once a day
- The scan interval can be changed at any time via the **Configure** button on the integration card in **Settings → Devices & Services**
- ⚠️ Setting the interval too low may cause E.ON Next to rate-limit or block your account — 15 minutes is recommended
- **Adaptive polling** (an option on the same screen, off by default) polls every 2 minutes for 15 minutes after the car is plugged in or unplugged, E.ON changes its plan or the target charge or ready-by time is set from Home Assistant, so a new plan or a problem shows quickly. The rest of the time it uses the scan interval
- Setting the **Target Charge** or **Ready By** entities (or the `set_charge_preferences` action) writes back to the API immediately via the `setDevicePreferences` mutation, then reads the preferences back to confirm E.ON kept them
- Authentication exchanges your API key for short-lived Kraken access tokens (≈1 hour), which are renewed automatically
- If E.ON Next rejects the API key (e.g. it was replaced by generating a new one), Home Assistant will prompt you to enter the new key
- All API calls are made over HTTPS

---

## Contributions

Pull requests are welcome. If you find a bug or want to request a feature (e.g. solar or export), please open an [issue](https://github.com/callumeveratt/ha-eon-next-home/issues).

When reporting a bug, attach the integration's diagnostics: **Settings → Devices & services → E.ON Next Home → ⋮ → Download diagnostics**. It holds what the integration last read from E.ON Next (the car's status and charging plan, tariff rates, when each part last updated and any error) with the API key, access token, account number, E.ON's device IDs and the car's name removed.

---

## Disclaimer

This project is not affiliated with, endorsed by, or officially connected to E.ON Next or Octopus Energy. Use at your own risk.
