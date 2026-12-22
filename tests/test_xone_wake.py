# SPDX-License-Identifier: GPL-2.0-only
"""Unit tests for tools/xone-wake.py using a synthetic sysfs tree."""

import contextlib
import importlib.util
import io
import os
import tempfile
import unittest
from unittest import mock

TOOL_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "tools", "xone-wake.py")
)
_SPEC = importlib.util.spec_from_file_location("xone_wake", TOOL_PATH)
xone_wake = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(xone_wake)


def _write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read().strip()


class FakeSysfs:
    """Builds a minimal fake /sys/devices + /sys/bus/usb/devices hierarchy."""

    def __init__(self, tmpdir):
        self.root = tmpdir
        self.sysfs_devices = os.path.join(tmpdir, "sys", "devices")
        self.sysfs_usb = os.path.join(tmpdir, "sys", "bus", "usb", "devices")
        self.drivers_dir = os.path.join(tmpdir, "sys", "bus", "usb", "drivers")
        self.dev_usb = os.path.join(tmpdir, "dev", "bus", "usb")
        self.acpi_wakeup = os.path.join(tmpdir, "proc", "acpi", "wakeup")
        self.dmesg_file = os.path.join(tmpdir, "dmesg.log")
        self.config_file = os.path.join(tmpdir, "config")
        os.makedirs(self.sysfs_devices, exist_ok=True)
        os.makedirs(self.sysfs_usb, exist_ok=True)
        os.makedirs(self.drivers_dir, exist_ok=True)
        os.makedirs(self.dev_usb, exist_ok=True)

        self.bridge = os.path.join(self.sysfs_devices, "pci0000:00", "0000:00:08.1")
        self.xhci = os.path.join(self.bridge, "0000:0c:00.3")
        self.root_hub = os.path.join(self.xhci, "usb1")
        self.hub = os.path.join(self.root_hub, "1-1")
        self.port_dir = os.path.join(self.hub, "port1")

        _write(os.path.join(self.bridge, "power", "wakeup"), "disabled\n")
        _write(os.path.join(self.xhci, "class"), "0x0c0330\n")
        _write(os.path.join(self.xhci, "power", "wakeup"), "disabled\n")
        _write(os.path.join(self.root_hub, "idVendor"), "1d6b\n")
        _write(os.path.join(self.root_hub, "idProduct"), "0002\n")
        _write(os.path.join(self.root_hub, "power", "wakeup"), "disabled\n")
        _write(os.path.join(self.hub, "bDeviceClass"), "09\n")
        _write(os.path.join(self.hub, "power", "wakeup"), "disabled\n")
        _write(os.path.join(self.port_dir, "disable"), "0\n")

        os.symlink(self.root_hub, os.path.join(self.sysfs_usb, "usb1"))
        os.symlink(self.hub, os.path.join(self.sysfs_usb, "1-1"))

        _write(
            self.acpi_wakeup,
            "\n".join([
                "Device\tS-state\t  Status   Sysfs node",
                "GP17\t  S4\t*disabled  pci:0000:00:08.1",
                "XHC0\t  S4\t*disabled  pci:0000:0c:00.3",
                "GPP0\t  S4\t*disabled  pci:0000:00:01.1",
                "",
            ]),
        )

    def add_usb_device(
        self,
        name,
        vid,
        pid,
        driver="xone-dongle",
        authorized="1",
        wakeup="disabled",
        power_control="auto",
        runtime_status="active",
        parent=None,
        with_port=True,
    ):
        parent = parent or self.hub
        dev = os.path.join(parent, name)
        _write(os.path.join(dev, "idVendor"), vid + "\n")
        _write(os.path.join(dev, "idProduct"), pid + "\n")
        _write(os.path.join(dev, "authorized"), authorized + "\n")
        _write(os.path.join(dev, "busnum"), "1\n")
        _write(os.path.join(dev, "devnum"), "3\n")
        _write(os.path.join(dev, "power", "wakeup"), wakeup + "\n")
        _write(os.path.join(dev, "power", "control"), power_control + "\n")
        _write(os.path.join(dev, "power", "runtime_status"), runtime_status + "\n")
        if with_port:
            os.symlink(self.port_dir, os.path.join(dev, "port"))
        os.symlink(dev, os.path.join(self.sysfs_usb, name))

        iface = os.path.join(dev, f"{name}:1.0")
        os.makedirs(iface, exist_ok=True)
        os.symlink(iface, os.path.join(self.sysfs_usb, f"{name}:1.0"))
        if driver:
            drv_dir = os.path.join(self.drivers_dir, driver)
            os.makedirs(drv_dir, exist_ok=True)
            os.symlink(drv_dir, os.path.join(iface, "driver"))
        return dev

    def run_cli(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = xone_wake.main(list(argv))
        return rc, buf.getvalue()


class TestXoneWake(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fs = FakeSysfs(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_detect_clone_by_driver(self):
        self.fs.add_usb_device("1-1.2", "1234", "5678", driver="xone-dongle")
        found = xone_wake.find_dongles(self.fs.sysfs_usb, self.fs.sysfs_devices)
        self.assertEqual(len(found), 1)
        self.assertEqual((found[0]["vid"], found[0]["pid"]), ("1234", "5678"))
        self.assertEqual(found[0]["controller_class"], "0x0c0330")

    def test_detect_ms_ids_unbound(self):
        self.fs.add_usb_device("1-1.2", "045e", "02fe", driver="")
        self.fs.add_usb_device("1-1.3", "045e", "02e6", driver="")
        found = xone_wake.find_dongles(self.fs.sysfs_usb, self.fs.sysfs_devices)
        self.assertEqual({(d["vid"], d["pid"]) for d in found}, {("045e", "02fe"), ("045e", "02e6")})

    def test_detect_extra_ids(self):
        self.fs.add_usb_device("1-1.2", "abcd", "ef01", driver="")
        self.assertEqual(xone_wake.find_dongles(self.fs.sysfs_usb, self.fs.sysfs_devices), [])
        extra = xone_wake.parse_extra_ids("ABCD:EF01")
        found = xone_wake.find_dongles(self.fs.sysfs_usb, self.fs.sysfs_devices, extra_ids=extra)
        self.assertEqual(len(found), 1)
        self.assertEqual((found[0]["vid"], found[0]["pid"]), ("abcd", "ef01"))

    def test_prepare_arms_chain_and_acpi(self):
        dev = self.fs.add_usb_device(
            "1-1.2", "1234", "5678", driver="xone-dongle", power_control="auto", wakeup="disabled"
        )
        # Mock write to fake /proc/acpi/wakeup because real procfs toggles on write.
        orig_write = xone_wake._write
        toggled = []

        def fake_write(path, value):
            if path == self.fs.acpi_wakeup:
                toggled.append(value)
                return
            orig_write(path, value)

        with mock.patch.object(xone_wake, "_write", side_effect=fake_write):
            rc, out = self.fs.run_cli(
                "prepare",
                "--sysfs-usb", self.fs.sysfs_usb,
                "--sysfs-devices", self.fs.sysfs_devices,
                "--acpi-wakeup", self.fs.acpi_wakeup,
            )

        self.assertEqual(rc, 0)
        self.assertIn("prepared 1234:5678", out)
        self.assertEqual(_read(os.path.join(dev, "power", "control")), "on")
        for node in (dev, self.fs.hub, self.fs.root_hub, self.fs.xhci, self.fs.bridge):
            self.assertEqual(_read(os.path.join(node, "power", "wakeup")), "enabled")
        self.assertEqual(set(toggled), {"GP17", "XHC0"})
        self.assertNotIn("GPP0", toggled)

    def test_prepare_warns_on_usb2_ehci(self):
        ehci = os.path.join(self.fs.bridge, "0000:0c:00.4")
        rh = os.path.join(ehci, "usb2")
        _write(os.path.join(ehci, "class"), "0x0c0320\n")
        _write(os.path.join(ehci, "power", "wakeup"), "disabled\n")
        _write(os.path.join(rh, "idVendor"), "1d6b\n")
        _write(os.path.join(rh, "idProduct"), "0002\n")
        _write(os.path.join(rh, "power", "wakeup"), "disabled\n")
        self.fs.add_usb_device("2-1", "045e", "02fe", driver="xone-dongle", parent=rh)

        rc, out = self.fs.run_cli(
            "prepare",
            "--sysfs-usb", self.fs.sysfs_usb,
            "--sysfs-devices", self.fs.sysfs_devices,
            "--acpi-wakeup", self.fs.acpi_wakeup,
        )
        self.assertEqual(rc, 0)
        self.assertIn("WARNING", out)
        self.assertIn("blue USB 3.0 port", out)

    def test_prepare_from_config_disabled(self):
        dev = self.fs.add_usb_device("1-1.2", "045e", "02fe", power_control="auto", wakeup="disabled")
        _write(self.fs.config_file, "BC250_XONE_WAKE=0\n")
        rc, out = self.fs.run_cli(
            "prepare",
            "--from-config",
            "--config", self.fs.config_file,
            "--sysfs-usb", self.fs.sysfs_usb,
            "--sysfs-devices", self.fs.sysfs_devices,
            "--acpi-wakeup", self.fs.acpi_wakeup,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertEqual(_read(os.path.join(dev, "power", "control")), "auto")
        self.assertEqual(_read(os.path.join(dev, "power", "wakeup")), "disabled")

    def test_resume_auto_skips_when_healthy(self):
        self.fs.add_usb_device("1-1.2", "045e", "02fe", driver="xone-dongle", authorized="1")
        _write(
            self.fs.dmesg_file,
            "old xHC error in resume\nbc250-sleep: mark for the kernel log\nPM: suspend exit\n",
        )
        with mock.patch.object(xone_wake, "reset_dongle") as m_reset:
            rc, out = self.fs.run_cli(
                "resume",
                "--mode", "auto",
                "--delay", "0.0",
                "--poll-interval", "0.01",
                "--hold", "0.0",
                "--settle-timeout", "0.1",
                "--sysfs-usb", self.fs.sysfs_usb,
                "--sysfs-devices", self.fs.sysfs_devices,
                "--dev-usb", self.fs.dev_usb,
                "--acpi-wakeup", self.fs.acpi_wakeup,
                "--dmesg-file", self.fs.dmesg_file,
            )
        self.assertEqual(rc, 0)
        m_reset.assert_not_called()
        self.assertIn("healthy after resume", out)

    def test_resume_auto_resets_on_dmesg_error(self):
        self.fs.add_usb_device("1-1.2", "045e", "02fe", driver="xone-dongle", authorized="1")
        _write(
            self.fs.dmesg_file,
            "bc250-sleep: mark for the kernel log\nxone_dongle_fw_load: init radio failed: -110\n",
        )
        with mock.patch.object(xone_wake, "prepare_dongles") as m_prep:
            rc, out = self.fs.run_cli(
                "resume",
                "--mode", "auto",
                "--delay", "0.0",
                "--poll-interval", "0.01",
                "--hold", "0.0",
                "--settle-timeout", "0.2",
                "--sysfs-usb", self.fs.sysfs_usb,
                "--sysfs-devices", self.fs.sysfs_devices,
                "--dev-usb", self.fs.dev_usb,
                "--acpi-wakeup", self.fs.acpi_wakeup,
                "--dmesg-file", self.fs.dmesg_file,
            )
        self.assertEqual(rc, 0)
        self.assertIn("via reauthorize", out)
        m_prep.assert_called_once()

    def test_resume_auto_resets_when_unbound(self):
        self.fs.add_usb_device("1-1.2", "045e", "02fe", driver="", authorized="1")
        _write(self.fs.dmesg_file, "bc250-sleep: mark for the kernel log\nPM: suspend exit\n")
        with mock.patch.object(xone_wake, "_xone_module_loaded", return_value=False):
            rc, out = self.fs.run_cli(
                "resume",
                "--mode", "auto",
                "--delay", "0.0",
                "--poll-interval", "0.01",
                "--hold", "0.0",
                "--settle-timeout", "0.2",
                "--sysfs-usb", self.fs.sysfs_usb,
                "--sysfs-devices", self.fs.sysfs_devices,
                "--dev-usb", self.fs.dev_usb,
                "--acpi-wakeup", self.fs.acpi_wakeup,
                "--dmesg-file", self.fs.dmesg_file,
            )
        self.assertEqual(rc, 0)
        self.assertIn("via reauthorize", out)
        self.assertIn("driver is 'none'", out)

    def test_reset_escalates_to_port_cycle(self):
        self.fs.add_usb_device("1-1.2", "045e", "02fe", driver="xone-dongle", authorized="1")
        port_writes = []
        orig_write = xone_wake._write

        def fake_write(path, value):
            if path.endswith(os.path.join("port1", "disable")):
                port_writes.append(value)
            orig_write(path, value)

        with mock.patch.object(xone_wake, "_strategy_reauthorize", side_effect=OSError(71, "Protocol error")), \
             mock.patch.object(xone_wake, "_write", side_effect=fake_write), \
             mock.patch.object(xone_wake.time, "sleep"):
            d = xone_wake.find_dongles(self.fs.sysfs_usb, self.fs.sysfs_devices)[0]
            strategy, err = xone_wake.reset_dongle(
                d,
                sysfs_usb=self.fs.sysfs_usb,
                sysfs_devices=self.fs.sysfs_devices,
                dev_usb=self.fs.dev_usb,
                hold=0.0,
                backoff=0.0,
                settle_timeout=0.1,
                poll_interval=0.01,
            )
        self.assertEqual(strategy, "port-cycle")
        self.assertEqual(err, "")
        self.assertEqual(port_writes, ["1", "0"])

    def test_resume_always_and_never(self):
        self.fs.add_usb_device("1-1.2", "045e", "02fe", driver="xone-dongle", authorized="1")
        with mock.patch.object(xone_wake, "reset_dongle", return_value=("reauthorize", "")) as m_reset:
            rc, out = self.fs.run_cli(
                "resume",
                "--mode", "never",
                "--delay", "0.0",
                "--poll-interval", "0.01",
                "--sysfs-usb", self.fs.sysfs_usb,
                "--sysfs-devices", self.fs.sysfs_devices,
                "--acpi-wakeup", self.fs.acpi_wakeup,
            )
            self.assertEqual(rc, 0)
            m_reset.assert_not_called()

            rc, out = self.fs.run_cli(
                "resume",
                "--mode", "always",
                "--delay", "0.0",
                "--poll-interval", "0.01",
                "--sysfs-usb", self.fs.sysfs_usb,
                "--sysfs-devices", self.fs.sysfs_devices,
                "--acpi-wakeup", self.fs.acpi_wakeup,
            )
            self.assertEqual(rc, 0)
            m_reset.assert_called_once()
            self.assertIn("configured always", out)

    def test_status_outputs(self):
        rc, out = self.fs.run_cli(
            "status",
            "--sysfs-usb", self.fs.sysfs_usb,
            "--sysfs-devices", self.fs.sysfs_devices,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "Xbox adapter: not detected")

        self.fs.add_usb_device("1-1.2", "045e", "02fe", driver="xone-dongle", power_control="on", wakeup="enabled")
        for node in (self.fs.hub, self.fs.root_hub, self.fs.xhci, self.fs.bridge):
            _write(os.path.join(node, "power", "wakeup"), "enabled\n")
        rc, out = self.fs.run_cli(
            "status",
            "--sysfs-usb", self.fs.sysfs_usb,
            "--sysfs-devices", self.fs.sysfs_devices,
        )
        self.assertEqual(rc, 0)
        self.assertIn("045e:02fe at 1-1.2", out)
        self.assertIn("USB 3.0 xHCI", out)
        self.assertIn("wake enabled", out)
        self.assertIn("autosuspend off", out)


if __name__ == "__main__":
    unittest.main()
