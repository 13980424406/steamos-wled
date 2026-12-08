#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
. "$ROOT/lib/settings.sh"
TEST_ROOT="$(mktemp -d)"
SERVER_PID=""
cleanup() {
	if [[ -n "$SERVER_PID" ]]; then
		kill "$SERVER_PID" 2>/dev/null || true
	fi
	rm -rf -- "$TEST_ROOT"
}
trap cleanup EXIT

fail() {
	echo "FAIL: $*" >&2
	exit 1
}

assert_invalid() {
	local label="$1"
	shift
	if validate_installer_settings "$@"; then
		echo "FAIL: accepted invalid $label" >&2
		exit 1
	fi
}

validate_installer_settings wled "192.168.1.50" 21324 17 \
	/dev/ttyACM0 115200 adalight
validate_installer_settings usb "" 65535 256 \
	/dev/ttyACM0 921600 json
validate_installer_settings usb "" 21324 17 \
	/dev/ttyACM0 1500000 adalight

assert_invalid "port zero" wled host 0 17 /dev/ttyACM0 115200 adalight
assert_invalid "port overflow" wled host 65536 17 /dev/ttyACM0 115200 adalight
assert_invalid "non-numeric port" wled host 2x 17 /dev/ttyACM0 115200 adalight
assert_invalid "LED count zero" wled host 21324 0 /dev/ttyACM0 115200 adalight
assert_invalid "LED count overflow" wled host 21324 257 /dev/ttyACM0 115200 adalight
assert_invalid "unsupported baud" usb "" 21324 17 /dev/ttyACM0 250000 adalight
assert_invalid "WLED-unsupported baud" usb "" 21324 17 /dev/ttyACM0 9600 adalight
assert_invalid "relative device path" usb "" 21324 17 ttyACM0 115200 adalight
assert_invalid "unsupported protocol" usb "" 21324 17 /dev/ttyACM0 115200 ws2812
assert_invalid "missing WLED host" wled "" 21324 17 /dev/ttyACM0 115200 adalight
assert_invalid "whitespace in host" wled $'wled\nhost' 21324 17 \
	/dev/ttyACM0 115200 adalight
assert_invalid "control character in device" usb "" 21324 17 \
	$'/dev/ttyACM0\n' 115200 adalight

config="$TEST_ROOT/steamos-wled.conf"
write_bridge_config "$config" both 'host&part%name' 21324 17 \
	'/dev/serial|adapter' 115200 adalight
PYTHONPATH="$ROOT/bridge" python3 - "$config" <<'PY'
import sys

from steamos_wled_bridge import load_config

settings = load_config(sys.argv[1])
assert settings["wled_host"] == "host&part%name"
assert settings["usb_serial_device"] == "/dev/serial|adapter"
PY

# --- WLED discovery ------------------------------------------------------
[[ "$(config_wled_host "$config")" == "host&part%name" ]] ||
	fail "config_wled_host did not read the stored address"
[[ -z "$(config_wled_host "$TEST_ROOT/absent.conf")" ]] ||
	fail "config_wled_host read a missing file"

# A fake WLED answers /json/info like the real firmware does.
python3 - "$TEST_ROOT/port" <<'PY' &
import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/json/info":
            self.send_error(404)
            return
        body = json.dumps({
            "ver": "0.14.0",
            "leds": {"count": 30},
            "udpport": 21324,
            "wifi": {"signal": 80},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


server = HTTPServer(("127.0.0.1", 0), Handler)
with open(sys.argv[1], "w", encoding="utf-8") as handle:
    handle.write(str(server.server_address[1]))
server.serve_forever()
PY
SERVER_PID=$!

for _ in $(seq 1 100); do
	[[ -s "$TEST_ROOT/port" ]] && break
	sleep 0.05
done
WLED_PORT_TEST="$(cat "$TEST_ROOT/port" 2>/dev/null || true)"
[[ -n "$WLED_PORT_TEST" ]] || fail "fake WLED server did not start"
FAKE="127.0.0.1:$WLED_PORT_TEST"

[[ "$(wled_probe_hosts "$FAKE")" == "$FAKE" ]] ||
	fail "wled_probe_hosts rejected a valid WLED device"
[[ -z "$(wled_probe_hosts 127.0.0.1:1)" ]] ||
	fail "wled_probe_hosts accepted an unreachable host"
[[ -z "$(wled_probe_hosts)" ]] ||
	fail "wled_probe_hosts should print nothing without arguments"

saved_config="$TEST_ROOT/saved.conf"
write_bridge_config "$saved_config" wled "$FAKE" 21324 17 \
	/dev/ttyACM0 115200 adalight
[[ "$(discover_wled_hosts "$saved_config")" == "$FAKE" ]] ||
	fail "discover_wled_hosts did not reuse the working saved address"
[[ -z "$(discover_wled_hosts "$TEST_ROOT/absent.conf")" ]] ||
	fail "discover_wled_hosts invented a device"

# --- audio session detection ----------------------------------------------
audio_config="$TEST_ROOT/audio.conf"
write_bridge_config "$audio_config" wled "$FAKE" 21324 17 \
	/dev/ttyACM0 115200 adalight
grep -qi '^audio_user' "$audio_config" &&
	fail "write_bridge_config still writes audio_user"

[[ "$(WLED_LOCAL_ADDRESS=10.1.2.3 wled_subnet_candidates | wc -l)" == "253" ]] ||
	fail "wled_subnet_candidates did not cover the local /24"
if WLED_LOCAL_ADDRESS=10.1.2.3 wled_subnet_candidates | grep -qxF "10.1.2.3"; then
	fail "wled_subnet_candidates probed its own address"
fi
[[ -z "$(WLED_LOCAL_ADDRESS=not-an-ip wled_subnet_candidates)" ]] ||
	fail "wled_subnet_candidates accepted a non-address"

# --- config_setting is the source of reinstall defaults -------------------
setting_conf="$TEST_ROOT/setting.conf"
cat > "$setting_conf" <<'EOF'
[steamos-wled]
output_mode = usb
wled_host = 10.0.0.7
num_leds = 64
usb_serial_device = /dev/ttyUSB0
usb_serial_baud = 921600
usb_serial_protocol = json
EOF
[[ "$(config_setting "$setting_conf" num_leds)" == "64" ]] ||
	fail "config_setting did not read num_leds"
[[ "$(config_setting "$setting_conf" usb_serial_protocol)" == "json" ]] ||
	fail "config_setting did not read the serial protocol"
[[ "$(config_wled_host "$setting_conf")" == "10.0.0.7" ]] ||
	fail "config_wled_host regressed"
[[ -z "$(config_setting "$setting_conf" no_such_key)" ]] ||
	fail "config_setting invented a value"
[[ -z "$(config_setting "$TEST_ROOT/missing.conf" num_leds)" ]] ||
	fail "config_setting read a missing file"

gbk_setting="$TEST_ROOT/setting-gbk.conf"
python3 - "$gbk_setting" <<'PY'
import sys

open(sys.argv[1], "wb").write(
    "[steamos-wled]\n# 中文注释\nnum_leds = 48\n".encode("gb18030"))
PY
[[ "$(config_setting "$gbk_setting" num_leds)" == "48" ]] ||
	fail "config_setting failed on a GBK config"

# --- reinstall inherits every unset value --------------------------------
OUTPUT_MODE="wled"
NUM_LEDS="17"
USB_DEVICE="/dev/ttyACM0"
inherit_setting "$setting_conf" OUTPUT_MODE output_mode 0
inherit_setting "$setting_conf" NUM_LEDS num_leds 0
inherit_setting "$setting_conf" USB_DEVICE usb_serial_device 0
[[ "$OUTPUT_MODE" == "usb" ]] || fail "output mode was not inherited"
[[ "$NUM_LEDS" == "64" ]] || fail "LED count was not inherited"
[[ "$USB_DEVICE" == "/dev/ttyUSB0" ]] || fail "USB device was not inherited"

# An explicit command-line value must win over the file.
NUM_LEDS="17"
inherit_setting "$setting_conf" NUM_LEDS num_leds 1
[[ "$NUM_LEDS" == "17" ]] || fail "explicit --num-leds was overridden"

# A fresh install (no config) keeps the built-in defaults.
NUM_LEDS="17"
inherit_setting "$TEST_ROOT/missing.conf" NUM_LEDS num_leds 0
[[ "$NUM_LEDS" == "17" ]] || fail "missing config changed the default"

# --- autostart state is read back on reinstall ---------------------------
autostart_entry="$TEST_ROOT/steam-steamos-wled.desktop"
cat > "$autostart_entry" <<'EOF'
[Desktop Entry]
Type=Application
Exec=/usr/local/bin/steam-steamos-wled
X-SteamOS-WLED-Managed=true
EOF
autostart_entry_managed "$autostart_entry" ||
	fail "a managed autostart entry was not recognised"

cat > "$autostart_entry" <<'EOF'
[Desktop Entry]
Type=Application
Exec=/usr/bin/steam %U
EOF
if autostart_entry_managed "$autostart_entry"; then
	fail "an unrelated Steam entry was treated as managed"
fi
if autostart_entry_managed "$TEST_ROOT/absent.desktop"; then
	fail "a missing autostart file was treated as managed"
fi

# --- reinstalling keeps settings only the manager changes -----------------
kept_config="$TEST_ROOT/kept.conf"
cat > "$kept_config" <<'EOF'
[steamos-wled]
output_mode = usb
wled_host = old
audio_overlay = true
overlay_mode = blend
overlay_blend = 0.4
EOF
write_bridge_config "$kept_config" wled 10.0.0.5 21324 17 \
	/dev/ttyACM0 115200 adalight
PYTHONPATH="$ROOT/bridge" python3 - "$kept_config" <<'PY'
import sys

from steamos_wled_bridge import load_config

settings = load_config(sys.argv[1])
# Command-line values still win...
assert settings["output_mode"] == "wled", settings["output_mode"]
assert settings["wled_host"] == "10.0.0.5", settings["wled_host"]
# ...but overlay settings the installer knows nothing about survive.
assert settings["overlay"]["audio_overlay"] == "true", settings["overlay"]
assert settings["overlay"]["overlay_mode"] == "blend", settings["overlay"]
assert settings["overlay"]["overlay_blend"] == "0.4", settings["overlay"]
PY

# A config written by Windows (GBK) must not break the merge.
gbk_config="$TEST_ROOT/gbk.conf"
python3 - "$gbk_config" <<'PY'
import sys

text = "[steamos-wled]\n# 中文注释\naudio_overlay = true\n"
open(sys.argv[1], "wb").write(text.encode("gb18030"))
PY
write_bridge_config "$gbk_config" wled 10.0.0.6 21324 17 \
	/dev/ttyACM0 115200 adalight
[[ "$(config_wled_host "$gbk_config")" == "10.0.0.6" ]] ||
	fail "GBK config merge lost the host"

# --- Interactive prompt contract -----------------------------------------
# The installer captures prompt_wled_host with $(...). Only the address
# may reach stdout; a progress line would be folded into the value and
# rejected as "Invalid --wled host: whitespace ...".
prompt_config="$TEST_ROOT/absent.conf"

discover_wled_hosts() { printf '192.168.1.42\n'; }
prompt_result="$(printf '\n' | prompt_wled_host "$prompt_config" 2>/dev/null)"
[[ "$prompt_result" == "192.168.1.42" ]] ||
	fail "prompt_wled_host polluted stdout: $(printf '%q' "$prompt_result")"
[[ "$(printf '\n' | prompt_wled_host "$prompt_config" 2>/dev/null | wc -l)" == "1" ]] ||
	fail "prompt_wled_host wrote more than one stdout line"
validate_installer_settings wled "$prompt_result" 21324 17 \
	/dev/ttyACM0 115200 adalight ||
	fail "captured prompt value failed host validation"

discover_wled_hosts() { return 0; }
[[ "$(printf '10.0.0.7\n' | prompt_wled_host "$prompt_config" 2>/dev/null)" == "10.0.0.7" ]] ||
	fail "prompt_wled_host manual entry failed"

discover_wled_hosts() { printf '10.0.0.1\n10.0.0.2\n'; }
[[ "$(printf '2\n' | prompt_wled_host "$prompt_config" 2>/dev/null)" == "10.0.0.2" ]] ||
	fail "prompt_wled_host selection failed"

discover_wled_hosts() { printf '10.0.0.9\n'; }
[[ "$(printf 'n\n10.0.0.8\n' | prompt_wled_host "$prompt_config" 2>/dev/null)" == "10.0.0.8" ]] ||
	fail "prompt_wled_host rejection path failed"

echo "Installer settings tests passed."
