#!/usr/bin/env bash

SETTINGS_LIB_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BRIDGE_CONFIG_TEMPLATE="${SETTINGS_LIB_DIR%/lib}/bridge/steamos-wled.conf"

settings_uint_in_range() {
	local value="$1" min="$2" max="$3" number
	[[ "$value" =~ ^[0-9]+$ ]] || return 1
	while [[ "${#value}" -gt 1 && "${value:0:1}" == "0" ]]; do
		value="${value:1}"
	done
	[[ "${#value}" -le "${#max}" ]] || return 1
	number=$((10#$value))
	((number >= min && number <= max))
}

validate_installer_settings() {
	local output_mode="$1" host="$2" port="$3" led_count="$4"
	local device="$5" baud="$6" protocol="$7"

	case "$output_mode" in
		wled|usb|both) ;;
		*) echo "Invalid --output-mode: $output_mode" >&2; return 1 ;;
	esac
	if [[ "$output_mode" != "usb" && -z "$host" ]]; then
		echo "--wled is required for output mode '$output_mode'" >&2
		return 1
	fi
	if [[ "$host" =~ [[:space:][:cntrl:]] ]]; then
		echo "Invalid --wled host: whitespace and control characters are not allowed." >&2
		return 1
	fi
	if ! settings_uint_in_range "$port" 1 65535; then
		echo "Invalid --port: expected an integer from 1 to 65535." >&2
		return 1
	fi
	if ! settings_uint_in_range "$led_count" 1 256; then
		echo "Invalid --num-leds: expected an integer from 1 to 256." >&2
		return 1
	fi
	if [[ "$device" != /* || "$device" =~ [[:cntrl:]] ]]; then
		echo "Invalid --usb-device: expected an absolute path without control characters." >&2
		return 1
	fi
	case "$baud" in
		115200|230400|460800|500000|576000|921600|1000000|1500000) ;;
		*) echo "Invalid --usb-baud: unsupported baud rate." >&2; return 1 ;;
	esac
	case "$protocol" in
		adalight|json) ;;
		*) echo "Invalid --usb-protocol: expected adalight or json." >&2; return 1 ;;
	esac
}

write_bridge_config() {
	local path="$1" output_mode="$2" host="$3" port="$4" led_count="$5"
	local device="$6" baud="$7" protocol="$8"
	python3 - "$BRIDGE_CONFIG_TEMPLATE" "$path" "$output_mode" "$host" \
		"$port" "$led_count" "$device" "$baud" "$protocol" <<'PY'
import configparser
import sys

template, target, *values = sys.argv[1:]
config = configparser.ConfigParser(interpolation=None)
with open(template, encoding="utf-8") as source:
    config.read_file(source)
keys = (
    "output_mode",
    "wled_host",
    "wled_port",
    "num_leds",
    "usb_serial_device",
    "usb_serial_baud",
    "usb_serial_protocol",
)
for key, value in zip(keys, values):
    config.set("steamos-wled", key, value)
with open(target, "w", encoding="utf-8") as destination:
    config.write(destination)
PY
}
