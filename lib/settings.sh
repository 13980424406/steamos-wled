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

# True when a desktop entry launches Steam through the compatibility
# launcher (i.e. this project owns that autostart).
autostart_entry_managed() {
	local file="$1"
	[[ -f "$file" ]] &&
		grep -Eq '^Exec=/usr/local/bin/steam-steamos-wled([[:space:]]|$)' "$file"
}

# Set a shell variable from an existing config file unless the command
# line already provided it. Usage: inherit_setting FILE VAR KEY EXPLICIT
inherit_setting() {
	local config="$1" variable="$2" key="$3" explicit="${4:-0}" saved
	[[ "$explicit" == "1" ]] && return 0
	saved="$(config_setting "$config" "$key" 2>/dev/null || true)"
	[[ -n "$saved" ]] || return 0
	printf -v "$variable" '%s' "$saved"
}

write_bridge_config() {
	local path="$1" output_mode="$2" host="$3" port="$4" led_count="$5"
	local device="$6" baud="$7" protocol="$8"
	python3 - "$BRIDGE_CONFIG_TEMPLATE" "$path" "$output_mode" "$host" \
		"$port" "$led_count" "$device" "$baud" "$protocol" <<'PY'
import configparser
import os
import sys


def read_tolerant(path):
    """Decode a config file saved on any platform (UTF-16, GBK, UTF-8)."""
    raw = open(path, "rb").read()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            pass
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


template, target, *values = sys.argv[1:]
config = configparser.ConfigParser(interpolation=None)
with open(template, encoding="utf-8") as source:
    config.read_file(source)
# Reinstalling over an existing config keeps its extra keys instead of
# resetting everything to the template; the values passed below still
# win for the settings being applied.
if os.path.exists(target):
    config.read_string(read_tolerant(target), source=target)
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

# ---------------------------------------------------------------------------
# WLED discovery
#
# The order is deliberate: a host that already works stays first, then
# mDNS results, and only then a bounded scan of the local /24. Nothing is
# trusted without an HTTP probe of /json/info, so a stale config entry or
# an unrelated web server on port 80 is never accepted as a WLED device.
# ---------------------------------------------------------------------------
WLED_PROBE_TIMEOUT=0.8
WLED_PROBE_WORKERS=64

config_wled_host() {
	local path="$1"
	config_setting "$path" wled_host
}

# Print one value from an existing bridge config, or nothing.
# Tolerates a file saved on another OS (UTF-16 BOM, GBK code page).
config_setting() {
	local path="$1" key="$2"
	[[ -f "$path" ]] || return 0
	python3 - "$path" "$key" <<'PY'
import configparser
import sys

path, key = sys.argv[1], sys.argv[2]
parser = configparser.ConfigParser(interpolation=None)
try:
    raw = open(path, "rb").read()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("gb18030", "replace")
    parser.read_string(text)
    value = parser.get("steamos-wled", key).strip()
except (OSError, configparser.Error):
    raise SystemExit(0)
print(value)
PY
}

wled_local_address() {
	if [[ -n "${WLED_LOCAL_ADDRESS:-}" ]]; then
		printf '%s\n' "$WLED_LOCAL_ADDRESS"
		return 0
	fi
	command -v ip >/dev/null 2>&1 || return 1
	ip -4 route get 1.1.1.1 2>/dev/null |
		awk '{ for (i = 1; i <= NF; i++) if ($i == "src") { print $(i + 1); exit } }'
}

wled_mdns_candidates() {
	local line name address txt
	local -a browse=(avahi-browse -rpt _http._tcp)
	command -v avahi-browse >/dev/null 2>&1 || return 0
	if command -v timeout >/dev/null 2>&1; then
		browse=(timeout 6 "${browse[@]}")
	fi
	while IFS= read -r line; do
		[[ "$line" == "=;"* ]] || continue
		# =;iface;proto;name;type;domain;hostname;address;port;txt
		IFS=';' read -r -a fields <<< "$line"
		((${#fields[@]} >= 8)) || continue
		name="${fields[3]}"
		address="${fields[7]}"
		txt="${fields[8]:-}"
		[[ "$address" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || continue
		if [[ "${name,,}" == *wled* || "${txt,,}" == *wled* ]]; then
			printf '%s\n' "$address"
		fi
	done < <("${browse[@]}" 2>/dev/null || true)
}

wled_subnet_candidates() {
	local address base index
	address="$(wled_local_address)" || return 0
	[[ "$address" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || return 0
	base="${address%.*}"
	for index in $(seq 1 254); do
		[[ "$base.$index" == "$address" ]] && continue
		printf '%s\n' "$base.$index"
	done
}

wled_probe_hosts() {
	(($# > 0)) || return 0
	STEAMOS_WLED_PROBE_TIMEOUT="$WLED_PROBE_TIMEOUT" \
		STEAMOS_WLED_PROBE_WORKERS="$WLED_PROBE_WORKERS" \
		python3 - "$@" <<'PY'
import json
import os
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor

timeout = float(os.environ.get("STEAMOS_WLED_PROBE_TIMEOUT", "0.8"))
workers = int(os.environ.get("STEAMOS_WLED_PROBE_WORKERS", "64"))


def probe(host):
    try:
        with urllib.request.urlopen(
                "http://%s/json/info" % host, timeout=timeout) as response:
            if response.status != 200:
                return False
            payload = response.read(8192)
    except Exception:
        return False
    try:
        info = json.loads(payload.decode("utf-8", "replace"))
    except ValueError:
        return False
    if not isinstance(info, dict) or "ver" not in info:
        return False
    # WLED exposes these alongside "ver"; a generic web server on port
    # 80 would not have them.
    return any(key in info for key in ("leds", "udpport", "wifi"))


hosts = []
seen = set()
for argument in sys.argv[1:]:
    host = argument.strip()
    if host and host not in seen:
        seen.add(host)
        hosts.append(host)
if not hosts:
    raise SystemExit(0)

with ThreadPoolExecutor(max_workers=min(workers, len(hosts))) as pool:
    results = list(pool.map(probe, hosts))

for host, found in zip(hosts, results):
    if found:
        print(host)
PY
}

# Ask the user for a WLED address, offering validated discoveries first.
#
# Only the chosen address may go to stdout: the installer captures this
# with $(...), so any progress line printed to stdout would end up inside
# the host value and be rejected by the whitespace validation.
prompt_wled_host() {
	local config_path="${1:-}" default_host answer index
	local -a found=()
	default_host="$(config_wled_host "$config_path" 2>/dev/null || true)"
	[[ -n "$default_host" ]] || default_host="${WLED_HOST:-}"

	echo "Searching for a WLED device on the network..." >&2
	while IFS= read -r answer; do
		[[ -n "$answer" ]] && found+=("$answer")
	done < <(discover_wled_hosts "$config_path" --subnet)

	if ((${#found[@]} == 1)); then
		echo "Found WLED device: ${found[0]}" >&2
		read -rp "Use it? [Y/n]: " answer
		if [[ ! "${answer,,}" =~ ^(n|no)$ ]]; then
			printf '%s\n' "${found[0]}"
			return 0
		fi
	elif ((${#found[@]} > 1)); then
		echo "Found WLED devices:" >&2
		for index in "${!found[@]}"; do
			printf '  %d) %s\n' "$((index + 1))" "${found[index]}" >&2
		done
		read -rp "Select one (1-${#found[@]}), or press Enter for manual entry: " answer
		if [[ "$answer" =~ ^[0-9]+$ ]] &&
			((10#$answer >= 1 && 10#$answer <= ${#found[@]})); then
			printf '%s\n' "${found[$((10#$answer - 1))]}"
			return 0
		fi
	else
		echo "No WLED device answered; enter its address manually." >&2
	fi

	read -rp "WLED IP address [$default_host]: " answer
	printf '%s\n' "${answer:-$default_host}"
}

# Print validated WLED hosts, best candidate first.
#   discover_wled_hosts <existing-config-path> [--subnet]
discover_wled_hosts() {
	local config_path="${1:-}" scan_subnet=0
	local host saved found=0
	local -a ordered=()
	[[ "${2:-}" == "--subnet" ]] && scan_subnet=1

	if [[ -n "$config_path" ]]; then
		saved="$(config_wled_host "$config_path")"
		[[ -n "$saved" ]] && ordered+=("$saved")
	fi
	while IFS= read -r host; do
		[[ -n "$host" ]] || continue
		local duplicate=0 existing
		if ((${#ordered[@]} > 0)); then
			for existing in "${ordered[@]}"; do
				[[ "$existing" == "$host" ]] && { duplicate=1; break; }
			done
		fi
		((duplicate)) || ordered+=("$host")
	done < <(wled_mdns_candidates)

	if ((${#ordered[@]} > 0)); then
		while IFS= read -r host; do
			printf '%s\n' "$host"
			found=1
		done < <(wled_probe_hosts "${ordered[@]}")
		if ((found)); then
			return 0
		fi
	fi

	((scan_subnet)) || return 0
	local -a subnet=()
	while IFS= read -r host; do
		[[ -n "$host" ]] && subnet+=("$host")
	done < <(wled_subnet_candidates)
	((${#subnet[@]} > 0)) || return 0
	wled_probe_hosts "${subnet[@]}"
}
