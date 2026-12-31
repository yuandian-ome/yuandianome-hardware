import unittest
from pathlib import Path
import json
import shutil
import threading
from unittest.mock import patch
import uuid
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer

from yuandianome.wifi_provision import (
    PortalHandler,
    WifiProvisioner,
    make_ap_credentials,
    make_hostapd_config,
    make_wpa_supplicant_config,
    parse_iw_scan,
    parse_wpa_status,
    psk_hex,
    validate_network_credentials,
)

_TEST_TMP = Path(__file__).resolve().parent.parent / ".test_tmp"
_TEST_TMP.mkdir(exist_ok=True)


class DummyProc:
    def poll(self):
        return None

    def terminate(self):
        pass

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


class WifiCredentialTests(unittest.TestCase):
    def test_ieee_80211_test_vector(self):
        # Classic 802.11i test vector: SSID "IEEE", passphrase "password".
        self.assertEqual(
            psk_hex("IEEE", "password"),
            "f42c6fc52df0ebef9ebb4b90b38a5f902e83fe1b135a70e23aed762e9710a12e",
        )

    def test_config_is_hex_encoded_and_has_no_plaintext_password(self):
        conf = make_wpa_supplicant_config("家里 WiFi", "password", hidden=True)
        self.assertIn("ssid=" + "家里 WiFi".encode("utf-8").hex(), conf)
        self.assertIn("key_mgmt=WPA-PSK", conf)
        self.assertNotIn("password", conf)
        self.assertIn("scan_ssid=1", conf)

    def test_validation_limits(self):
        validate_network_credentials("ok", "12345678")
        validate_network_credentials("ok", "")  # open network
        with self.assertRaises(ValueError):
            validate_network_credentials("", "12345678")
        with self.assertRaises(ValueError):
            validate_network_credentials("x" * 33, "12345678")
        with self.assertRaises(ValueError):
            validate_network_credentials("ok", "short")
        with self.assertRaises(ValueError):
            validate_network_credentials("ok", "密码12345678")


class WifiConfigTests(unittest.TestCase):
    def test_ap_credentials_default(self):
        ssid, password = make_ap_credentials("54:01:4a:ef:bf:b0")
        self.assertEqual(ssid, "YuanDianOme-BFB0")
        self.assertEqual(password, "")

    def test_hostapd_config_is_open_ap(self):
        conf = make_hostapd_config("wlan0", "YuanDianOme-BFB0", "")
        self.assertIn("interface=wlan0", conf)
        self.assertIn("ssid=YuanDianOme-BFB0", conf)
        self.assertIn("auth_algs=1", conf)
        self.assertNotIn("wpa=", conf)
        self.assertNotIn("wpa_passphrase", conf)
        self.assertIn("channel=6", conf)

    def test_hostapd_config_supports_wpa_when_password_set(self):
        conf = make_hostapd_config("wlan0", "YuanDianOme-TEST", "12345678")
        self.assertIn("wpa=2", conf)
        self.assertIn("wpa_key_mgmt=WPA-PSK", conf)
        self.assertIn("wpa_passphrase=12345678", conf)

    def test_scan_parser_ignores_hidden_and_keeps_strongest(self):
        sample = "\n".join([
            "BSS aa:aa:aa:aa:aa:aa(on wlan0)",
            "    freq: 2437",
            "    signal: -60.00 dBm",
            "    SSID: Home",
            "BSS bb:bb:bb:bb:bb:bb(on wlan0)",
            "    freq: 2437",
            "    signal: -35.00 dBm",
            "    SSID: Home",
            "BSS cc:cc:cc:cc:cc:cc(on wlan0)",
            "    freq: 5180",
            "    signal: -20.00 dBm",
            "    SSID: Home5G",
            "BSS dd:dd:dd:dd:dd:dd(on wlan0)",
            "    freq: 2412",
            "    signal: -30.00 dBm",
            "    SSID: ",
        ])
        nets = parse_iw_scan(sample)
        self.assertEqual(nets, [{"ssid": "Home", "signal_dbm": -35.0, "channel": 6}])

    def test_parse_wpa_status(self):
        st = parse_wpa_status("wpa_state=COMPLETED\nssid=Home\nip_address=192.168.1.2\n")
        self.assertEqual(st["wpa_state"], "COMPLETED")
        self.assertEqual(st["ssid"], "Home")


class DummyPortalManager:
    gateway = "192.168.4.1"
    scan_results = [{"ssid": "Home", "signal_dbm": -40.0, "channel": 1}]

    def __init__(self):
        self.requests = []

    def public_status(self):
        return {"mode": "ap", "state": "waiting", "ap_ssid": "YuanDianOme-BFB0"}

    def queue_credentials(self, ssid, password, hidden):
        self.requests.append((ssid, password, hidden))


class PortalCaptiveProbeTests(unittest.TestCase):
    """Auto captive-portal redirects are disabled; manual portal remains available."""

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), PortalHandler)
        cls.server.portal_manager = DummyPortalManager()
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)

    def setUp(self):
        self.server.portal_manager.requests.clear()

    def request(self, path, host):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            conn.request("GET", path, headers={"Host": host})
            res = conn.getresponse()
            body = res.read()
            location = res.getheader("Location")
            return res.status, body, location
        finally:
            conn.close()

    def post_json(self, path, payload):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            body = json.dumps(payload).encode("utf-8")
            conn.request("POST", path, body=body, headers={
                "Host": "192.168.4.1",
                "Content-Type": "application/json",
                "Content-Length": str(len(body)),
            })
            res = conn.getresponse()
            return res.status, json.loads(res.read().decode("utf-8"))
        finally:
            conn.close()

    def test_apple_probe_returns_success_without_redirect(self):
        for path, host in (
            ("/hotspot-detect.html", "captive.apple.com"),
            ("/library/test/success.html", "www.apple.com"),
        ):
            status, body, location = self.request(path, host)
            self.assertEqual(status, 200)
            self.assertIn(b"Success", body)
            self.assertIsNone(location)
            self.assertNotIn("连接家里的 WiFi".encode("utf-8"), body)

    def test_android_probe_returns_204_without_redirect(self):
        for path in ("/generate_204", "/gen_204"):
            status, body, location = self.request(path, "connectivitycheck.gstatic.com")
            self.assertEqual(status, 204)
            self.assertEqual(body, b"")
            self.assertIsNone(location)

    def test_windows_probe_returns_expected_text(self):
        status, body, location = self.request("/connecttest.txt", "www.msftconnecttest.com")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"Microsoft Connect Test")
        self.assertIsNone(location)
        status, body, location = self.request("/ncsi.txt", "www.msftncsi.com")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"Microsoft NCSI")
        self.assertIsNone(location)

    def test_foreign_host_root_is_not_portal(self):
        status, body, location = self.request("/", "captive.apple.com")
        self.assertEqual(status, 200)
        self.assertIn(b"Success", body)
        self.assertIsNone(location)
        self.assertNotIn("连接家里的 WiFi".encode("utf-8"), body)

    def test_manual_portal_still_served_at_gateway_host(self):
        for host in ("192.168.4.1", "192.168.4.1:80"):
            status, body, location = self.request("/", host)
            self.assertEqual(status, 200)
            self.assertIn("连接家里的 WiFi".encode("utf-8"), body)
            self.assertIsNone(location)
        status, body, location = self.request("/api/status", "192.168.4.1")
        self.assertEqual(status, 200)
        self.assertIn(b'"mode": "ap"', body)
        self.assertIsNone(location)

    def test_new_wifi_api_returns_serial_and_queues(self):
        with patch("yuandianome.wifi_provision.read_board_serial", return_value="0123456789abcdef"):
            status, body = self.post_json("/api/wifi", {
                "ssid": "Home", "password": "12345678", "sn": "YuanDianOme-BFB0",
            })
        self.assertEqual(status, 200)
        self.assertEqual(body["code"], 0)
        self.assertEqual(body["data"]["sn"], "0123456789abcdef")
        self.assertEqual(self.server.portal_manager.requests, [("Home", "12345678", False)])

    def test_new_wifi_api_rejects_invalid_credentials(self):
        status, body = self.post_json("/api/wifi", {
            "ssid": "Home", "password": "short", "sn": "YuanDianOme-BFB0",
        })
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], 400)
        self.assertTrue(body.get("msg"))
        self.assertEqual(self.server.portal_manager.requests, [])

    def test_legacy_connect_api_still_works(self):
        status, body = self.post_json("/api/connect", {
            "ssid": "Home", "password": "12345678", "hidden": False,
        })
        self.assertEqual(status, 202)
        self.assertTrue(body.get("ok"))
        self.assertEqual(self.server.portal_manager.requests, [("Home", "12345678", False)])


class StationConnectFlowTests(unittest.TestCase):
    def test_station_connect_success_after_association_and_dhcp(self):
        d = _TEST_TMP / ("wifi_case_" + uuid.uuid4().hex)
        d.mkdir()
        try:
            conf = d / "candidate.conf"
            conf.write_text(make_wpa_supplicant_config("Home", "password"), encoding="utf-8")
            prov = WifiProvisioner(wifi_dir=d, status_path=d / "status.json")
            prov.stop_event = threading.Event()
            proc = DummyProc()
            with patch.object(prov, "_prepare_managed"), \
                    patch.object(prov, "_wpa_status",
                                 return_value={"wpa_state": "COMPLETED", "ssid": "Home"}), \
                    patch.object(prov, "_ipv4_address", return_value="192.168.20.9"), \
                    patch("yuandianome.wifi_provision.subprocess.Popen", return_value=proc):
                self.assertTrue(prov._station_connect(conf))
            self.assertIs(prov.wpa_proc, proc)
            self.assertIs(prov.udhcpc_proc, proc)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class DnsWatchdogTests(unittest.TestCase):
    def _provisioner(self, d):
        prov = WifiProvisioner(wifi_dir=d, status_path=d / "status.json")
        prov.stop_event = threading.Event()
        return prov

    def test_restores_nameservers_after_udhcpc_strips_them(self):
        d = _TEST_TMP / ("dns_case_" + uuid.uuid4().hex)
        d.mkdir()
        resolv = d / "resolv.conf"
        try:
            prov = self._provisioner(d)
            prov._dns_servers = ["192.168.5.1"]
            resolv.write_text("", encoding="utf-8")
            with patch("yuandianome.wifi_provision.RESOLV_CONF", resolv):
                prov._ensure_resolv_conf()
            self.assertEqual(resolv.read_text(encoding="utf-8"),
                             "nameserver 192.168.5.1\n")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_keeps_existing_nameservers(self):
        d = _TEST_TMP / ("dns_case_" + uuid.uuid4().hex)
        d.mkdir()
        resolv = d / "resolv.conf"
        try:
            prov = self._provisioner(d)
            prov._dns_servers = ["192.168.5.1"]
            resolv.write_text("nameserver 10.0.0.1 # wlan0\n", encoding="utf-8")
            with patch("yuandianome.wifi_provision.RESOLV_CONF", resolv):
                prov._ensure_resolv_conf()
            self.assertEqual(resolv.read_text(encoding="utf-8"),
                             "nameserver 10.0.0.1 # wlan0\n")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_does_not_invent_nameservers_without_a_lease(self):
        d = _TEST_TMP / ("dns_case_" + uuid.uuid4().hex)
        d.mkdir()
        resolv = d / "resolv.conf"
        try:
            prov = self._provisioner(d)
            resolv.write_text("", encoding="utf-8")
            with patch("yuandianome.wifi_provision.RESOLV_CONF", resolv):
                prov._ensure_resolv_conf()
            self.assertEqual(resolv.read_text(encoding="utf-8"), "")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_station_connect_captures_dhcp_nameservers(self):
        d = _TEST_TMP / ("dns_case_" + uuid.uuid4().hex)
        d.mkdir()
        try:
            conf = d / "candidate.conf"
            conf.write_text(make_wpa_supplicant_config("Home", "password"), encoding="utf-8")
            prov = self._provisioner(d)
            proc = DummyProc()
            with patch.object(prov, "_prepare_managed"), \
                    patch.object(prov, "_wpa_status",
                                 return_value={"wpa_state": "COMPLETED", "ssid": "Home"}), \
                    patch.object(prov, "_ipv4_address", return_value="192.168.20.9"), \
                    patch.object(prov, "_read_nameservers", return_value=["192.168.5.1"]), \
                    patch("yuandianome.wifi_provision.subprocess.Popen", return_value=proc):
                self.assertTrue(prov._station_connect(conf))
            self.assertEqual(prov._dns_servers, ["192.168.5.1"])
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_read_nameservers_ignores_malformed_duplicate_prefix(self):
        d = _TEST_TMP / ("dns_case_" + uuid.uuid4().hex)
        d.mkdir()
        resolv = d / "resolv.conf"
        try:
            prov = self._provisioner(d)
            resolv.write_text(
                "nameserver nameserver 192.168.5.1 # wlan0\n"
                "nameserver 223.5.5.5\n",
                encoding="utf-8")
            with patch("yuandianome.wifi_provision.RESOLV_CONF", resolv):
                self.assertEqual(prov._read_nameservers(), ["223.5.5.5"])
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_ensure_resolv_conf_repairs_malformed_file(self):
        d = _TEST_TMP / ("dns_case_" + uuid.uuid4().hex)
        d.mkdir()
        resolv = d / "resolv.conf"
        try:
            prov = self._provisioner(d)
            prov._dns_servers = ["192.168.5.1"]
            resolv.write_text("nameserver nameserver 192.168.5.1 # wlan0\n", encoding="utf-8")
            with patch("yuandianome.wifi_provision.RESOLV_CONF", resolv):
                prov._ensure_resolv_conf()
            self.assertEqual(resolv.read_text(encoding="utf-8"),
                             "nameserver 192.168.5.1\n")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_ensure_resolv_conf_accepts_legacy_full_line_cache(self):
        d = _TEST_TMP / ("dns_case_" + uuid.uuid4().hex)
        d.mkdir()
        resolv = d / "resolv.conf"
        try:
            prov = self._provisioner(d)
            prov._dns_servers = ["nameserver 192.168.5.1 # wlan0"]
            resolv.write_text("", encoding="utf-8")
            with patch("yuandianome.wifi_provision.RESOLV_CONF", resolv):
                prov._ensure_resolv_conf()
            self.assertEqual(resolv.read_text(encoding="utf-8"),
                             "nameserver 192.168.5.1\n")
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
