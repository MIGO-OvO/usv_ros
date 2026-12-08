import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"


class BootServiceScriptTests(unittest.TestCase):
    def _bash_path(self, path):
        resolved = Path(path).resolve()
        if resolved.drive:
            drive = resolved.drive.rstrip(":").lower()
            rest = str(resolved)[3:].replace("\\", "/")
            return f"/mnt/{drive}/{rest}"
        return resolved.as_posix()

    def _read_script(self, name):
        path = SCRIPTS_DIR / name
        self.assertTrue(path.exists(), f"missing script: {path}")
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("#!/usr/bin/env bash"), f"{name} must use bash shebang")
        self.assertTrue(
            "set -euo pipefail" in text or "set -Eeuo pipefail" in text,
            f"{name} must enable strict bash error handling",
        )
        return text

    def test_install_script_writes_systemd_unit_with_start_stop_and_user_env(self):
        text = self._read_script("install_boot_service.sh")

        self.assertIn("usv-boot.service", text)
        self.assertIn("ExecStart=", text)
        self.assertIn("usv_boot_start.sh", text)
        self.assertIn("ExecStop=", text)
        self.assertIn("usv_boot_stop.sh", text)
        self.assertIn("USV_RUN_USER=", text)
        self.assertIn("USV_HOTSPOT_SSID=", text)
        self.assertIn("USV_HOTSPOT_PASSWORD=", text)
        self.assertIn("USV_ENABLE_HOTSPOT=", text)
        self.assertIn('INTERNET_IFACE="${INTERNET_IFACE:-wlan0}"', text)
        self.assertIn('INTERNET_BAND="${INTERNET_BAND:-2.4g}"', text)
        self.assertIn('HOTSPOT_IFACE="${HOTSPOT_IFACE:-wlan1}"', text)
        self.assertIn("INTERNET_IFACE=", text)
        self.assertIn("INTERNET_BAND=", text)
        self.assertIn("HOTSPOT_ROUTE_METRIC=", text)
        self.assertIn("HOTSPOT_BAND=", text)
        self.assertIn("HOTSPOT_CHANNEL=", text)
        self.assertIn('USV_BOOT_START_NOW="${USV_BOOT_START_NOW:-false}"', text)
        self.assertIn('USV_KEEP_HOTSPOT_ON_BOOT_ERROR="${USV_KEEP_HOTSPOT_ON_BOOT_ERROR:-true}"', text)
        self.assertIn('USV_STOP_HOTSPOT="${USV_STOP_HOTSPOT:-false}"', text)
        self.assertIn('Environment="USV_KEEP_HOTSPOT_ON_BOOT_ERROR=$USV_KEEP_HOTSPOT_ON_BOOT_ERROR"', text)
        self.assertIn('Environment="USV_STOP_HOTSPOT=$USV_STOP_HOTSPOT"', text)
        self.assertIn("StartLimitIntervalSec=900", text)
        self.assertIn("StartLimitBurst=3", text)
        self.assertIn("TimeoutStartSec=270", text)
        self.assertIn("systemd_major_version", text)
        self.assertIn('systemctl enable "$SERVICE_NAME"', text)
        self.assertIn('systemctl reset-failed "$SERVICE_NAME"', text)
        self.assertIn('systemctl start "$SERVICE_NAME"', text)
        self.assertNotIn("systemctl enable --now", text)

    def test_boot_start_runs_hotspot_then_ros_then_self_check_log(self):
        text = self._read_script("usv_boot_start.sh")

        main_index = text.index("main()")
        hotspot_index = text.index("setup_hotspot.sh", main_index)
        ros_index = text.index("start_usv_all.sh", main_index)
        check_index = text.index("run_self_check", main_index)
        self.assertLess(hotspot_index, ros_index)
        self.assertLess(ros_index, check_index)
        self.assertIn("boot_check.log", text)
        self.assertIn("wait_for_hotspot", text)
        self.assertIn('run_as_usv_user bash "$SCRIPT_DIR/start_usv_all.sh"', text)
        self.assertIn("run_as_usv_user", text)
        self.assertIn("require_command nmcli", text)
        self.assertIn("require_command ip", text)
        self.assertIn('require_command "$MAVLINK_ROUTERD_BIN"', text)

    def test_boot_start_can_skip_hotspot_when_disabled(self):
        text = self._read_script("usv_boot_start.sh")

        self.assertIn('USV_ENABLE_HOTSPOT="${USV_ENABLE_HOTSPOT:-false}"', text)
        self.assertIn("is_hotspot_enabled", text)
        self.assertIn("skip hotspot setup: disabled", text)
        self.assertIn("require_hotspot_self_check", text)
        self.assertIn("hotspot self-check skipped: disabled", text)

    def test_boot_stop_can_skip_hotspot_when_disabled(self):
        text = self._read_script("usv_boot_stop.sh")

        self.assertIn('USV_ENABLE_HOTSPOT="${USV_ENABLE_HOTSPOT:-false}"', text)
        self.assertIn('USV_STOP_HOTSPOT="${USV_STOP_HOTSPOT:-false}"', text)
        self.assertIn("is_hotspot_enabled", text)
        self.assertIn("skip hotspot stop: disabled", text)
        self.assertIn("preserving hotspot on boot stop", text)

    def test_setup_hotspot_does_not_take_default_route(self):
        text = self._read_script("setup_hotspot.sh")

        self.assertIn("HOTSPOT_ROUTE_METRIC", text)
        self.assertIn("ipv4.never-default yes", text)
        self.assertIn("ipv6.never-default yes", text)
        self.assertIn("ipv4.route-metric", text)
        self.assertIn("ipv6.route-metric", text)

    def test_setup_hotspot_prefers_5ghz_with_fixed_channel(self):
        text = self._read_script("setup_hotspot.sh")

        self.assertIn('INTERFACE="${HOTSPOT_IFACE:-wlan1}"', text)
        self.assertIn('INTERNET_IFACE="${INTERNET_IFACE:-wlan0}"', text)
        self.assertIn('INTERNET_BAND="${INTERNET_BAND:-2.4g}"', text)
        self.assertIn('HOTSPOT_BAND="${HOTSPOT_BAND:-5g}"', text)
        self.assertIn("HOTSPOT_CHANNEL=", text)
        self.assertIn("NM_HOTSPOT_BAND", text)
        self.assertIn('802-11-wireless.band "$NM_HOTSPOT_BAND"', text)
        self.assertIn('802-11-wireless.channel "$HOTSPOT_CHANNEL"', text)
        self.assertIn("configure_internet_wifi_band", text)
        self.assertIn("INTERNET_WIFI_RECONNECT", text)
        self.assertIn("HOTSPOT_ALLOW_INTERNET_IFACE", text)
        self.assertIn("default-route-uses-hotspot-interface", text)
        self.assertIn("HOTSPOT_BAND=2.4g HOTSPOT_CHANNEL=6", text)

    def test_boot_start_assigns_internet_wifi_to_24ghz(self):
        text = self._read_script("usv_boot_start.sh")

        self.assertIn('INTERNET_IFACE="${INTERNET_IFACE:-wlan0}"', text)
        self.assertIn('INTERNET_BAND="${INTERNET_BAND:-2.4g}"', text)
        self.assertIn("configure_internet_wifi_band", text)
        self.assertIn("normalize_nm_wifi_band", text)
        self.assertIn('802-11-wireless.band "$nm_band"', text)
        self.assertIn("INTERNET_WIFI_RECONNECT", text)

    def test_status_reports_external_internet_path(self):
        text = self._read_script("status_usv_all.sh")

        self.assertIn("print_internet_status", text)
        self.assertIn("ip route show default", text)
        self.assertIn("get_wifi_iface_band", text)
        self.assertIn("target_band=$INTERNET_BAND", text)
        self.assertIn("internet-band-not-2.4g", text)
        self.assertIn("getent hosts github.com", text)
        self.assertIn("https://github.com/", text)
        self.assertIn("internet:", text)

    def test_status_can_print_quick_access_addresses(self):
        text = self._read_script("status_usv_all.sh")

        self.assertIn("print_access_addresses", text)
        self.assertIn("is_management_iface", text)
        self.assertIn("l4tbr*", text)
        self.assertIn("docker*", text)
        self.assertIn("web_tunnel:", text)
        self.assertIn("ssh:", text)
        self.assertIn("hotspot_web:", text)
        self.assertIn('case "${1:-full}" in', text)

    def test_addr_skips_jetson_usb_and_docker_bridge_addresses(self):
        with tempfile.TemporaryDirectory(dir=REPO_ROOT if os.name == 'nt' else None) as tmp:
            fake_ip = Path(tmp) / "ip"
            fake_ip.write_bytes(
                b"""#!/usr/bin/env bash
set -euo pipefail
if [[ "$*" == "route show default" ]]; then
    echo "default via 192.168.55.100 dev l4tbr0 proto static metric 100"
    exit 0
fi
if [[ "$*" == "-o -4 addr show dev l4tbr0 scope global" ]]; then
    echo "9: l4tbr0    inet 192.168.55.1/24 brd 192.168.55.255 scope global l4tbr0"
    exit 0
fi
if [[ "$*" == "-o -4 addr show dev wlan0 scope global" ]]; then
    echo "3: wlan0    inet 10.33.44.167/24 brd 10.33.44.255 scope global wlan0"
    exit 0
fi
if [[ "$*" == "-o -4 addr show scope global" ]]; then
    echo "9: l4tbr0    inet 192.168.55.1/24 brd 192.168.55.255 scope global l4tbr0"
    echo "5: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0"
    echo "3: wlan0    inet 10.33.44.167/24 brd 10.33.44.255 scope global wlan0"
    exit 0
fi
if [[ "$*" == "-4 addr show wlan0" ]]; then
    exit 1
fi
exit 1
"""
            )
            fake_ip.chmod(fake_ip.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            command = "cd '{}' && export PATH='{}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin' && bash scripts/status_usv_all.sh addr".format(
                self._bash_path(REPO_ROOT),
                self._bash_path(tmp),
            )
            result = subprocess.run(
                ["bash", "-lc", command],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
            )
            result.stdout = result.stdout.decode('utf-8')

        self.assertIn("lan_ip: 10.33.44.167 iface=wlan0", result.stdout)
        self.assertIn("ssh: ssh jetson@10.33.44.167", result.stdout)
        self.assertNotIn("ssh jetson@192.168.55.1", result.stdout)

    def test_status_flags_internet_wifi_band_mismatch(self):
        with tempfile.TemporaryDirectory(dir=REPO_ROOT if os.name == 'nt' else None) as tmp:
            fake_ip = Path(tmp) / "ip"
            fake_ip.write_bytes(
                b"""#!/usr/bin/env bash
set -euo pipefail
if [[ "$*" == "route show default" ]]; then
    echo "default via 10.33.44.1 dev wlan0 proto dhcp metric 600"
    exit 0
fi
if [[ "$*" == "link show wlan1" ]]; then
    exit 0
fi
if [[ "$*" == "-4 addr show wlan1" ]]; then
    exit 1
fi
exit 1
"""
            )
            fake_iw = Path(tmp) / "iw"
            fake_iw.write_bytes(
                b"""#!/usr/bin/env bash
set -euo pipefail
if [[ "$*" == "dev wlan0 link" ]]; then
    echo "Connected to 00:11:22:33:44:55 (on wlan0)"
    echo "freq: 5180"
    exit 0
fi
exit 1
"""
            )
            fake_nmcli = Path(tmp) / "nmcli"
            fake_nmcli.write_bytes(
                b"""#!/usr/bin/env bash
set -euo pipefail
if [[ "$*" == "-t -f NAME con show" ]]; then
    exit 0
fi
if [[ "$*" == "-t -f NAME con show --active" ]]; then
    echo "HomeWiFi"
    exit 0
fi
exit 0
"""
            )
            fake_getent = Path(tmp) / "getent"
            fake_getent.write_bytes(
                b"""#!/usr/bin/env bash
set -euo pipefail
if [[ "$*" == "hosts github.com" ]]; then
    echo "140.82.113.4 github.com"
    exit 0
fi
exit 1
"""
            )
            fake_curl = Path(tmp) / "curl"
            fake_curl.write_bytes(b"#!/usr/bin/env bash\nexit 0\n")

            for fake_cmd in (fake_ip, fake_iw, fake_nmcli, fake_getent, fake_curl):
                fake_cmd.chmod(fake_cmd.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

            command = "cd '{}' && export PATH='{}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin' && INTERNET_IFACE=wlan0 INTERNET_BAND=2.4g HOTSPOT_IFACE=wlan1 bash scripts/status_usv_all.sh full".format(
                self._bash_path(REPO_ROOT),
                self._bash_path(tmp),
            )
            result = subprocess.run(
                ["bash", "-lc", command],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
            )
            result.stdout = result.stdout.decode('utf-8')

        self.assertIn("internet: route=present iface=wlan0 source=external band=5g", result.stdout)
        self.assertIn("target_iface=wlan0 target_band=2.4g", result.stdout)
        self.assertIn("issue=internet-band-not-2.4g", result.stdout)

    def test_boot_stop_stops_ros_before_hotspot(self):
        text = self._read_script("usv_boot_stop.sh")

        ros_stop_index = text.index("stop_usv_all.sh")
        hotspot_stop_index = text.index("stop_hotspot.sh")
        self.assertLess(ros_stop_index, hotspot_stop_index)
        self.assertIn("run_as_usv_user", text)

    def test_uninstall_script_disables_and_removes_systemd_unit(self):
        text = self._read_script("uninstall_boot_service.sh")

        self.assertIn("systemctl disable --now", text)
        self.assertIn("/etc/systemd/system/usv-boot.service", text)
        self.assertIn("systemctl daemon-reload", text)

    def test_boot_start_preserves_hotspot_on_boot_error_by_default(self):
        text = self._read_script("usv_boot_start.sh")

        self.assertIn('USV_KEEP_HOTSPOT_ON_BOOT_ERROR="${USV_KEEP_HOTSPOT_ON_BOOT_ERROR:-true}"', text)
        self.assertIn("preserving hotspot after boot error for wireless recovery", text)
        self.assertIn("should_keep_hotspot_on_boot_error", text)
        cleanup_start = text.index("cleanup_on_error()")
        cleanup_end = text.index("main()", cleanup_start)
        cleanup_body = text[cleanup_start:cleanup_end]
        self.assertIn("if should_keep_hotspot_on_boot_error; then", cleanup_body)
        self.assertIn('STARTED_ROS="true"', text[text.index("main()"):text.index("start_usv_all.sh")])

    def test_stop_hotspot_defaults_to_wlan1(self):
        text = self._read_script("stop_hotspot.sh")

        self.assertIn('INTERFACE="${HOTSPOT_IFACE:-wlan1}"', text)
        self.assertNotIn('INTERFACE="${HOTSPOT_IFACE:-wlan0}"', text)

    def test_testing_doc_reflects_hotspot_retention_default(self):
        testing_doc = (REPO_ROOT / "TESTING.md").read_text(encoding="utf-8")

        self.assertNotIn("自检失败后热点也没了", testing_doc)
        self.assertIn("USV_KEEP_HOTSPOT_ON_BOOT_ERROR=true", testing_doc)
        self.assertIn("USV_KEEP_HOTSPOT_ON_BOOT_ERROR=false", testing_doc)


@unittest.skipUnless(
    os.name == "posix" and shutil.which("bash"),
    "requires Bash on Linux/WSL",
)
class BootServiceBehaviorTests(unittest.TestCase):
    def _setup_sandbox(self, hotspot_already_ready=False, start_fail=True):
        tmp = tempfile.TemporaryDirectory(prefix="usv-boot-beh-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        scripts = root / "ws/src/usv_ros/scripts"
        scripts.mkdir(parents=True)
        bindir = root / "bin"
        bindir.mkdir()
        events = root / "events.log"

        for name in ("usv_boot_start.sh", "common_env.sh"):
            text = (SCRIPTS_DIR / name).read_text(encoding="utf-8")
            text = text.replace("/etc/default/usv-ros-router", str(root / "router.env"))
            (scripts / name).write_text(text, encoding="utf-8")

        def write_exe(path, body):
            path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
            path.chmod(0o755)

        write_exe(bindir / "id", "if [[ \"${1:-}\" == \"-u\" ]]; then echo 0; else echo root; fi\n")
        write_exe(bindir / "runuser", "shift 2\nshift\nexec \"$@\"\n")
        write_exe(bindir / "mavlink-routerd", "exit 0\n")
        if hotspot_already_ready:
            write_exe(
                bindir / "nmcli",
                'if [[ "$*" == *"con show --active"* ]]; then echo "uuid-ap-1:USV_AP:wlan1:802-11-wireless"; exit 0; fi\n'
                'if [[ "$*" == *"802-11-wireless.ssid"* ]]; then echo "USV_Control"; exit 0; fi\n'
                'if [[ "$*" == *"802-11-wireless.mode"* ]]; then echo "ap"; exit 0; fi\n'
                'if [[ "$*" == *"802-11-wireless.band"* ]]; then echo "a"; exit 0; fi\n'
                'if [[ "$*" == *"802-11-wireless.channel"* ]]; then echo "149"; exit 0; fi\n'
                'if [[ "$*" == *"802-11-wireless-security.psk"* ]]; then echo "12345678"; exit 0; fi\n'
                "exit 0\n",
            )
            write_exe(bindir / "ip", 'if [[ "$*" == *"-4 addr show wlan1"* ]]; then echo "inet 10.42.0.1/24"; fi\nexit 0\n')
        else:
            write_exe(bindir / "nmcli", "exit 0\n")
            write_exe(bindir / "ip", 'if [[ "$*" == *"-4 addr show wlan1"* ]]; then echo "inet 10.42.0.1/24"; fi\nexit 0\n')

        write_exe(scripts / "setup_hotspot.sh", f"echo setup_hotspot >> '{events}'\n")
        write_exe(scripts / "stop_hotspot.sh", f"echo stop_hotspot >> '{events}'\n")
        write_exe(scripts / "stop_usv_all.sh", f"echo stop_usv >> '{events}'\n")
        write_exe(
            scripts / "start_usv_all.sh",
            f"echo start_usv >> '{events}'\nexit {1 if start_fail else 0}\n",
        )
        write_exe(
            scripts / "status_usv_all.sh",
            "echo 'roscore: RUNNING'\necho 'mavlink_router: RUNNING'\necho 'usv_system: RUNNING'\n"
            "echo 'conn=active ip=assigned web_port=listening'\necho 'ros_nodes: ALL_OK (1/1)'\n"
            "echo 'mavros_link: CONNECTED'\n",
        )
        return root, scripts, bindir, events

    def test_partial_start_failure_stops_ros_and_preserves_hotspot_case_insensitive(self):
        for keep_val in ("true", "TRUE"):
            root, scripts, bindir, events = self._setup_sandbox(hotspot_already_ready=False, start_fail=True)
            env = dict(
                os.environ,
                PATH=f"{bindir}:{os.environ['PATH']}",
                USV_ENABLE_HOTSPOT="true",
                USV_RUN_USER="root",
                INTERNET_IFACE="",
                USV_KEEP_HOTSPOT_ON_BOOT_ERROR=keep_val,
                USV_BOOT_WAIT_SECONDS="2",
            )
            res = subprocess.run(
                ["bash", str(scripts / "usv_boot_start.sh")],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                timeout=15,
            )
            self.assertNotEqual(res.returncode, 0)
            ev = events.read_text(encoding="utf-8").splitlines()
            self.assertEqual(ev, ["setup_hotspot", "start_usv", "stop_usv"], f"keep={keep_val}: {ev}")

    def test_boot_error_stops_hotspot_when_keep_is_false(self):
        root, scripts, bindir, events = self._setup_sandbox(hotspot_already_ready=False, start_fail=True)
        env = dict(
            os.environ,
            PATH=f"{bindir}:{os.environ['PATH']}",
            USV_ENABLE_HOTSPOT="true",
            USV_RUN_USER="root",
            INTERNET_IFACE="",
            USV_KEEP_HOTSPOT_ON_BOOT_ERROR="false",
            USV_BOOT_WAIT_SECONDS="2",
        )
        res = subprocess.run(
            ["bash", str(scripts / "usv_boot_start.sh")],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            timeout=15,
        )
        self.assertNotEqual(res.returncode, 0)
        ev = events.read_text(encoding="utf-8").splitlines()
        self.assertEqual(ev, ["setup_hotspot", "start_usv", "stop_usv", "stop_hotspot"])

    def test_retry_reuses_ready_hotspot_without_disconnecting(self):
        root, scripts, bindir, events = self._setup_sandbox(hotspot_already_ready=True, start_fail=False)
        env = dict(
            os.environ,
            PATH=f"{bindir}:{os.environ['PATH']}",
            USV_ENABLE_HOTSPOT="true",
            USV_RUN_USER="root",
            INTERNET_IFACE="",
            USV_BOOT_WAIT_SECONDS="2",
        )
        res = subprocess.run(
            ["bash", str(scripts / "usv_boot_start.sh")],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            timeout=15,
        )
        self.assertEqual(res.returncode, 0, res.stdout)
        ev = events.read_text(encoding="utf-8").splitlines()
        self.assertEqual(ev, ["start_usv"])
        self.assertIn("reusing without disconnect", res.stdout)

    def test_boot_start_traps_term_int_and_hotspot_runs_before_routerd(self):
        text = self._read_script("usv_boot_start.sh")
        self.assertIn("trap cleanup_on_error ERR", text)
        self.assertIn("cleanup_on_error 143", text)
        self.assertIn("cleanup_on_error 130", text)
        self.assertIn("set +e", text[text.index("cleanup_on_error()"):text.index("main()")])
        main_body = text[text.index("main()"):]
        self.assertLess(main_body.index("setup_hotspot.sh"), main_body.index('require_command "$MAVLINK_ROUTERD_BIN"'))

    def test_boot_stop_preserves_hotspot_by_default_and_stops_when_explicit(self):
        root, scripts, bindir, events = self._setup_sandbox(hotspot_already_ready=True, start_fail=False)
        boot_stop_text = (SCRIPTS_DIR / "usv_boot_stop.sh").read_text(encoding="utf-8")
        (scripts / "usv_boot_stop.sh").write_text(boot_stop_text, encoding="utf-8")

        base_env = dict(
            os.environ,
            PATH=f"{bindir}:{os.environ['PATH']}",
            USV_ENABLE_HOTSPOT="true",
            USV_RUN_USER="root",
        )
        keep_res = subprocess.run(
            ["bash", str(scripts / "usv_boot_stop.sh")],
            env=base_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            timeout=15,
        )
        self.assertEqual(keep_res.returncode, 0, keep_res.stdout)
        self.assertEqual(events.read_text(encoding="utf-8").splitlines(), ["stop_usv"])

        events.write_text("", encoding="utf-8")
        stop_env = dict(base_env, USV_STOP_HOTSPOT="true")
        stop_res = subprocess.run(
            ["bash", str(scripts / "usv_boot_stop.sh")],
            env=stop_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            timeout=15,
        )
        self.assertEqual(stop_res.returncode, 0, stop_res.stdout)
        self.assertEqual(events.read_text(encoding="utf-8").splitlines(), ["stop_usv", "stop_hotspot"])


if __name__ == "__main__":
    unittest.main()
