#!/usr/bin/env python3
"""
UPS HAT (E) + Pioneer600 OLED monitor - Home Assistant OS app.

The Home Assistant OS version of github.com/in-sympathy/ups_hat_e. Same UPS
register handling, same debounced mains-lost/restored detection, same
low-voltage rule and the same OLED status screen - with three HA OS changes:

  * Notifications go through a Home Assistant notify action (notify.notify by
    default, so every device with the HA app gets them) instead of Alertzy.
  * UPS readings become Home Assistant entities through MQTT discovery
    (sensor.ups_battery, binary_sensor.ups_mains_power, ...), grouped under a
    "UPS HAT (E)" device.
  * The low-battery shutdown goes through the Supervisor: stop Home Assistant
    Core cleanly (closes the database), arm the UPS's "power back on when
    charging" trigger, then shut the host down.

Hardware is accessed without RPi.GPIO/spidev/smbus C extensions, so the
container needs no compiler: smbus2 for I2C, python-periphery for SPI and the
GPIO character device.
"""

import fcntl
import glob
import json
import os
import queue
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

import paho.mqtt.client as mqtt
import psutil
from PIL import Image, ImageDraw, ImageFont
from smbus2 import SMBus

try:
    from periphery import GPIO, SPI
    PERIPHERY_AVAILABLE = True
except ImportError:  # pragma: no cover - the Dockerfile installs it
    PERIPHERY_AVAILABLE = False


# ---------------------------------------------------------------------------
# Options (Settings -> Apps -> this app -> Configuration)
# ---------------------------------------------------------------------------
OPTIONS_PATH = "/data/options.json"
DEFAULT_OPTIONS = {
    "name": "Kvadrat",
    "notifications": True,
    "notify_action": "notify.notify",
    "safe_shutdown": True,
    "oled": True,
    "oled_interfaces": ["end0", "wlan0"],
    "poll_interval": 2,
}


def load_options(path=OPTIONS_PATH):
    options = dict(DEFAULT_OPTIONS)
    try:
        with open(path) as f:
            options.update(json.load(f))
    except (OSError, ValueError) as e:
        log(f"Could not read {path} ({e}); using defaults")
    return options


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


# ---------------------------------------------------------------------------
# Supervisor / Home Assistant API
# ---------------------------------------------------------------------------
SUPERVISOR_URL = "http://supervisor"


def supervisor_request(method, path, payload=None, timeout=10):
    """Call the Supervisor API (or HA Core through its /core/api proxy).
    Returns (status, parsed JSON or None); raises on network errors and
    non-2xx codes."""
    token = os.environ.get("SUPERVISOR_TOKEN", "")
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        SUPERVISOR_URL + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read()
        try:
            return resp.status, json.loads(body) if body else None
        except ValueError:
            return resp.status, None


def supervisor_call(method, path, payload=None, timeout=10):
    return supervisor_request(method, path, payload, timeout)[0]


class Notifier:
    """Notifications run on their own thread, so a slow or restarting Core
    can never stall the main loop - including the low-voltage check."""

    NOTIFY_RETRIES = 60  # x 5 s: covers Core still starting after a boot

    def __init__(self, options):
        self._options = options
        self._jobs = queue.Queue()
        self._failing = False
        threading.Thread(target=self._worker, daemon=True).start()

    def notify(self, message, title=None):
        if not self._options["notifications"]:
            log(f"[notification off] {message}")
            return
        self._jobs.put((title or f"{self._options['name']} UPS", message, 0))

    def _worker(self):
        while True:
            title, message, attempts = self._jobs.get()
            if self._send(title, message):
                continue
            if attempts < self.NOTIFY_RETRIES:
                time.sleep(5)
                self._jobs.put((title, message, attempts + 1))
            else:
                log(f"Giving up on notification: {message}")

    def _send(self, title, message):
        domain, _, service = self._options["notify_action"].partition(".")
        try:
            supervisor_call("POST", f"/core/api/services/{domain}/{service}",
                            {"title": title, "message": message})
            log(f"Notified: {message}")
            self._failing = False
            return True
        except (urllib.error.URLError, OSError) as e:
            if not self._failing:
                log(f"Notification not sent yet ({e}), will retry: {message}")
            self._failing = True
            return False


# Version 1.0.0 created these with Home Assistant's state API (no unique ID).
# If they're still in the state machine when the MQTT entities appear, the new
# entities would get "_2" IDs - so they're removed first. Matched by their
# 1.0.0 friendly names, so the new MQTT entities are never touched.
LEGACY_STATES = {
    "sensor.ups_battery": "UPS battery",
    "binary_sensor.ups_mains_power": "UPS mains power",
    "sensor.ups_status": "UPS status",
    "sensor.ups_battery_voltage": "UPS battery voltage",
    "sensor.ups_lowest_cell_voltage": "UPS lowest cell voltage",
    "sensor.ups_battery_current": "UPS battery current",
    "sensor.ups_input_power": "UPS input power",
    "sensor.ups_remaining_capacity": "UPS remaining capacity",
    "sensor.ups_time_to_empty": "UPS time to empty",
    "sensor.ups_time_to_full": "UPS time to full",
}


def remove_legacy_states():
    removed = 0
    for entity_id, legacy_name in LEGACY_STATES.items():
        try:
            _, state = supervisor_request("GET", f"/core/api/states/{entity_id}")
        except urllib.error.HTTPError:
            continue  # 404: not there
        except (urllib.error.URLError, OSError):
            return  # Core not up (e.g. right after boot): nothing left over
        if (state or {}).get("attributes", {}).get("friendly_name") == legacy_name:
            try:
                supervisor_call("DELETE", f"/core/api/states/{entity_id}")
                removed += 1
            except (urllib.error.URLError, OSError) as e:
                log(f"Could not remove old state {entity_id}: {e}")
    if removed:
        log(f"Removed {removed} entities left over from version 1.0.0")


APP_VERSION = "1.1.0"
MQTT_BASE = "ups_hat_e"
MQTT_STATE = f"{MQTT_BASE}/state"
MQTT_AVAILABILITY = f"{MQTT_BASE}/availability"
HA_STATUS = "homeassistant/status"
DISCOVERY_PREFIX = "homeassistant"
STATE_REPUBLISH_SECONDS = 30
STATUS_OPTIONS = ["Fast charging", "Charging", "On mains", "On battery"]

# (component, key, name, extra config). Entity IDs stay those of 1.0.0:
# <component>.ups_<key>.
ENTITIES = [
    ("sensor", "battery", "Battery", {
        "device_class": "battery", "unit_of_measurement": "%",
        "state_class": "measurement", "value_template": "{{ value_json.battery }}"}),
    ("binary_sensor", "mains_power", "Mains power", {
        "device_class": "power", "payload_on": "on", "payload_off": "off",
        "value_template": "{{ value_json.mains }}"}),
    ("sensor", "status", "Status", {
        "device_class": "enum", "options": STATUS_OPTIONS,
        "icon": "mdi:power-plug-battery", "value_template": "{{ value_json.status }}"}),
    ("sensor", "battery_voltage", "Battery voltage", {
        "device_class": "voltage", "unit_of_measurement": "V",
        "state_class": "measurement", "suggested_display_precision": 2,
        "value_template": "{{ value_json.battery_v }}"}),
    ("sensor", "lowest_cell_voltage", "Lowest cell voltage", {
        "device_class": "voltage", "unit_of_measurement": "V",
        "state_class": "measurement", "suggested_display_precision": 3,
        "value_template": "{{ value_json.lowest_cell_v }}",
        "json_attributes_topic": MQTT_STATE,
        "json_attributes_template": "{{ {'cells_v': value_json.cells_v} | tojson }}"}),
    ("sensor", "battery_current", "Battery current", {
        "device_class": "current", "unit_of_measurement": "mA",
        "state_class": "measurement", "value_template": "{{ value_json.battery_ma }}"}),
    ("sensor", "input_power", "Input power", {
        "device_class": "power", "unit_of_measurement": "W",
        "state_class": "measurement", "suggested_display_precision": 2,
        "value_template": "{{ value_json.input_w }}"}),
    ("sensor", "remaining_capacity", "Remaining capacity", {
        "unit_of_measurement": "mAh", "state_class": "measurement",
        "icon": "mdi:battery-heart-variant",
        "value_template": "{{ value_json.remaining_mah }}"}),
    ("sensor", "time_to_empty", "Time to empty", {
        "device_class": "duration", "unit_of_measurement": "min",
        "value_template": "{{ value_json.time_to_empty }}"}),
    ("sensor", "time_to_full", "Time to full", {
        "device_class": "duration", "unit_of_measurement": "min",
        "value_template": "{{ value_json.time_to_full }}"}),
]


def discovery_messages():
    """(topic, payload) for every entity's retained discovery config."""
    device = {
        "identifiers": [MQTT_BASE],
        "name": "UPS HAT (E)",
        "manufacturer": "Waveshare",
        "model": "UPS HAT (E)",
        "sw_version": APP_VERSION,
    }
    for component, key, name, extra in ENTITIES:
        config = {
            "name": name,
            "unique_id": f"{MQTT_BASE}_{key}",
            "default_entity_id": f"{component}.ups_{key}",
            "state_topic": MQTT_STATE,
            "availability_topic": MQTT_AVAILABILITY,
            "device": device,
            **extra,
        }
        yield f"{DISCOVERY_PREFIX}/{component}/{MQTT_BASE}/{key}/config", json.dumps(config)


def mqtt_settings():
    """Broker address and credentials from the Supervisor (Mosquitto app)."""
    _, body = supervisor_request("GET", "/services/mqtt")
    return (body or {}).get("data") or {}


class MqttLink:
    """Publishes the UPS as an MQTT-discovered device. Reconnects by itself;
    if no broker is installed it keeps checking every minute."""

    RETRY_SECONDS = 60

    def __init__(self):
        self.client = None
        self.connected = False
        self._next_try = 0.0
        self._last_payload = None
        self._last_publish = 0.0
        self._available = None
        self._warned = False
        self._stopping = False

    # -- connection ------------------------------------------------------
    def ensure_started(self):
        if self.client is not None or time.monotonic() < self._next_try:
            return
        self._next_try = time.monotonic() + self.RETRY_SECONDS
        try:
            cfg = mqtt_settings()
        except (urllib.error.URLError, OSError) as e:
            cfg = {}
            if not self._warned:
                log(f"No MQTT broker available ({e}) - install the Mosquitto broker "
                    "app; checking again every minute")
                self._warned = True
        if not cfg.get("host"):
            return
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                             client_id=f"{MQTT_BASE}-{socket.gethostname()}")
        if cfg.get("username"):
            client.username_pw_set(cfg["username"], cfg.get("password"))
        if cfg.get("ssl"):
            client.tls_set()
        client.will_set(MQTT_AVAILABILITY, "offline", retain=True)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        client.reconnect_delay_set(1, 30)
        client.connect_async(cfg["host"], int(cfg.get("port", 1883)), keepalive=60)
        client.loop_start()
        self.client = client
        log(f"MQTT: connecting to {cfg['host']}:{cfg.get('port', 1883)}")

    def _on_connect(self, client, _userdata, _flags, reason_code, _properties):
        if reason_code.is_failure:
            log(f"MQTT: connection refused ({reason_code})")
            return
        self.connected = True
        log("MQTT: connected - publishing the UPS HAT (E) device")
        client.subscribe(HA_STATUS)
        self._publish_discovery()

    def _on_disconnect(self, _client, _userdata, _flags, reason_code, _properties):
        if self.connected and not self._stopping:
            log(f"MQTT: disconnected ({reason_code}) - reconnecting")
        self.connected = False

    def _on_message(self, _client, _userdata, msg):
        # Home Assistant restarted: send everything again so it's back at once
        if msg.topic == HA_STATUS and msg.payload == b"online":
            self._publish_discovery()

    def _publish_discovery(self):
        for topic, payload in discovery_messages():
            self.client.publish(topic, payload, retain=True)
        self._available = None  # re-send availability and state
        self._last_payload = None

    # -- called from the main loop ------------------------------------------
    def publish(self, reading):
        """reading: the latest UPS read, or None if the UPS isn't readable."""
        if not self.connected:
            return
        available = "online" if reading is not None else "offline"
        if available != self._available:
            self.client.publish(MQTT_AVAILABILITY, available, retain=True)
            self._available = available
        if reading is None:
            return
        payload = json.dumps(ups_payload(reading))
        now = time.monotonic()
        if payload != self._last_payload or now - self._last_publish >= STATE_REPUBLISH_SECONDS:
            self.client.publish(MQTT_STATE, payload)
            self._last_payload, self._last_publish = payload, now

    def stop(self):
        self._stopping = True
        if self.client is not None:
            if self.connected:
                self.client.publish(MQTT_AVAILABILITY, "offline", retain=True).wait_for_publish(2)
            self.client.disconnect()
            self.client.loop_stop()
            self.client = None


# ---------------------------------------------------------------------------
# UPS HAT (E) - register map from Waveshare's Register Manual
# ---------------------------------------------------------------------------
UPS_ADDR = 0x2D
I2C_BUS = 1
REG_POWER_OFF_TRIGGER = 0x01   # write 0x55: cut Pi power in ~30 s, power it
POWER_OFF_TRIGGER_VALUE = 0x55  # back on once charging is detected
LOW_VOL = 3150                  # mV per cell, unchanged from Waveshare's demo
LOW_VOLTAGE_SHUTDOWN_SECONDS = 60
POWER_STATE_CONFIRMATIONS = 3   # consecutive matching reads before trusting a
                                # mains change (filters single noisy reads)
BIT_CHARGING = 0x80
BIT_FAST_CHARGING = 0x40
BIT_VBUS_POWERED = 0x20         # Register Manual: "VBUS is powered" (the stock
                                # demo's "Discharge state" label is wrong)


def read_ups(bus):
    """One full read of the UPS. Raises OSError on I2C errors."""
    status = bus.read_i2c_block_data(UPS_ADDR, 0x02, 1)[0]
    vbus = bus.read_i2c_block_data(UPS_ADDR, 0x10, 6)
    batt = bus.read_i2c_block_data(UPS_ADDR, 0x20, 12)
    cells = bus.read_i2c_block_data(UPS_ADDR, 0x30, 8)

    current = batt[2] | batt[3] << 8
    if current > 0x7FFF:
        current -= 0xFFFF  # same conversion as Waveshare's demo
    return {
        "charging": bool(status & BIT_CHARGING),
        "fast_charging": bool(status & BIT_FAST_CHARGING),
        "vbus_powered": bool(status & BIT_VBUS_POWERED),
        "vbus_mv": vbus[0] | vbus[1] << 8,
        "vbus_ma": vbus[2] | vbus[3] << 8,
        "vbus_mw": vbus[4] | vbus[5] << 8,
        "battery_mv": batt[0] | batt[1] << 8,
        "battery_ma": current,
        "percent": batt[4] | batt[5] << 8,
        "remaining_mah": batt[6] | batt[7] << 8,
        "minutes_to_empty": batt[8] | batt[9] << 8,
        "minutes_to_full": batt[10] | batt[11] << 8,
        "cells_mv": [cells[i] | cells[i + 1] << 8 for i in (0, 2, 4, 6)],
    }


def ups_status_text(r):
    if r["fast_charging"]:
        return "Fast charging"
    if r["charging"]:
        return "Charging"
    if r["vbus_powered"]:
        return "On mains"
    return "On battery"


def ups_payload(r):
    """The JSON state message for one UPS reading (see ENTITIES)."""
    on_battery = r["battery_ma"] < 0
    return {
        "battery": r["percent"],
        "mains": "on" if r["vbus_powered"] else "off",
        "status": ups_status_text(r),
        "battery_v": round(r["battery_mv"] / 1000, 2),
        "lowest_cell_v": round(min(r["cells_mv"]) / 1000, 3),
        "cells_v": [round(c / 1000, 3) for c in r["cells_mv"]],
        "battery_ma": r["battery_ma"],
        "input_w": round(r["vbus_mw"] / 1000, 2),
        "remaining_mah": r["remaining_mah"],
        # null renders as "None", which an MQTT sensor shows as unknown
        "time_to_empty": r["minutes_to_empty"] if on_battery else None,
        "time_to_full": None if on_battery else r["minutes_to_full"],
    }


class PowerWatch:
    """Debounced mains-lost/restored detection and the low-voltage rule -
    the same logic as ups.py, with time-based counting so it doesn't depend
    on the poll interval."""

    def __init__(self, ha):
        self.ha = ha
        self.confirmed = None   # confirmed mains state; None = not yet known
        self.candidate = None
        self.count = 0
        self.low_since = None
        self.low_alerted = False

    def update(self, r, now):
        """Returns True when the low-voltage shutdown is due."""
        vbus = r["vbus_powered"]
        if vbus == self.candidate:
            self.count += 1
        else:
            self.candidate, self.count = vbus, 1

        if self.count >= POWER_STATE_CONFIRMATIONS:
            pct = r["percent"]
            if self.confirmed is None:
                self.confirmed = vbus
                self.ha.notify(f"Started up on mains - battery at {pct}%." if vbus
                               else f"Started up on battery at {pct}%.")
            elif vbus != self.confirmed:
                self.confirmed = vbus
                if vbus:
                    self.low_alerted = False
                    self.ha.notify(f"Mains power restored. Charging at {pct}%.")
                else:
                    self.ha.notify(f"Mains power lost. Running on UPS battery ({pct}%).")

        low = any(c < LOW_VOL for c in r["cells_mv"]) and r["battery_ma"] < 50
        if not low:
            self.low_since = None
            return False
        if self.low_since is None:
            self.low_since = now
            if not self.low_alerted:  # one alert per discharge
                self.low_alerted = True
                self.ha.notify(
                    f"Battery critically low ({r['percent']}%). Shutting down in "
                    f"{LOW_VOLTAGE_SHUTDOWN_SECONDS} s unless power returns.")
        return now - self.low_since >= LOW_VOLTAGE_SHUTDOWN_SECONDS


def safe_shutdown(bus, ha, options):
    """Stop Core cleanly, arm the UPS power-back-on trigger, shut down."""
    if not options["safe_shutdown"]:
        log("Low-voltage shutdown due, but safe_shutdown is off - not shutting down")
        return False
    ha.notify("Battery empty - shutting Home Assistant down now. "
              "It starts again by itself when power returns.")
    time.sleep(5)  # let the notification leave before Core stops
    log("Stopping Home Assistant Core (closes the database cleanly)")
    try:
        supervisor_call("POST", "/core/stop", timeout=180)
    except (urllib.error.URLError, OSError) as e:
        log(f"Core stop failed ({e}); shutting down anyway")
    # The UPS cuts power ~30 s after this write and powers the Pi back on
    # once charging is detected - so it goes after Core has stopped, leaving
    # those 30 s for the rest of the OS shutdown.
    try:
        bus.write_byte_data(UPS_ADDR, REG_POWER_OFF_TRIGGER, POWER_OFF_TRIGGER_VALUE)
        log("UPS armed: power cut in ~30 s, power back on when charging")
    except OSError as e:
        log(f"Could not arm the UPS power-on trigger ({e})")
    log("Shutting the host down")
    try:
        supervisor_call("POST", "/host/shutdown", timeout=60)
    except (urllib.error.URLError, OSError) as e:
        log(f"Host shutdown request failed ({e})")
    return True


# ---------------------------------------------------------------------------
# Pioneer600 OLED - SSD1306 128x64 over SPI0 CE0, DC = GPIO16, RST = GPIO19
# ---------------------------------------------------------------------------
OLED_WIDTH, OLED_HEIGHT = 128, 64
OLED_DC_LINE, OLED_RST_LINE = 16, 19
OLED_SPI_DEV = "/dev/spidev0.0"
OLED_SPI_HZ = 8_000_000
PIONEER600_PROBE_ADDRESSES = (0x68, 0x20)  # DS3231 RTC, PCF8574 expander
GPIO_GET_CHIPINFO_IOCTL = 0x8044B401        # _IOR(0xB4, 0x01, gpiochip_info)


def find_header_gpiochip():
    """The /dev/gpiochipN that drives the 40-pin header. On a Pi 5 that's the
    RP1 chip, whose number changes between kernels - so find it by label."""
    candidates = []
    for path in sorted(glob.glob("/dev/gpiochip*")):
        try:
            with open(path, "rb") as f:
                info = bytearray(68)
                fcntl.ioctl(f.fileno(), GPIO_GET_CHIPINFO_IOCTL, info)
        except OSError:
            continue
        label = info[32:64].split(b"\0")[0].decode(errors="replace")
        lines = int.from_bytes(info[64:68], "little")
        candidates.append((path, label, lines))
    for path, label, lines in candidates:
        if "rp1" in label:
            return path
    for path, label, lines in candidates:  # older Pis
        if label.startswith("pinctrl-bcm") and lines >= 28:
            return path
    raise OSError(f"no 40-pin header GPIO chip found among {candidates}")


class SSD1306:
    """Same init sequence and framing as the Waveshare-derived driver in
    ups.py, on python-periphery instead of RPi.GPIO + spidev."""

    PAGES = OLED_HEIGHT // 8

    def __init__(self, chip_path):
        self.spi = SPI(OLED_SPI_DEV, 0, OLED_SPI_HZ)
        self.dc = GPIO(chip_path, OLED_DC_LINE, "out")
        self.rst = GPIO(chip_path, OLED_RST_LINE, "out")
        self.buffer = bytearray(OLED_WIDTH * self.PAGES)

    def _command(self, *cmds):
        self.dc.write(False)
        for cmd in cmds:
            self.spi.transfer([cmd])

    def begin(self):
        self.rst.write(True)
        time.sleep(0.001)
        self.rst.write(False)
        time.sleep(0.010)
        self.rst.write(True)
        self._command(
            0xAE, 0xD5, 0x80, 0xA8, 0x3F, 0xD3, 0x00, 0x40, 0x8D, 0x14,
            0x20, 0x00, 0xA1, 0xC8, 0xDA, 0x12, 0x81, 0xCF, 0xD9, 0xF1,
            0xDB, 0x40, 0xA4, 0xA6, 0xAF)

    def show(self, image):
        pix = image.load()
        i = 0
        for page in range(self.PAGES):
            for x in range(OLED_WIDTH):
                byte = 0
                for bit in range(8):
                    if pix[x, page * 8 + bit]:
                        byte |= 1 << bit
                self.buffer[i] = byte
                i += 1
        self._command(0x21, 0, OLED_WIDTH - 1, 0x22, 0, self.PAGES - 1)
        self.dc.write(True)
        self.spi.transfer(self.buffer)

    def off(self):
        try:
            self._command(0xAE)
        finally:
            for dev in (self.dc, self.rst, self.spi):
                try:
                    dev.close()
                except Exception:
                    pass


def pioneer600_present(bus):
    for addr in PIONEER600_PROBE_ADDRESSES:
        try:
            bus.read_byte(addr)
            log(f"Pioneer600 found ({'DS3231' if addr == 0x68 else 'PCF8574'} at {hex(addr)})")
            return True
        except OSError:
            continue
    return False


_fonts = {}


def get_font(size):
    if size not in _fonts:
        try:
            _fonts[size] = ImageFont.load_default(size=size)
        except TypeError:
            _fonts[size] = ImageFont.load_default()
    return _fonts[size]


def pick_font_size(num_lines):
    return 11 if num_lines <= 4 else 10 if num_lines == 5 else 8


def fmt_size(n_bytes):
    size = float(n_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if size < 1024 or unit == "PB":
            text = f"{size:.0f}" if size >= 100 else f"{size:.1f}".rstrip("0").rstrip(".")
            return f"{text} {unit}"
        size /= 1024


def fit_line(text, font, draw):
    if draw.textbbox((0, 0), text, font=font)[2] <= OLED_WIDTH:
        return text
    while text and draw.textbbox((0, 0), text + "..", font=font)[2] > OLED_WIDTH:
        text = text[:-1]
    return text + ".." if text else ""


def cpu_temp_c():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return int(f.read().strip()) / 1000
    except (OSError, ValueError):
        return None


def oled_lines(reading, interfaces, cycle):
    """Text lines for the screen, plus the index of the network line when it
    alternates between several connected interfaces (else None)."""
    if reading is None:
        lines = ["UPS: no data"]
    else:
        word = "Charging" if (reading["charging"] or reading["fast_charging"]) else "Battery"
        lines = [f"{word}: {reading['percent']}%"]
    cycling = None

    try:
        addrs = psutil.net_if_addrs()
        up = []
        for name in interfaces:
            ip = next((a.address for a in addrs.get(name, ()) if a.family == socket.AF_INET), None)
            if ip:
                up.append(f"{name}: {ip}")
        if up:
            lines.append(up[cycle % len(up)])
            if len(up) > 1:
                cycling = len(lines) - 1
    except Exception:
        pass

    try:
        vm = psutil.virtual_memory()
        lines.append(f"RAM: {fmt_size(vm.available)} / {fmt_size(vm.total)}")
    except Exception:
        pass

    temp = cpu_temp_c()
    if temp is not None:
        lines.append(f"CPU: {psutil.cpu_percent(interval=None):.0f}% | {temp:.0f} °C")

    try:
        du = psutil.disk_usage("/")
        lines.append(f"Disk: {fmt_size(du.free)} / {fmt_size(du.total)}")
    except Exception:
        pass
    return lines, cycling


def render(image, draw, lines, cycling):
    font = get_font(pick_font_size(len(lines)))
    if cycling is not None:
        hinted = lines[cycling] + " >>>"
        if draw.textbbox((0, 0), hinted, font=font)[2] <= OLED_WIDTH:
            lines[cycling] = hinted
    draw.rectangle((0, 0, OLED_WIDTH, OLED_HEIGHT), fill=0)
    step = OLED_HEIGHT // max(len(lines), 1)
    for i, line in enumerate(lines):
        draw.text((0, i * step), fit_line(line, font, draw), font=font, fill=255)


class Oled:
    """Finds and drives the screen; retries quietly while it isn't ready."""

    RETRY_SECONDS = 60

    def __init__(self, options):
        self.enabled = options["oled"] and PERIPHERY_AVAILABLE
        self.interfaces = options["oled_interfaces"]
        self.disp = None
        self.give_up_at = time.monotonic() + self.RETRY_SECONDS
        self.cycle = 0
        self.image = Image.new("1", (OLED_WIDTH, OLED_HEIGHT))
        self.draw = ImageDraw.Draw(self.image)
        if options["oled"] and not PERIPHERY_AVAILABLE:
            log("OLED off: python-periphery is missing")

    def tick(self, bus, reading):
        if not self.enabled:
            return
        if self.disp is None:
            if time.monotonic() > self.give_up_at:
                return
            if not pioneer600_present(bus):
                return
            try:
                chip = find_header_gpiochip()
                disp = SSD1306(chip)
                disp.begin()
                self.disp = disp
                log(f"OLED ready (GPIO chip {chip}, {OLED_SPI_DEV})")
            except Exception as e:
                log(f"OLED init failed: {e}")
                self.enabled = False
                return
        self.cycle += 1
        try:
            lines, cycling = oled_lines(reading, self.interfaces, self.cycle)
            render(self.image, self.draw, lines, cycling)
            self.disp.show(self.image)
        except Exception as e:
            log(f"OLED update failed, skipping: {e}")

    def off(self):
        if self.disp is not None:
            self.disp.off()
            self.disp = None


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------
def main():
    options = load_options()
    log(f"Starting {APP_VERSION} - options: {json.dumps(options)}")
    ha = Notifier(options)
    watch = PowerWatch(ha)
    oled = Oled(options)
    link = MqttLink()
    stop = threading.Event()

    def on_signal(signum, _frame):
        log(f"Signal {signum} - stopping")
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    remove_legacy_states()

    bus = None
    ups_ok = None
    shutdown_logged = False
    while not stop.is_set():
        link.ensure_started()
        reading = None
        try:
            if bus is None:
                bus = SMBus(I2C_BUS)
            reading = read_ups(bus)
            if ups_ok is not True:
                log(f"UPS HAT (E) found at {hex(UPS_ADDR)}: {ups_status_text(reading)}, "
                    f"{reading['percent']}%")
                ups_ok = True
        except (OSError, FileNotFoundError) as e:
            if ups_ok is not False:
                log(f"UPS not readable ({e}) - retrying every poll")
                ups_ok = False
        link.publish(reading)

        if reading is not None:
            due = watch.update(reading, time.monotonic())
            if due and not shutdown_logged:
                shutdown_logged = True
                if safe_shutdown(bus, ha, options):
                    oled.off()
                    stop.wait(120)  # the host is going down
                    return
            elif not due:
                shutdown_logged = False

        if bus is not None:
            oled.tick(bus, reading)
        stop.wait(options["poll_interval"])

    oled.off()
    link.stop()
    log("Stopped")


if __name__ == "__main__":
    sys.exit(main())
