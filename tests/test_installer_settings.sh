#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
. "$ROOT/lib/settings.sh"
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf -- "$TEST_ROOT"' EXIT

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

echo "Installer settings tests passed."
