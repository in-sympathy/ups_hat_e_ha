# Waveshare UPS HAT (E) + Pioneer600 for Home Assistant OS

![Platform](https://img.shields.io/badge/platform-Home%20Assistant%20OS-41bdf5)
![Board](https://img.shields.io/badge/board-Raspberry%20Pi%205-c51a4a)
![Arch](https://img.shields.io/badge/arch-aarch64-lightgrey)

A Home Assistant OS app (formerly "add-on") for the Waveshare UPS HAT (E), with an optional status screen on a stacked Waveshare Pioneer600's OLED. It's the Home Assistant OS counterpart of [in-sympathy/ups_hat_e](https://github.com/in-sympathy/ups_hat_e), which does the same on Raspberry Pi OS: same register handling, same debounced mains detection, same low-voltage rule, same screen — but wired into Home Assistant instead of Alertzy and systemd.

[![Add repository to my Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fin-sympathy%2Fups_hat_e_ha)

## Contents

- [Features](#features)
- [Hardware](#hardware)
- [Before you install](#before-you-install)
- [Installation](#installation)
- [Configuration](#configuration)
- [Entities](#entities)
- [Upgrading from 1.0.0](#upgrading-from-100)
- [Notifications](#notifications)
- [Low-battery shutdown](#low-battery-shutdown)
- [Pioneer600 OLED](#pioneer600-oled)
- [Differences from the Raspberry Pi OS version](#differences-from-the-raspberry-pi-os-version)
- [Troubleshooting](#troubleshooting)
- [Technical notes](#technical-notes)
- [Credits](#credits)

## Features

- **UPS entities in Home Assistant** — battery %, mains present, charging state, battery and lowest-cell voltage, current, input power, remaining capacity, time to empty / full. Created through MQTT discovery under a **UPS HAT (E)** device, so they're ordinary entities: rename them, put them in an area, use them in dashboards, automations, history and **iPhone widgets**.
- **Notifications to every device with the Home Assistant app** — startup state, mains lost, mains restored, battery critically low. Sent through `notify.notify` by default (any notify action can be set).
- **Clean shutdown on an empty battery** — stops Home Assistant Core first (so the database closes cleanly), arms the UPS to power the Pi back on once charging resumes, then shuts the host down. When mains comes back, the Pi boots by itself.
- **Pioneer600 OLED status screen** — battery, IP address, RAM, CPU load and temperature, free disk. Detected automatically; does nothing on boards without a Pioneer600.
- **Debounced** — a mains change must be seen on 3 consecutive reads before it counts, so one noisy I2C sample can't fire an alert. One low-battery alert per discharge, even when a cell wobbles around the cutoff.
- **No compiler needed** — hardware is accessed with pure-Python libraries (`smbus2`, `python-periphery`), so the image builds quickly on the Pi itself.

## Hardware

| | Required | Notes |
|---|---|---|
| Raspberry Pi 5 | Yes | `aarch64`. The 40-pin header's GPIO chip is found by label, so kernel renumbering doesn't matter. |
| Waveshare UPS HAT (E) | Yes | I2C address `0x2D` on bus 1. |
| Waveshare Pioneer600 | Optional | Only for the OLED screen (SSD1306 128×64 over SPI0 CE0, DC = GPIO16, RST = GPIO19). |
| Home Assistant OS | Yes | Needs the Supervisor (apps, host shutdown). Built for HA OS 18.x. |
| Mosquitto broker app | For the entities | The official MQTT broker app plus the MQTT integration. Without it the OLED, notifications and safe shutdown still work. |

## Before you install

### 1. Bootloader: allow 5 A through the UPS (once, from Raspberry Pi OS)

The UPS HAT (E) powers the Pi 5 through pogo pins, so the Pi can't negotiate USB-PD and limits itself to 3 A. Waveshare's fix is one line in the bootloader config. Boot Raspberry Pi OS (an SD card is fine) and run:

```bash
sudo rpi-eeprom-config --edit
```

Add:

```
PSU_MAX_CURRENT=5000
```

Save, reboot. This lives in the EEPROM, so it survives switching to Home Assistant OS.

### 2. Enable I2C and SPI in Home Assistant OS (once, at the console)

Home Assistant OS doesn't enable I2C or SPI by default, and its settings file can't be edited from the web UI. With a monitor and keyboard on the Pi, type `login` at the `ha >` prompt to get a root shell, then:

```sh
echo 'dtparam=i2c_arm=on' >> /mnt/boot/config.txt
echo 'dtparam=spi=on' >> /mnt/boot/config.txt
echo i2c-dev > /etc/modules-load.d/rpi-i2c.conf
tail -3 /mnt/boot/config.txt
reboot
```

> ⚠️ Use **`>>`** for `config.txt` — a single `>` replaces the whole file and the Pi won't boot.

`/etc/modules-load.d` is kept across reboots and OS updates on Home Assistant OS. After the reboot, `login` again and check:

```sh
ls /dev/i2c-1 /dev/spidev0.0
```

Both must exist.

### 3. Install the MQTT broker (once)

The UPS entities come in through MQTT. If you don't have it yet:

1. **Settings → Apps → App store → Mosquitto broker** → **Install**, turn on **Start on boot**, **Start**.
2. **Settings → Devices & services**: **MQTT** shows up under *Discovered* → **Add** → **Submit**.

The app gets the broker's address and credentials from the Supervisor automatically — nothing to configure.

## Installation

1. Click the **Add repository** button above, or go to **Settings → Apps → App store → ⋮ → Repositories** and add:

   ```
   https://github.com/in-sympathy/ups_hat_e_ha
   ```

2. Find **UPS HAT (E) + Pioneer600** in the app store and **Install**. The image is built on the Pi, which takes a few minutes.
3. Turn on **Start on boot** and **Watchdog**, then **Start**.
4. Open the **Log** tab. A healthy start looks like:

   ```
   UPS HAT (E) found at 0x2d: Charging, 87%
   MQTT: connected - publishing the UPS HAT (E) device
   Pioneer600 found (DS3231 at 0x68)
   OLED ready (GPIO chip /dev/gpiochip0, /dev/spidev0.0)
   Notified: Started up on mains - battery at 87%.
   ```

Updates show up in **Settings → System → Updates** like any other app.

## Configuration

| Option | Default | What it does |
|---|---|---|
| `name` | `Kvadrat` | Used in notification titles: "Kvadrat UPS". |
| `notifications` | `true` | Send the startup / mains / low-battery notifications. |
| `notify_action` | `notify.notify` | Notify action to call. `notify.notify` reaches every device with the HA app; use e.g. `notify.mobile_app_iphone` for one device. |
| `safe_shutdown` | `true` | Shut down on an empty battery (see below). Turn off only for testing — then it just logs. |
| `oled` | `true` | Drive the Pioneer600 OLED if one is detected. |
| `oled_interfaces` | `end0`, `wlan0` | Interfaces whose IPv4 is shown, in this order. If several are connected, the screen alternates between them. (`end0` is the Pi 5's wired port on HA OS.) |
| `poll_interval` | `2` | Seconds between UPS reads and screen refreshes. |

## Entities

All of them belong to the **UPS HAT (E)** device (**Settings → Devices & services → MQTT → UPS HAT (E)**). When the UPS can't be read, or the app stops, they show as *unavailable*.

| Entity | Unit | Notes |
|---|---|---|
| `sensor.ups_battery` | % | Battery device class. |
| `binary_sensor.ups_mains_power` | on/off | `on` = mains (VBUS) present. |
| `sensor.ups_status` | text | `Fast charging`, `Charging`, `On mains`, `On battery` (an enum sensor, so automations can pick the value from a list). |
| `sensor.ups_battery_voltage` | V | Pack voltage. |
| `sensor.ups_lowest_cell_voltage` | V | The lowest of the 4 cells; attribute `cells_v` has all four. |
| `sensor.ups_battery_current` | mA | Positive charging, negative discharging. |
| `sensor.ups_input_power` | W | Power drawn from the USB-C input. |
| `sensor.ups_remaining_capacity` | mAh | |
| `sensor.ups_time_to_empty` | min | Only while discharging, otherwise `unknown`. |
| `sensor.ups_time_to_full` | min | Only while not discharging, otherwise `unknown`. |

### iPhone widgets

Because they're registered entities, they appear in the Home Assistant app's widget editor: **Settings → Companion app → Widgets** → create a **Custom widget** and pick e.g. `sensor.ups_battery` and `sensor.ups_status`. The **Gauge** lock-screen widget suits the battery %. If they don't show up right after installing, **Reload all widgets** on the same page.

## Upgrading from 1.0.0

Version 1.0.0 created the entities through Home Assistant's state API, without unique IDs. 1.1.0 switches to MQTT discovery and **keeps the same entity IDs**, so dashboards, automations and template helpers that use `sensor.ups_battery` etc. keep working.

1. Install the Mosquitto broker and the MQTT integration ([step 3](#3-install-the-mqtt-broker-once)).
2. Update the app.

On start, 1.1.0 removes the old 1.0.0 states (recognised by their old names) before announcing the MQTT entities, so the new ones don't end up as `sensor.ups_battery_2`. Template helpers you made only to get the UPS values into iPhone widgets can be deleted — use the UPS entities directly.

## Notifications

| Event | When |
|---|---|
| Startup | Every time the app starts (e.g. after a reboot) — reports the current state: on mains or on battery, with %. Retried for ~5 minutes while Core is still starting. |
| Mains lost | Mains confirmed gone (3 consecutive reads). |
| Mains restored | Mains confirmed back. Re-arms the low-battery alert. |
| Battery critically low | A cell first drops below 3.15 V while discharging — once per discharge. |
| Shutting down | Right before the low-battery shutdown starts. |

## Low-battery shutdown

The rule is the same as Waveshare's demo: **any cell below 3150 mV while not charging (current under 50 mA) for 60 seconds**. A reading back above the cutoff restarts the 60 s. When it fires and `safe_shutdown` is on:

1. A "shutting down" notification is sent.
2. **Home Assistant Core is stopped** through the Supervisor (`/core/stop`), which closes the recorder database cleanly.
3. **The UPS is armed**: `0x55` is written to register `0x01`. The UPS then cuts the Pi's power about 30 s later and **powers it back on when charging is detected**.
4. **The host is shut down** through the Supervisor (`/host/shutdown`).

Core is stopped *before* the UPS is armed so the 30-second window only has to cover the quick remainder of the OS shutdown. When mains returns, the Pi starts, Home Assistant starts, and the app sends the startup notification.

## Pioneer600 OLED

Shown, one line each, with the font size picked to fit:

```
Charging: 87%          (or "Battery: 54%" on battery)
end0: 192.168.61.61 >>>  (">>>" = another interface is up; alternates)
RAM: 7.4 GB / 7.8 GB   (available / total)
CPU: 12% | 47 °C
Disk: 214 GB / 233 GB  (free / total, the data partition)
```

The screen is SPI and can't be probed directly, so the app checks for two other Pioneer600 chips on the I2C bus — the DS3231 RTC (`0x68`) or the PCF8574 (`0x20`) — and only then starts the display. It keeps trying for the first 60 s after start. The display is switched off when the app stops.

## Differences from the Raspberry Pi OS version

| | [ups_hat_e](https://github.com/in-sympathy/ups_hat_e) (Raspberry Pi OS) | This app (Home Assistant OS) |
|---|---|---|
| Runs as | systemd service | Home Assistant app (container) |
| Notifications | Alertzy + desktop popups | Home Assistant notify action |
| UPS data | console log, tray icon | Home Assistant entities (MQTT discovery) |
| Low-battery shutdown | `sudo poweroff` after arming the UPS | Stop Core → arm UPS → host shutdown via Supervisor |
| Hardware libraries | `smbus`, `spidev`, `RPi.GPIO`/`rpi-lgpio` | `smbus2`, `python-periphery` (pure Python) |
| Network on screen | `wlan0` / `eth0` | configurable, default `end0` / `wlan0` |

## Troubleshooting

**Log says `UPS not readable (... No such file or directory: '/dev/i2c-1')`.** I2C isn't enabled — see [Enable I2C and SPI](#2-enable-i2c-and-spi-in-home-assistant-os-once-at-the-console).

**Log says `UPS not readable ([Errno 121] Remote I/O error)`.** The UPS isn't answering at `0x2D`: check the pogo-pin contact and the mounting screws (Waveshare's FAQ suggests soldering the header pins if contact is poor).

**No `Pioneer600 found` line, screen stays dark.** Neither `0x68` nor `0x20` answered — check the Pioneer600 is seated on the header.

**`OLED init failed: ...`** Usually `/dev/spidev0.0` is missing (SPI not enabled) or the GPIO chip couldn't be opened; the message says which.

**Log says `No MQTT broker available`.** The Mosquitto broker app isn't installed or running — see [step 3](#3-install-the-mqtt-broker-once). The app checks again every minute; everything except the entities keeps working meanwhile.

**Entities are called `sensor.ups_battery_2` etc.** Something else held the old IDs when the device was first announced. Delete the `_2` entities' device (**MQTT → UPS HAT (E) → Delete**), remove whatever holds the plain IDs, and restart the app.

**Testing the shutdown without shutting down.** Set `safe_shutdown: false`: the log then shows `Low-voltage shutdown due, but safe_shutdown is off` instead.

## Technical notes

- **MQTT layout:** retained discovery configs under `homeassistant/<component>/ups_hat_e/<key>/config`, one JSON state message on `ups_hat_e/state` (sent on change and at least every 30 s), and `ups_hat_e/availability` (`online`/`offline`, with an `offline` last-will). When Home Assistant restarts it announces `online` on `homeassistant/status` and the app re-sends everything at once. Entity IDs are fixed with `default_entity_id`.
- **The broker's address and credentials come from the Supervisor** (`services: mqtt:want`), so nothing is configured by hand. `want` rather than `need`: the app runs without a broker, just without entities.
- **Network calls never block the safety check:** notifications run on their own thread and MQTT on paho's network thread, so a slow or restarting Core can't delay the low-voltage rule.
- **The 40-pin header GPIO chip is found by label** (`pinctrl-rp1` on a Pi 5) through the GPIO character device, because its `/dev/gpiochipN` number changes between kernel versions.
- **Register `0x02` bit 5 means "VBUS is powered"** per Waveshare's Register Manual; the stock demo's "Discharge state" label for that bit is wrong. Mains detection uses the manual's meaning.
- **Register `0x01` is a one-time trigger**, not a setting: writing `0x55` cuts power after ~30 s and powers the Pi back on once charging is detected. Waveshare documents a separate auto-start-on-power bit (BIT0 of `0x40`, default on); the app doesn't change it.
- **Permissions:** the app needs `hassio_role: manager` (to stop Core and shut the host down), `homeassistant_api` (notifications), the MQTT service, `gpio`, `/dev/i2c-1`, `/dev/spidev0.0`, and host networking (to see the Pi's interface addresses). That lowers its security rating in the app store; that's expected.

## Credits

Based on [in-sympathy/ups_hat_e](https://github.com/in-sympathy/ups_hat_e), itself built on [Waveshare's UPS HAT (E) demo](https://www.waveshare.com/wiki/UPS_HAT_(E)) and [register manual](https://www.waveshare.com/wiki/UPS_HAT_(E)_Register). SSD1306 init sequence from Waveshare's Pioneer600 sample code.
