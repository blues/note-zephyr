#!/usr/bin/env python3
"""Flash a twister-built Zephyr image onto a Notestation-hosted host MCU.

Twister calls this through its ``--flash-command`` hook, which passes
``--build-dir <dir>`` and, when a hardware map is in use, ``--board-id <id>``.
We ignore the board id: the Notestation reservation already identifies the
hardware, and with ``--device-serial-pty`` (rather than a hardware map) twister
has no id to pass anyway.

The flash path depends on what ``reservation.json`` offers:

- **A ``host_mcu`` debug server** (station tag ``mcu_debugger``). Load
  ``zephyr.elf`` over GDB to the OpenOCD instance on the station, at the
  ``gdb_port`` from ``reservation.json``. ``notestation-client flash`` would
  copy the ELF to the station over SSH first, and a CI runner has no SSH
  credential. note-c's HIL workflow flashes the same way.
- **No MCU debugger.** Run ``notestation-client flash`` with ``zephyr.bin``.
  The client sends the image through the Notecard, which programs the MCU over
  the Notecarrier's ALT DFU wiring (ODFU, station tag ``alt_odfu_capable``).
  This path uses only the reservation's Notecard port, so it needs no SSH. It
  takes minutes, not seconds, and needs notestation-client v3.10.0 or later.

Either path then resets the MCU, waits for its USB console to come back, and
discards the old firmware's output that the console tunnel kept.
"""

from __future__ import annotations

import argparse
import json
import os
import select
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import NamedTuple

# Printed by GDB after a successful `load`. Its absence means nothing was
# written, even when GDB itself exits cleanly.
LOAD_SUCCESS_MARKER = "Transfer rate"

# On barcelona-notestation-2, ODFU moved a 730 KB image in about 9 minutes, and
# the 72 KB blinky image in 90 s. The HIL images are under 100 KB, so this is a
# wide margin.
DEFAULT_ODFU_TIMEOUT = 900.0

# Limits for drain_stale_output(). After a reset, the image prints only its
# "delaying boot" line until the 20 s CONFIG_BOOT_DELAY that the notestation
# snippet sets has passed. Port re-enumeration (up to 4.5 s measured) plus
# DRAIN_LIMIT must stay well under that delay, or the drain would discard the
# new image's real output.
DRAIN_QUIET = 1.0
DRAIN_LIMIT = 5.0


class Reservation(NamedTuple):
    hostname: str
    # None when the station has no MCU debug probe.
    gdb_port: int | None
    telnet_port: int


def find_gdb() -> str | None:
    """Locate an ARM-capable GDB.

    A plain `gdb` cannot debug an ARM target, so use the one the Zephyr SDK
    ships. It is normally on PATH after the SDK is set up; fall back to walking
    the SDK directory when it is not.
    """
    found = shutil.which("arm-zephyr-eabi-gdb")
    if found:
        return found

    # action-zephyr-setup neither puts the toolchain on PATH nor exports
    # ZEPHYR_SDK_INSTALL_DIR, so look where SDKs actually land.
    roots: list[Path] = []

    sdk = os.environ.get("ZEPHYR_SDK_INSTALL_DIR")
    if sdk:
        roots.append(Path(sdk))

    # action-zephyr-setup extracts to <base-path>/zephyr-sdk, and base-path
    # defaults to the workspace root.
    workspace = os.environ.get("GITHUB_WORKSPACE")
    if workspace:
        roots.append(Path(workspace) / "zephyr-sdk")
    roots.append(Path.cwd() / "zephyr-sdk")

    # A locally installed SDK registers itself as a CMake package; the file
    # holds the SDK's cmake/ directory, whose parent is the SDK root.
    registry = Path.home() / ".cmake" / "packages" / "Zephyr-sdk"
    if registry.is_dir():
        for entry in sorted(registry.iterdir(), reverse=True):
            try:
                roots.append(Path(entry.read_text(encoding="utf-8").strip()).parent)
            except OSError:
                continue

    for pattern in ("zephyr-sdk-*", ".local/opt/zephyr-sdk-*"):
        roots.extend(sorted(Path.home().glob(pattern), reverse=True))
    for parent in ("/opt/toolchains", "/opt"):
        roots.extend(sorted(Path(parent).glob("zephyr-sdk-*"), reverse=True))

    # SDK 0.17 puts the toolchain at <root>/arm-zephyr-eabi/bin; SDK 1.x moved
    # it under a gnu/ directory. Try both rather than pinning to either.
    subpaths = (
        Path("arm-zephyr-eabi") / "bin" / "arm-zephyr-eabi-gdb",
        Path("gnu") / "arm-zephyr-eabi" / "bin" / "arm-zephyr-eabi-gdb",
    )

    for root in roots:
        for subpath in subpaths:
            candidate = root / subpath
            if candidate.is_file():
                return str(candidate)

    print(
        "no arm-zephyr-eabi-gdb found under: "
        + ", ".join(str(r) for r in roots),
        file=sys.stderr,
    )
    return None


def read_reservation(reservation_dir: str) -> Reservation:
    """Return the station hostname and its host MCU debug server ports."""
    path = Path(reservation_dir) / "reservation.json"
    with path.open(encoding="utf-8") as handle:
        reservation = json.load(handle)

    hostname = reservation.get("hostname")
    if not hostname:
        raise ValueError(f"{path} has no 'hostname'")

    for server in reservation.get("debug_servers") or []:
        if server.get("target") == "host_mcu":
            gdb_port = server.get("gdb_port")
            if not gdb_port:
                raise ValueError(f"{path} host_mcu debug server has no 'gdb_port'")
            telnet_port = int(server.get("telnet_port") or 0)
            return Reservation(hostname, int(gdb_port), telnet_port)

    return Reservation(hostname, None, 0)


def openocd_reset_run(hostname: str, telnet_port: int, timeout: float = 30.0) -> bool:
    """Reset the target and let it run, over OpenOCD's telnet interface.

    Done outside GDB rather than as a `monitor reset run`, because what state
    the core is left in when GDB detaches depends on the OpenOCD target's
    gdb-detach event handling. A core left halted looks exactly like a board
    whose USB never came up: no CDC ACM device, so the Notestation drops the
    host_mcu_usb symlink and even `reserve_notestation` starts failing.
    """
    if not telnet_port:
        print(
            "error: host MCU debug server exposes no telnet_port, so the core "
            "cannot be resumed after flashing",
            file=sys.stderr,
        )
        return False

    print(f"Resetting target via OpenOCD telnet {hostname}:{telnet_port}", flush=True)
    try:
        with socket.create_connection((hostname, telnet_port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            # Drain the banner and prompt before issuing anything.
            time.sleep(0.5)
            try:
                sock.recv(4096)
            except (TimeoutError, OSError):
                pass

            sock.sendall(b"reset run\n")
            time.sleep(1.0)
            try:
                reply = sock.recv(4096).decode("utf-8", errors="replace")
            except (TimeoutError, OSError):
                reply = ""
            if reply.strip():
                print(reply.strip(), flush=True)
    except OSError as exc:
        print(f"error: OpenOCD telnet reset failed: {exc}", file=sys.stderr)
        return False

    return True


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--reset-only",
        action="store_true",
        help="Reset the target and let it run, without flashing. Recovers a "
        "board left halted, which the Notestation reports as a missing "
        "host_mcu_usb device.",
    )
    parser.add_argument(
        "--build-dir",
        help="Build directory. The image is <build-dir>/zephyr/zephyr.elf for "
        "a GDB flash, and <build-dir>/zephyr/zephyr.bin for an ODFU flash.",
    )
    parser.add_argument(
        "--odfu-timeout",
        type=float,
        default=DEFAULT_ODFU_TIMEOUT,
        help="Seconds to allow `notestation-client flash` on a station with "
        "no MCU debugger.",
    )
    parser.add_argument(
        "--board-id",
        default=None,
        help="Passed by twister when a hardware map is used. Accepted and ignored.",
    )
    parser.add_argument(
        "--reservation-dir",
        default=os.environ.get("NS_RESERVATION_DIR", ""),
        help="Reservation directory holding reservation.json. Defaults to "
        "NS_RESERVATION_DIR, exported by the reserve_notestation action.",
    )
    parser.add_argument(
        "--gdb",
        default=None,
        help="GDB binary to use. Defaults to arm-zephyr-eabi-gdb from the Zephyr SDK.",
    )
    parser.add_argument(
        "--wait-for-port",
        default=os.environ.get("CONSOLE_PORT", ""),
        help="Console device to wait for, and to clear of old output, after "
        "the reset. Defaults to CONSOLE_PORT. Set empty to skip both.",
    )
    parser.add_argument(
        "--wait-timeout",
        type=float,
        default=60.0,
        help="Seconds to wait for the console device to come back.",
    )
    return parser.parse_args(argv)


def wait_for_port(path: str, timeout: float) -> bool:
    """Block until `path` exists and can be opened.

    The console is USB CDC ACM, so flashing takes the device down and the
    reservation's symlink only returns once the host MCU has re-enumerated.
    The next reader (``console_expect.py`` or ``console_relay.py``) opens the
    port right after this script exits, so returning early can fail the run
    with "Serial Device Error". Existence alone is not enough -- the symlink
    can be back before the endpoint accepts an open.
    """
    deadline = time.monotonic() + timeout
    last_error: OSError | None = None

    while time.monotonic() < deadline:
        if os.path.exists(path):
            try:
                fd = os.open(path, os.O_RDWR | os.O_NOCTTY)
            except OSError as exc:
                last_error = exc
            else:
                os.close(fd)
                return True
        time.sleep(0.5)

    if last_error is not None:
        print(
            f"error: {path} reappeared but could not be opened: {last_error}",
            file=sys.stderr,
        )
    else:
        print(
            f"error: {path} did not reappear within {timeout}s of flashing",
            file=sys.stderr,
        )

    # Whether the device was ever there distinguishes "the board is not running
    # the new firmware" from "this reservation never tunnelled that device".
    parent = Path(path).parent
    print(f"contents of {parent}:", file=sys.stderr)
    try:
        for entry in sorted(parent.iterdir()):
            target = ""
            if entry.is_symlink():
                try:
                    target = f" -> {os.readlink(entry)}"
                except OSError:
                    target = " -> (unreadable)"
            print(f"  {entry.name}{target}", file=sys.stderr)
    except OSError as exc:
        print(f"  (could not list: {exc})", file=sys.stderr)

    return False


def drain_stale_output(path: str) -> bool:
    """Read and discard the old firmware's output that the console kept.

    The reservation's console is a pty that the client keeps open, so output
    that nobody read stays in the tunnel across a flash. pyserial clears the
    local pty when it opens the port, but output that is still on its way from
    the station can arrive after that, and a reader that does not clear the
    port gets all of it. Such a reader could match an old image's lines, such
    as the summary of an earlier ztest run.

    Call this only right after a reset: the new image is then still
    in its boot delay, so all that is here is old output and, at most, the new
    image's "delaying boot" line.
    """
    stale = bytearray()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError as exc:
        print(f"error: cannot open {path} to drain it: {exc}", file=sys.stderr)
        return False

    start = last_data = time.monotonic()
    try:
        while True:
            now = time.monotonic()
            if now - last_data >= DRAIN_QUIET or now - start >= DRAIN_LIMIT:
                break
            readable, _, _ = select.select([fd], [], [], 0.1)
            if not readable:
                continue
            try:
                chunk = os.read(fd, 4096)
            except BlockingIOError:
                continue
            if chunk:
                stale += chunk
                last_data = time.monotonic()
    finally:
        os.close(fd)

    elapsed = time.monotonic() - start
    print(
        f"Discarded {len(stale)} bytes of old console output in {elapsed:.1f}s",
        flush=True,
    )
    for line in stale.decode("utf-8", errors="replace").splitlines():
        print(f"  [old] {line}", flush=True)
    if time.monotonic() - last_data < DRAIN_QUIET:
        print(
            f"warning: {path} still had data after {DRAIN_LIMIT}s, so the "
            "next reader can get old output",
            file=sys.stderr,
        )
    return True


def run_notestation_client(args: list[str], timeout: float) -> bool:
    """Run notestation-client with its output in this script's output."""
    command = ["notestation-client", *args]
    print(f"Running: {' '.join(command)}", flush=True)
    try:
        result = subprocess.run(command, timeout=timeout)
    except FileNotFoundError:
        print("error: notestation-client is not on PATH", file=sys.stderr)
        return False
    except subprocess.TimeoutExpired:
        print(f"error: notestation-client did not finish in {timeout}s", file=sys.stderr)
        return False
    if result.returncode != 0:
        print(f"error: notestation-client exited {result.returncode}", file=sys.stderr)
        return False
    return True


def flash_over_gdb(gdb: str, elf: Path, hostname: str, port: int) -> bool:
    command = [
        gdb,
        "--batch",
        "--nx",
        "-ex", "set confirm off",
        "-ex", "set pagination off",
        "-ex", f"target extended-remote {hostname}:{port}",
        "-ex", "monitor reset halt",
        "-ex", "load",
        "-ex", "detach",
        str(elf),
    ]

    print(f"Flashing {elf} via GDB to {hostname}:{port}", flush=True)

    result = subprocess.run(command, capture_output=True, text=True)
    output = result.stdout + result.stderr
    print(output, flush=True)

    if result.returncode != 0:
        print(f"error: gdb exited {result.returncode}", file=sys.stderr)
        return False

    # GDB can exit 0 having failed to write anything, so require the evidence
    # that a load actually happened.
    if LOAD_SUCCESS_MARKER not in output:
        print(
            f"error: gdb exited cleanly but never reported "
            f"{LOAD_SUCCESS_MARKER!r}, so nothing was written",
            file=sys.stderr,
        )
        return False

    return True


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if not args.reset_only and not args.build_dir:
        print("error: --build-dir is required unless --reset-only", file=sys.stderr)
        return 1

    if not args.reservation_dir:
        print(
            "error: no reservation directory. NS_RESERVATION_DIR was empty and "
            "--reservation-dir was not given -- has the reservation been made?",
            file=sys.stderr,
        )
        return 1

    try:
        resv = read_reservation(args.reservation_dir)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if resv.gdb_port is not None:
        if not args.reset_only:
            elf = Path(args.build_dir) / "zephyr" / "zephyr.elf"
            if not elf.is_file():
                print(f"error: no image to flash at {elf}", file=sys.stderr)
                return 1
            gdb = args.gdb or find_gdb()
            if gdb is None:
                print(
                    "error: no arm-zephyr-eabi-gdb on PATH and no Zephyr SDK "
                    "found. A plain gdb cannot flash an ARM target.",
                    file=sys.stderr,
                )
                return 1
            if not flash_over_gdb(gdb, elf, resv.hostname, resv.gdb_port):
                return 1

        # Always reset afterwards, including in --reset-only mode: this is
        # what gets the core running and its USB console back.
        if not openocd_reset_run(resv.hostname, resv.telnet_port):
            return 1
    else:
        print(
            f"{resv.hostname} has no MCU debugger in this reservation, so "
            "notestation-client flashes through the Notecard (ODFU)",
            flush=True,
        )
        if not args.reset_only:
            image = Path(args.build_dir) / "zephyr" / "zephyr.bin"
            if not image.is_file():
                print(f"error: no image to flash at {image}", file=sys.stderr)
                return 1
            if not run_notestation_client(
                ["flash", "--notestation", resv.hostname, "--file", str(image)],
                args.odfu_timeout,
            ):
                return 1

        # The MCU runs the new image as soon as ODFU ends, at a time this
        # script cannot see. Reset it here, so that its boot delay starts now
        # and the drain below runs before the image prints anything.
        if not run_notestation_client(
            ["reset", "--host-mcu", "--notestation", resv.hostname], 120
        ):
            return 1

    if args.wait_for_port:
        print(f"Waiting for {args.wait_for_port} to come back", flush=True)
        if not wait_for_port(args.wait_for_port, args.wait_timeout):
            return 1
        print("Console device is back", flush=True)
        if not drain_stale_output(args.wait_for_port):
            return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
