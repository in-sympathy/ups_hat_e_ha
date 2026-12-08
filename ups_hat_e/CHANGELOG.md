# Changelog

## 1.1.0

- UPS entities now come through MQTT discovery as a **UPS HAT (E)** device:
  real entities with unique IDs, so they can be renamed, given an area, and
  picked in the Home Assistant app's iPhone widgets.
- Same entity IDs as 1.0.0 (`sensor.ups_battery`, ...); the old 1.0.0 states
  are removed on start so the new entities don't get `_2` IDs.
- `sensor.ups_status` is an enum sensor.
- Needs the Mosquitto broker app and the MQTT integration for the entities;
  the OLED, notifications and safe shutdown work without them.

## 1.0.0

- First release: Home Assistant OS version of
  [in-sympathy/ups_hat_e](https://github.com/in-sympathy/ups_hat_e).
- UPS HAT (E) entities, notify-action notifications, clean low-battery
  shutdown through the Supervisor, Pioneer600 OLED status screen.
