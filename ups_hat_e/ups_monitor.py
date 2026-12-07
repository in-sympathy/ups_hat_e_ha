#!/usr/bin/env python3
"""
UPS HAT (E) + Pioneer600 OLED monitor - Home Assistant OS app.

The Home Assistant OS version of github.com/in-sympathy/ups_hat_e. Same UPS
register handling, same debounced mains-lost/restored detection, same
low-voltage rule and the same OLED status screen - with three HA OS changes:

  * Notifications go through a Home Assistant notify action (notify.notify by
    default, so every device with the HA app gets them) instead of Alertzy.
  * UPS readings are published to Home Assistant as entities
    (sensor.ups_battery, binary_sensor.ups_mains_power, ...).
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


def supervisor_call(method, path, payload=None, timeout=10):
    """Call the Supervisor API (or HA Core through its /core/api proxy).
    Returns the HTTP status; raises on network errors and non-2xx codes."""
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
        return resp.status


class HomeAssistantLink:
    """Everything that talks to Home Assistant runs on one background thread,
    so a slow or restarting Core can never stall the main loop - including
    the low-voltage safety check."""

    REPOST_ALL_SECONDS = 60  # re-send everything now and then: posted states
                             # vanish when Core restarts
    NOTIFY_RETRIES = 60      # x 5 s

    def __init__(self, options):
        self._options = options
        self._jobs = queue.Queue()
        self._lock = threading.Lock()
        self._pending_states = {}
        self._last_posted = {}
        self._last_full_post = 0.0
        threading.Thread(target=self._worker, daemon=True).start()

    # -- called from the main loop -----------------------------------------
    def set_states(self, states):
        """states: {entity_id: (state, attributes)} - posted if changed."""
        with self._lock:
            self._pending_states.update(states)

    def notify(self, message, title=None):
        if not self._options["notifications"]:
            log(f"[notification off] {message}")
            return
        self._jobs.put(("notify", title or f"{self._options['name']} UPS", message, 0))

    # -- worker thread -------------------------------------------------------
    def _worker(self):
        while True:
            try:
                job = self._jobs.get(timeout=1)
            except queue.Empty:
                job = None
            if job and job[0] == "notify":
                _, title, message, attempts = job
                if not self._send_notification(title, message):
                    # Core may still be starting (right after boot) or
                    # restarting - keep trying for about 5 minutes.
                    if attempts < self.NOTIFY_RETRIES:
                        time.sleep(5)
                        self._jobs.put(("notify", title, message, attempts + 1))
                    else:
                        log(f"Giving up on notification: {message}")
            self._flush_states()

    def _send_notification(self, title, message):
        domain, _, service = self._options["notify_action"].partition(".")
        try:
            supervisor_call(
                "POST",
                f"/core/api/services/{domain}/{service}",
                {"title": title, "message": message},
            )
            log(f"Notified: {message}")
            self._notify_failing = False
            return True
        except (urllib.error.URLError, OSError) as e:
            if not getattr(self, "_notify_failing", False):
                log(f"Notification not sent yet ({e}), will retry: {message}")
            self._notify_failing = True
            return False

    def _flush_states(self):
        now = time.monotonic()
        full = now - self._last_full_post >= self.REPOST_ALL_SECONDS
        with self._lock:
            pending = dict(self._pending_states)
        ok = True
        for entity_id, value in pending.items():
            if not full and self._last_posted.get(entity_id) == value:
                continue
            state, attributes = value
            try:
                supervisor_call(
                    "POST",
                    f"/core/api/states/{entity_id}",
                    {"state": state, "attributes": attributes},
                )
                self._last_posted[entity_id] = value
            except (urllib.error.URLError, OSError):
                ok = False  # Core restarting - try again next round
                break
        if full and ok:
            self._last_full_post = now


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


def ups_entities(r):
    """Home Assistant entities for one UPS reading."""
    on_battery = r["battery_ma"] < 0
    cell_min = min(r["cells_mv"])
    return {
        "sensor.ups_battery": (r["percent"], {
            "friendly_name": "UPS battery", "unit_of_measurement": "%",
            "device_class": "battery", "state_class": "measurement"}),
        "binary_sensor.ups_mains_power": ("on" if r["vbus_powered"] else "off", {
            "friendly_name": "UPS mains power", "device_class": "power"}),
        "sensor.ups_status": (ups_status_text(r), {
            "friendly_name": "UPS status", "icon": "mdi:power-plug-battery"}),
        "sensor.ups_battery_voltage": (round(r["battery_mv"] / 1000, 2), {
            "friendly_name": "UPS battery voltage", "unit_of_measurement": "V",
            "device_class": "voltage", "state_class": "measurement"}),
        "sensor.ups_lowest_cell_voltage": (round(cell_min / 1000, 3), {
            "friendly_name": "UPS lowest cell voltage", "unit_of_measurement": "V",
            "device_class": "voltage", "state_class": "measurement",
            "cells_v": [round(c / 1000, 3) for c in r["cells_mv"]]}),
        "sensor.ups_battery_current": (r["battery_ma"], {
            "friendly_name": "UPS battery current", "unit_of_measurement": "mA",
            "device_class": "current", "state_class": "measurement"}),
        "sensor.ups_input_power": (round(r["vbus_mw"] / 1000, 2), {
            "friendly_name": "UPS input power", "unit_of_measurement": "W",
            "device_class": "power", "state_class": "measurement"}),
        "sensor.ups_remaining_capacity": (r["remaining_mah"], {
            "friendly_name": "UPS remaining capacity", "unit_of_measurement": "mAh",
            "state_class": "measurement", "icon": "mdi:battery-heart-variant"}),
        "sensor.ups_time_to_empty": (r["minutes_to_empty"] if on_battery else "unknown", {
            "friendly_name": "UPS time to empty", "unit_of_measurement": "min",
            "device_class": "duration"}),
        "sensor.ups_time_to_full": (r["minutes_to_full"] if not on_battery else "unknown", {
            "friendly_name": "UPS time to full", "unit_of_measurement": "min",
            "device_class": "duration"}),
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
    log(f"Starting - options: {json.dumps(options)}")
    ha = HomeAssistantLink(options)
    watch = PowerWatch(ha)
    oled = Oled(options)
    stop = threading.Event()

    def on_signal(signum, _frame):
        log(f"Signal {signum} - stopping")
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    bus = None
    ups_ok = None
    shutdown_logged = False
    while not stop.is_set():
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
            ha.set_states({"sensor.ups_status": ("unavailable", {"friendly_name": "UPS status"})})

        if reading is not None:
            ha.set_states(ups_entities(reading))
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
    log("Stopped")


if __name__ == "__main__":
    sys.exit(main())
