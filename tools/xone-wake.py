#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Detect, arm, inspect, and recover Xbox Wireless Adapters (xone) around sleep and power-off.

Supports official Microsoft adapters and third-party clones (such as Cipon) by matching either
the bound USB driver name ("xone-dongle") or known/configured USB VID:PID pairs. Uses Python's
standard library only and never writes to disk (only sysfs, /proc/acpi/wakeup, and stdout/stderr),
so it is safe to run during shutdown when rootfs may be read-only.
"""

import argparse
import errno
import fcntl
import os
import re
import subprocess
import sys
import time

KNOWN_IDS = {
    ("045e", "02e6"),  # Xbox Wireless Adapter for Windows (original)
    ("045e", "02fe"),  # Xbox Wireless Adapter for Windows 10 (slim)
    ("045e", "02f9"),  # Built-in Xbox Wireless Adapter (ASUS, Lenovo)
    ("045e", "091e"),  # Built-in Xbox Wireless Adapter (Surface Book 2)
}

USBDEVFS_RESET = 0x5514
PCI_ADDR_RE = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$")
TRANSIENT_ERRNOS = {errno.EPROTO, errno.EBUSY, errno.ETIMEDOUT, errno.EAGAIN, errno.EIO}

CONFIG_PATH = "/etc/bc250-sleep/config"
SYSFS_USB_DEVICES = "/sys/bus/usb/devices"
SYSFS_DEVICES = "/sys/devices"
DEV_BUS_USB = "/dev/bus/usb"
PROC_ACPI_WAKEUP = "/proc/acpi/wakeup"
PROC_MODULES = "/proc/modules"
DMESG_MARK = "bc250-sleep: mark for the kernel log"

RESUME_ERROR_PATTERNS = (
    re.compile(r"xone_dongle_resume"),
    re.compile(r"xone_mt76_resume_radio"),
    re.compile(r"init radio failed"),
    re.compile(r"load firmware failed"),
    re.compile(r"xone-dongle.*failed"),
    re.compile(r"xHC error in resume"),
    re.compile(r"USBSTS"),
)


def _read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def _write(path, value):
    with open(path, "w", encoding="utf-8") as f:
        f.write(value)


def _is_transient(err):
    return isinstance(err, OSError) and err.errno in TRANSIENT_ERRNOS


def _retry_write(path, value, attempts=2, backoff=0.5):
    for i in range(attempts):
        try:
            _write(path, value)
            return
        except OSError as e:
            if not _is_transient(e) or i == attempts - 1:
                raise
            time.sleep(backoff * (i + 1))


def read_config(path=CONFIG_PATH):
    """Parse simple KEY=VALUE lines for BC250_XONE_WAKE and BC250_XONE_IDS."""
    cfg = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return cfg
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        key, val = s.split("=", 1)
        key = key.strip()
        val = val.strip()
        # Strip inline comments outside quotes
        if val and val[0] in ("'", '"'):
            quote = val[0]
            end = val.find(quote, 1)
            val = val[1:end] if end != -1 else val[1:]
        else:
            val = val.split("#", 1)[0].strip()
        if key in ("BC250_XONE_WAKE", "BC250_XONE_IDS", "BC250_XONE_RESET", "BC250_XONE_RESET_DELAY"):
            cfg[key] = val
    return cfg


def parse_extra_ids(raw):
    """Parse space/comma-separated VID:PID pairs into a set of lowercase tuples."""
    ids = set()
    if not raw:
        return ids
    for token in re.split(r"[\s,]+", raw.strip()):
        if not token or ":" not in token:
            continue
        vid, pid = token.split(":", 1)
        vid = vid.strip().lower()
        pid = pid.strip().lower()
        if re.fullmatch(r"[0-9a-f]{4}", vid) and re.fullmatch(r"[0-9a-f]{4}", pid):
            ids.add((vid, pid))
    return ids


def _interface_driver(usb_root, dev_name):
    """Return the bound driver name for a USB device's interfaces, preferring xone-dongle."""
    prefix = dev_name + ":"
    found = ""
    try:
        entries = sorted(os.listdir(usb_root))
    except OSError:
        return ""
    for entry in entries:
        if not entry.startswith(prefix):
            continue
        drv_link = os.path.join(usb_root, entry, "driver")
        if os.path.islink(drv_link) or os.path.exists(drv_link):
            name = os.path.basename(os.path.realpath(drv_link))
            if name == "xone-dongle":
                return name
            if not found:
                found = name
    return found


def _find_usb_controller(dev_realpath, sysfs_devices):
    """Walk upward to the nearest PCI USB controller (class 0x0c03*)."""
    stop = os.path.realpath(sysfs_devices)
    p = os.path.dirname(dev_realpath)
    while p and p != stop and p != os.path.dirname(p):
        base = os.path.basename(p)
        if PCI_ADDR_RE.match(base):
            cls = _read(os.path.join(p, "class")).lower()
            if cls.startswith("0x0c03"):
                return base, cls
        p = os.path.dirname(p)
    return "", ""


def find_dongles(sysfs_usb=SYSFS_USB_DEVICES, sysfs_devices=SYSFS_DEVICES, extra_ids=None):
    """Discover Xbox Wireless Adapters by xone-dongle driver or known/extra VID:PID."""
    allowed_ids = set(KNOWN_IDS)
    if extra_ids:
        allowed_ids |= set(extra_ids)

    try:
        entries = sorted(os.listdir(sysfs_usb))
    except OSError:
        return []

    dongles = []
    for entry in entries:
        if ":" in entry or entry.startswith("usb"):
            continue
        dev_dir = os.path.join(sysfs_usb, entry)
        if not os.path.isdir(dev_dir):
            continue
        vid = _read(os.path.join(dev_dir, "idVendor")).lower()
        pid = _read(os.path.join(dev_dir, "idProduct")).lower()
        if not vid or not pid:
            continue
        driver = _interface_driver(sysfs_usb, entry)
        if driver != "xone-dongle" and (vid, pid) not in allowed_ids:
            continue
        real_path = os.path.realpath(dev_dir)
        ctrl_pci, ctrl_class = _find_usb_controller(real_path, sysfs_devices)
        authorized = _read(os.path.join(dev_dir, "authorized"))
        power_control = _read(os.path.join(dev_dir, "power", "control"))
        runtime_status = _read(os.path.join(dev_dir, "power", "runtime_status"))
        dongles.append({
            "sysfs": entry,
            "path": dev_dir,
            "realpath": real_path,
            "vid": vid,
            "pid": pid,
            "driver": driver,
            "authorized": authorized,
            "power_control": power_control,
            "runtime_status": runtime_status,
            "controller_pci": ctrl_pci,
            "controller_class": ctrl_class,
        })
    return dongles


def wake_chain(dev_path, sysfs_devices=SYSFS_DEVICES):
    """Collect every ancestor node with power/wakeup from adapter up to (excluding) sysfs_devices."""
    stop = os.path.realpath(sysfs_devices)
    p = os.path.realpath(dev_path)
    chain = []
    while p and p != stop and p != os.path.dirname(p):
        wakeup = os.path.join(p, "power", "wakeup")
        if os.path.exists(wakeup):
            chain.append((p, wakeup, _read(wakeup)))
        p = os.path.dirname(p)
    return chain


def pci_ancestors(dev_path, sysfs_devices=SYSFS_DEVICES):
    """Collect PCI addresses along the ancestor path from adapter up to (excluding) sysfs_devices."""
    stop = os.path.realpath(sysfs_devices)
    p = os.path.realpath(dev_path)
    addrs = []
    while p and p != stop and p != os.path.dirname(p):
        base = os.path.basename(p)
        if PCI_ADDR_RE.match(base):
            addrs.append(base)
        p = os.path.dirname(p)
    return addrs


def enable_acpi_wake(pci_addrs, acpi_wakeup_path=PROC_ACPI_WAKEUP):
    """Toggle matching disabled entries in /proc/acpi/wakeup to enabled. Returns (toggled, errors)."""
    if not pci_addrs:
        return [], []
    addr_set = set(pci_addrs)
    try:
        with open(acpi_wakeup_path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError as e:
        return [], [f"cannot read {acpi_wakeup_path}: {e.strerror or e}"]

    toggled = []
    errors = []
    for line in lines[1:]:
        parts = line.split()
        if len(parts) < 3:
            continue
        name, status = parts[0], parts[2].lstrip("*")
        pci_addr = ""
        for token in parts[3:]:
            if token.startswith("pci:"):
                pci_addr = token[4:]
                break
        if not pci_addr or pci_addr not in addr_set:
            continue
        if status == "disabled":
            try:
                _write(acpi_wakeup_path, name)
                toggled.append(name)
            except OSError as e:
                errors.append(f"ACPI {name}: {e.strerror or e}")
    return toggled, errors


def _controller_label(ctrl_class):
    if ctrl_class == "0x0c0330":
        return "USB 3.0 xHCI"
    if ctrl_class == "0x0c0320":
        return "USB 2.0 EHCI"
    if ctrl_class == "0x0c0310":
        return "USB 1.1 OHCI"
    if ctrl_class:
        return f"USB ({ctrl_class})"
    return "unknown USB controller"


def prepare_dongles(sysfs_usb=SYSFS_USB_DEVICES, sysfs_devices=SYSFS_DEVICES,
                    acpi_wakeup_path=PROC_ACPI_WAKEUP, extra_ids=None, quiet=False):
    """Disable autosuspend and arm power/wakeup + /proc/acpi/wakeup for all detected dongles."""
    dongles = find_dongles(sysfs_usb, sysfs_devices, extra_ids)
    lines = []
    for d in dongles:
        warnings = []
        # 1. Disable USB autosuspend so xone_dongle_suspend() runs fresh during system suspend.
        ctrl_path = os.path.join(d["path"], "power", "control")
        rt_path = os.path.join(d["path"], "power", "runtime_status")
        if os.path.exists(ctrl_path):
            cur_ctrl = _read(ctrl_path)
            if cur_ctrl != "on":
                prev_rt = _read(rt_path) if os.path.exists(rt_path) else ""
                try:
                    _write(ctrl_path, "on")
                    if prev_rt == "suspended":
                        deadline = time.monotonic() + 1.5
                        while time.monotonic() < deadline:
                            if _read(rt_path) == "active":
                                break
                            time.sleep(0.1)
                except OSError as e:
                    warnings.append(f"power/control: {e.strerror or e}")

        # 2. Enable power/wakeup on every node along the path.
        for node_path, wakeup_path, state in wake_chain(d["path"], sysfs_devices):
            if state != "enabled":
                try:
                    _write(wakeup_path, "enabled")
                except OSError as e:
                    warnings.append(f"{os.path.basename(node_path)}/power/wakeup: {e.strerror or e}")

        # 3. Enable matching firmware wake entries in /proc/acpi/wakeup.
        addrs = pci_ancestors(d["path"], sysfs_devices)
        toggled, acpi_errs = enable_acpi_wake(addrs, acpi_wakeup_path)
        warnings.extend(acpi_errs)

        # 4. Build concise status/warning lines.
        drv_label = d["driver"] or "no driver"
        ctrl_label = _controller_label(d["controller_class"])
        extra = f", ACPI enabled: {' '.join(toggled)}" if toggled else ""
        lines.append(
            f"xone: prepared {d['vid']}:{d['pid']} at {d['sysfs']} ({drv_label}, {ctrl_label}{extra})"
        )
        if d["controller_class"] and d["controller_class"] != "0x0c0330":
            lines.append(
                f"xone: WARNING {d['vid']}:{d['pid']} is on {ctrl_label}; "
                "move it to a blue USB 3.0 port to wake the board"
            )
        if d["driver"] != "xone-dongle":
            lines.append(
                f"xone: WARNING {d['vid']}:{d['pid']} is bound to '{drv_label}', not 'xone-dongle'; "
                "Wake-on-Wireless requires xone"
            )
        for w in warnings:
            lines.append(f"xone: warning {d['vid']}:{d['pid']}: {w}")

    if not quiet:
        for line in lines:
            print(line)
    return dongles


def _read_dmesg_since_mark(dmesg_file=None):
    """Return kernel log text after the last bc250-sleep mark (or all text if no mark)."""
    raw = ""
    if dmesg_file:
        try:
            with open(dmesg_file, encoding="utf-8", errors="replace") as f:
                raw = f.read()
        except OSError:
            return ""
    else:
        try:
            p = subprocess.run(["dmesg"], capture_output=True, text=True, timeout=5)
            raw = p.stdout if p.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            return ""

    buf = []
    for line in raw.splitlines():
        if DMESG_MARK in line:
            buf = []
            continue
        buf.append(line)
    return "\n".join(buf)


def _has_resume_error(dmesg_text, sysfs_name):
    """Check whether dmesg since the sleep mark shows an xone/xHCI resume failure."""
    if not dmesg_text:
        return False
    for pat in RESUME_ERROR_PATTERNS:
        if pat.search(dmesg_text):
            return True
    usb_pat = re.compile(
        rf"\busb {re.escape(sysfs_name)}:.*(-71|-110|-19|device not accepting address|reset failed)"
    )
    return bool(usb_pat.search(dmesg_text))


def _xone_module_loaded():
    mods = _read(PROC_MODULES)
    return any(line.startswith("xone_dongle ") for line in mods.splitlines())


def _resolve_dongle(sysfs_name, vid, pid, sysfs_usb, sysfs_devices, extra_ids):
    """Re-locate a dongle after reset/re-enumeration, preferring the original sysfs name."""
    dev_dir = os.path.join(sysfs_usb, sysfs_name)
    if os.path.isdir(dev_dir):
        cv = _read(os.path.join(dev_dir, "idVendor")).lower()
        cp = _read(os.path.join(dev_dir, "idProduct")).lower()
        if cv == vid and cp == pid:
            drv = _interface_driver(sysfs_usb, sysfs_name)
            return {
                "sysfs": sysfs_name,
                "path": dev_dir,
                "vid": cv,
                "pid": cp,
                "driver": drv,
                "authorized": _read(os.path.join(dev_dir, "authorized")),
            }
    for d in find_dongles(sysfs_usb, sysfs_devices, extra_ids):
        if d["vid"] == vid and d["pid"] == pid:
            return d
    return None


def _wait_ready(sysfs_name, vid, pid, need_driver, sysfs_usb, sysfs_devices,
                extra_ids, settle_timeout, poll_interval):
    deadline = time.monotonic() + settle_timeout
    while True:
        d = _resolve_dongle(sysfs_name, vid, pid, sysfs_usb, sysfs_devices, extra_ids)
        if d and d["authorized"] == "1" and (not need_driver or d["driver"] == "xone-dongle"):
            return d
        if time.monotonic() >= deadline:
            return None
        time.sleep(poll_interval)


def _strategy_reauthorize(dev_dir, hold, backoff):
    auth = os.path.join(dev_dir, "authorized")
    if not os.path.exists(auth):
        raise OSError(errno.ENODEV, "authorized attribute missing", auth)
    try:
        _retry_write(auth, "0", attempts=2, backoff=backoff)
    except OSError:
        pass
    time.sleep(hold)
    _retry_write(auth, "1", attempts=5, backoff=backoff)


def _strategy_port_cycle(dev_dir, hold, backoff):
    port_link = os.path.join(dev_dir, "port")
    if not os.path.lexists(port_link) and not os.path.exists(port_link):
        raise OSError(errno.ENOTSUP, "hub port control not available", port_link)
    # Resolve before disabling: disabling the port can remove the device's sysfs directory.
    port_dir = os.path.realpath(port_link)
    disable = os.path.join(port_dir, "disable")
    if not os.path.exists(disable):
        raise OSError(errno.ENOTSUP, "hub port disable attribute missing", disable)
    try:
        _retry_write(disable, "1", attempts=2, backoff=backoff)
        time.sleep(max(hold, 1.0))
    finally:
        _retry_write(disable, "0", attempts=5, backoff=backoff)


def _strategy_usb_reset(dev_dir, dev_usb, backoff):
    busnum = _read(os.path.join(dev_dir, "busnum"))
    devnum = _read(os.path.join(dev_dir, "devnum"))
    if not busnum.isdigit() or not devnum.isdigit():
        raise OSError(errno.ENODEV, "busnum/devnum missing", dev_dir)
    node = os.path.join(dev_usb, f"{int(busnum):03d}", f"{int(devnum):03d}")
    for i in range(3):
        fd = -1
        try:
            fd = os.open(node, os.O_WRONLY)
            fcntl.ioctl(fd, USBDEVFS_RESET, 0)
            return
        except OSError as e:
            if not _is_transient(e) or i == 2:
                raise
            time.sleep(backoff * (i + 1))
        finally:
            if fd >= 0:
                os.close(fd)


def reset_dongle(dongle, sysfs_usb=SYSFS_USB_DEVICES, sysfs_devices=SYSFS_DEVICES,
                 dev_usb=DEV_BUS_USB, extra_ids=None, hold=1.0, backoff=0.5,
                 settle_timeout=8.0, poll_interval=0.25):
    """Escalate through reauthorize -> port-cycle -> usb-reset. Returns (strategy, error)."""
    sysfs_name = dongle["sysfs"]
    vid, pid = dongle["vid"], dongle["pid"]
    need_driver = dongle["driver"] == "xone-dongle" or _xone_module_loaded()
    attempts = []

    strategies = (
        ("reauthorize", lambda dev_dir: _strategy_reauthorize(dev_dir, hold, backoff)),
        ("port-cycle", lambda dev_dir: _strategy_port_cycle(dev_dir, hold, backoff)),
        ("usb-reset", lambda dev_dir: _strategy_usb_reset(dev_dir, dev_usb, backoff)),
    )

    for name, fn in strategies:
        cur = _resolve_dongle(sysfs_name, vid, pid, sysfs_usb, sysfs_devices, extra_ids)
        if not cur:
            attempts.append(f"{name}: device not present")
            continue
        sysfs_name = cur["sysfs"]
        try:
            fn(cur["path"])
        except OSError as e:
            attempts.append(f"{name}: {e.strerror or e}")
            continue
        ready = _wait_ready(
            sysfs_name, vid, pid, need_driver, sysfs_usb, sysfs_devices,
            extra_ids, settle_timeout, poll_interval,
        )
        if ready:
            return name, ""
        attempts.append(f"{name}: device did not come back ready within {settle_timeout:g}s")

    # Safety net: never leave the device de-authorized.
    cur = _resolve_dongle(sysfs_name, vid, pid, sysfs_usb, sysfs_devices, extra_ids)
    if cur and _read(os.path.join(cur["path"], "authorized")) == "0":
        try:
            _write(os.path.join(cur["path"], "authorized"), "1")
        except OSError:
            pass
    return "", "; ".join(attempts)


def wait_for_stable(sysfs_usb, sysfs_devices, extra_ids, stable_for, timeout, poll_interval):
    """Wait until detected dongles remain unchanged for stable_for seconds."""
    def snapshot():
        ds = find_dongles(sysfs_usb, sysfs_devices, extra_ids)
        key = tuple((d["sysfs"], d["vid"], d["pid"], d["authorized"], d["driver"]) for d in ds)
        return ds, key

    deadline = time.monotonic() + timeout
    dongles, last = snapshot()
    since = time.monotonic()
    while time.monotonic() < deadline:
        time.sleep(poll_interval)
        dongles, cur = snapshot()
        if cur != last:
            last, since = cur, time.monotonic()
        elif time.monotonic() - since >= stable_for:
            break
    return dongles


def cmd_prepare(args):
    extra_ids = parse_extra_ids(args.extra_ids)
    if args.from_config:
        cfg = read_config(args.config)
        if cfg.get("BC250_XONE_WAKE", "1") == "0":
            return 0
        extra_ids |= parse_extra_ids(cfg.get("BC250_XONE_IDS", ""))
    prepare_dongles(
        sysfs_usb=args.sysfs_usb,
        sysfs_devices=args.sysfs_devices,
        acpi_wakeup_path=args.acpi_wakeup,
        extra_ids=extra_ids,
        quiet=args.quiet,
    )
    return 0


def cmd_resume(args):
    extra_ids = parse_extra_ids(args.extra_ids)
    # Use delay directly if very small (e.g. unit tests); otherwise settle at least 1.5s.
    stable_for = args.delay if args.delay < 1.5 else max(args.delay, 1.5)
    timeout = max(args.delay + 8.0, stable_for + args.poll_interval)
    if args.delay >= 1.5:
        timeout = max(args.delay + 8.0, 10.0)
    dongles = wait_for_stable(
        args.sysfs_usb, args.sysfs_devices, extra_ids, stable_for, timeout, args.poll_interval
    )
    if not dongles:
        return 0

    dmesg_text = _read_dmesg_since_mark(args.dmesg_file) if args.mode == "auto" else ""
    for d in dongles:
        reason = ""
        if args.mode == "always":
            reason = "configured always"
        elif args.mode == "auto":
            if d["authorized"] != "1":
                reason = "not authorized"
            elif d["driver"] != "xone-dongle":
                reason = f"driver is '{d['driver'] or 'none'}'"
            elif _has_resume_error(dmesg_text, d["sysfs"]):
                reason = "resume error in kernel log"

        if reason:
            strategy, err = reset_dongle(
                d,
                sysfs_usb=args.sysfs_usb,
                sysfs_devices=args.sysfs_devices,
                dev_usb=args.dev_usb,
                extra_ids=extra_ids,
                hold=args.hold,
                backoff=min(args.hold, 0.5) if args.hold > 0 else 0.0,
                settle_timeout=args.settle_timeout,
                poll_interval=args.poll_interval,
            )
            if strategy:
                print(f"xone: reset {d['vid']}:{d['pid']} at {d['sysfs']} via {strategy} ({reason})")
            else:
                print(f"xone: failed to reset {d['vid']}:{d['pid']} at {d['sysfs']} ({reason}): {err}")
        else:
            print(f"xone: {d['vid']}:{d['pid']} at {d['sysfs']} healthy after resume (xone-dongle bound)")

    # Re-arm autosuspend/wakeup/ACPI after any reset or re-enumeration.
    prepare_dongles(
        sysfs_usb=args.sysfs_usb,
        sysfs_devices=args.sysfs_devices,
        acpi_wakeup_path=args.acpi_wakeup,
        extra_ids=extra_ids,
        quiet=True,
    )
    return 0


def cmd_reset(args):
    extra_ids = parse_extra_ids(args.extra_ids)
    dongles = find_dongles(args.sysfs_usb, args.sysfs_devices, extra_ids)
    if not dongles:
        print("xone: no Xbox Wireless Adapter detected")
        return 0
    failed = False
    for d in dongles:
        strategy, err = reset_dongle(
            d,
            sysfs_usb=args.sysfs_usb,
            sysfs_devices=args.sysfs_devices,
            dev_usb=args.dev_usb,
            extra_ids=extra_ids,
            hold=args.hold,
            backoff=min(args.hold, 0.5) if args.hold > 0 else 0.0,
            settle_timeout=args.settle_timeout,
            poll_interval=args.poll_interval,
        )
        if strategy:
            print(f"xone: reset {d['vid']}:{d['pid']} at {d['sysfs']} via {strategy}")
        else:
            print(f"xone: failed to reset {d['vid']}:{d['pid']} at {d['sysfs']}: {err}")
            failed = True
    prepare_dongles(
        sysfs_usb=args.sysfs_usb,
        sysfs_devices=args.sysfs_devices,
        acpi_wakeup_path=args.acpi_wakeup,
        extra_ids=extra_ids,
        quiet=True,
    )
    return 1 if failed else 0


def cmd_status(args):
    extra_ids = parse_extra_ids(args.extra_ids)
    dongles = find_dongles(args.sysfs_usb, args.sysfs_devices, extra_ids)
    if not dongles:
        print("Xbox adapter: not detected")
        return 0
    for d in dongles:
        drv = d["driver"] or "no driver"
        if d["controller_class"] == "0x0c0330":
            port = "USB 3.0 xHCI"
        elif d["controller_class"]:
            port = f"WARNING: {_controller_label(d['controller_class'])} — move to a blue USB 3.0 port"
        else:
            port = "unknown USB controller"

        chain = wake_chain(d["path"], args.sysfs_devices)
        if not chain:
            wake_state = "unknown"
        elif all(state == "enabled" for _, _, state in chain):
            wake_state = "enabled"
        elif any(state == "enabled" for _, _, state in chain):
            wake_state = "partial"
        else:
            wake_state = "disabled"

        autosuspend = "off" if d["power_control"] == "on" else "on"
        print(
            f"Xbox adapter: {d['vid']}:{d['pid']} at {d['sysfs']} "
            f"({drv}, {port}, wake {wake_state}, autosuspend {autosuspend})"
        )
    return 0


def _add_common_args(p):
    p.add_argument("--sysfs-usb", default=SYSFS_USB_DEVICES)
    p.add_argument("--sysfs-devices", default=SYSFS_DEVICES)
    p.add_argument("--extra-ids", default="")


def build_parser():
    parser = argparse.ArgumentParser(description="BC-250 Xbox Wireless Adapter (xone) wake helper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_prep = sub.add_parser("prepare", help="Disable autosuspend and arm USB/ACPI wake")
    _add_common_args(p_prep)
    p_prep.add_argument("--acpi-wakeup", default=PROC_ACPI_WAKEUP)
    p_prep.add_argument("--from-config", action="store_true")
    p_prep.add_argument("--config", default=CONFIG_PATH)
    p_prep.add_argument("--quiet", action="store_true")
    p_prep.set_defaults(func=cmd_prepare)

    p_res = sub.add_parser("resume", help="Check/reset adapter after wake and re-arm wake")
    _add_common_args(p_res)
    p_res.add_argument("--mode", choices=("auto", "always", "never"), default="auto")
    p_res.add_argument("--delay", type=float, default=2.0)
    p_res.add_argument("--dev-usb", default=DEV_BUS_USB)
    p_res.add_argument("--acpi-wakeup", default=PROC_ACPI_WAKEUP)
    p_res.add_argument("--dmesg-file", default=None)
    p_res.add_argument("--poll-interval", type=float, default=0.25)
    p_res.add_argument("--hold", type=float, default=1.0)
    p_res.add_argument("--settle-timeout", type=float, default=8.0)
    p_res.set_defaults(func=cmd_resume)

    p_rst = sub.add_parser("reset", help="Soft-reset detected adapters immediately")
    _add_common_args(p_rst)
    p_rst.add_argument("--dev-usb", default=DEV_BUS_USB)
    p_rst.add_argument("--acpi-wakeup", default=PROC_ACPI_WAKEUP)
    p_rst.add_argument("--poll-interval", type=float, default=0.25)
    p_rst.add_argument("--hold", type=float, default=1.0)
    p_rst.add_argument("--settle-timeout", type=float, default=8.0)
    p_rst.set_defaults(func=cmd_reset)

    p_st = sub.add_parser("status", help="Print concise adapter status lines")
    _add_common_args(p_st)
    p_st.set_defaults(func=cmd_status)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
