#!/usr/bin/env python3
"""Tests for unprivileged WLED discovery in the desktop manager."""

import json
import unittest
from types import SimpleNamespace

from manager import discovery


class FakeResponse(object):
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status = status

    def read(self, _size=None):
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def fake_opener(payload, status=200):
    def opener(url, timeout=None):
        return FakeResponse(payload, status)
    return opener


def fake_runner(stdout, returncode=0):
    def runner(command, **kwargs):
        return SimpleNamespace(stdout=stdout, stderr="", returncode=returncode)
    return runner


class ProbeTests(unittest.TestCase):
    def test_accepts_wled_info_payload(self):
        payload = json.dumps({"ver": "0.14.0", "leds": {"count": 30}}).encode()
        self.assertTrue(discovery.probe_wled(
            "192.168.1.42", opener=fake_opener(payload)))

    def test_rejects_generic_web_page(self):
        self.assertFalse(discovery.probe_wled(
            "192.168.1.42", opener=fake_opener(b"<html>router</html>")))

    def test_rejects_non_wled_json(self):
        payload = json.dumps({"status": "ok"}).encode()
        self.assertFalse(discovery.probe_wled(
            "192.168.1.42", opener=fake_opener(payload)))

    def test_rejects_error_status_and_exceptions(self):
        payload = json.dumps({"ver": "1"}).encode()
        self.assertFalse(discovery.probe_wled(
            "192.168.1.42", opener=fake_opener(payload, status=500)))

        def broken(url, timeout=None):
            raise OSError("unreachable")

        self.assertFalse(discovery.probe_wled("192.168.1.42", opener=broken))


class CandidateTests(unittest.TestCase):
    def test_local_address_is_parsed_from_the_route(self):
        runner = fake_runner(
            "1.1.1.1 via 192.168.1.1 dev wlan0 src 192.168.1.5 uid 1000")
        self.assertEqual(discovery.local_ipv4(runner), "192.168.1.5")

    def test_local_address_missing_returns_none(self):
        self.assertIsNone(discovery.local_ipv4(fake_runner("")))
        self.assertIsNone(discovery.local_ipv4(
            fake_runner("garbage without an address")))

    def test_subnet_covers_the_rest_of_the_slash_24(self):
        hosts = discovery.subnet_candidates("192.168.1.5")
        self.assertEqual(len(hosts), 253)
        self.assertNotIn("192.168.1.5", hosts)
        self.assertIn("192.168.1.1", hosts)
        self.assertIn("192.168.1.254", hosts)
        self.assertEqual(discovery.subnet_candidates(None), [])

    def test_mdns_keeps_only_wled_entries(self):
        output = "\n".join([
            "+;eth0;IPv4;other;_http._tcp;local",
            '=;eth0;IPv4;WLED-Desk;_http._tcp;local;wled-desk.local;'
            '192.168.1.42;80;"path=/"',
            '=;eth0;IPv4;printer;_http._tcp;local;printer.local;'
            '192.168.1.50;80;"txt=hi"',
        ])
        self.assertEqual(
            discovery.mdns_candidates(fake_runner(output)),
            ["192.168.1.42"],
        )

    def test_mdns_without_avahi_degrades_to_empty(self):
        def exploding(command, **kwargs):
            raise OSError("avahi-browse not found")

        self.assertEqual(discovery.mdns_candidates(exploding), [])


class DiscoverTests(unittest.TestCase):
    def test_saved_host_wins_and_subnet_is_not_scanned(self):
        scanned = []

        def probe(host):
            scanned.append(host)
            return host == "10.0.0.7"

        found = discovery.discover(
            current="10.0.0.7", scan_subnet=True, probe=probe,
            runner=fake_runner(""))
        self.assertEqual(found, ["10.0.0.7"])
        self.assertEqual(scanned, ["10.0.0.7"])

    def test_subnet_scan_runs_when_nothing_else_answers(self):
        def probe(host):
            return host == "10.0.0.9"

        found = discovery.discover(
            current="10.0.0.7", scan_subnet=True, probe=probe,
            runner=fake_runner(
                "1.1.1.1 via 10.0.0.1 dev eth0 src 10.0.0.5 uid 1000"))
        self.assertEqual(found, ["10.0.0.9"])

    def test_subnet_scan_can_be_disabled(self):
        found = discovery.discover(
            current=None, scan_subnet=False, probe=lambda host: True,
            runner=fake_runner(""))
        self.assertEqual(found, [])

    def test_probe_errors_do_not_abort_discovery(self):
        def probe(host):
            if host == "10.0.0.7":
                raise OSError("boom")
            return host == "10.0.0.8"

        found = discovery.discover(
            current="10.0.0.7", scan_subnet=True, probe=probe,
            runner=fake_runner(
                "1.1.1.1 via 10.0.0.1 dev eth0 src 10.0.0.5 uid 1000"))
        self.assertIn("10.0.0.8", found)
        self.assertNotIn("10.0.0.7", found)


if __name__ == "__main__":
    unittest.main()
