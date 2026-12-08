# UPS HAT (E) + Pioneer600

Home Assistant OS version of [in-sympathy/ups_hat_e](https://github.com/in-sympathy/ups_hat_e).

## What it does

- Reads the Waveshare UPS HAT (E) over I2C every few seconds and publishes,
  through MQTT discovery as a **UPS HAT (E)** device:
  `sensor.ups_battery`, `binary_sensor.ups_mains_power`, `sensor.ups_status`,
  `sensor.ups_battery_voltage`, `sensor.ups_lowest_cell_voltage`,
  `sensor.ups_battery_current`, `sensor.ups_input_power`,
  `sensor.ups_remaining_capacity`, `sensor.ups_time_to_empty`,
  `sensor.ups_time_to_full`.
- Sends notifications (through `notify.notify` by default) on startup,
  mains lost, mains restored, and when the battery is critically low.
- Low battery: when any cell stays below 3.15 V on battery for 60 s, it stops
  Home Assistant Core (closing the database cleanly), arms the UPS to power the
  Pi back on once charging resumes, and shuts the host down.
- If a Pioneer600 is stacked, shows battery, network, RAM, CPU and disk on
  its OLED (SPI0 CE0, DC = GPIO16, RST = GPIO19).

## Requirements

- `dtparam=i2c_arm=on` and `dtparam=spi=on` in the boot partition's
  `config.txt`, and `i2c-dev` loaded (`/etc/modules-load.d/rpi-i2c.conf`).
- The **Mosquitto broker** app and the **MQTT** integration, for the entities.
  Broker credentials are picked up automatically.

## Notes

The entities keep the IDs of version 1.0.0, so existing dashboards and
automations keep working. Leftover 1.0.0 states are removed on start.
