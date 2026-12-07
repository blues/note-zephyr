#!/usr/bin/env python3
"""Copy a Notestation console device to stdout, for twister's
``--device-serial-pty``.

Twister starts this right after its ``--flash-command`` returns, and reads
this script's stdout through a pseudo-terminal.

With ``--device-serial`` instead, twister opens the console itself, but its
``--flash-before`` path first waits for the device to appear in pyserial's
``list_ports.comports()``. A Notestation console is a symlink to a pty, which
``comports()`` never lists, so that wait always runs to its limit:
``max(10, 0.2 * --device-flash-timeout)`` seconds. An ODFU flash needs a flash
timeout of many minutes, so that wait would outlast the board's 20 s boot
delay, and twister would miss the test output.

Output only: the ztest harness never writes to the board.
"""

from __future__ import annotations

import argparse
import os
import sys
import time

import serial


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--port",
        default=os.environ.get("CONSOLE_PORT", ""),
        help="Console device to read. Defaults to CONSOLE_PORT.",
    )
    parser.add_argument("--baud", type=int, default=115200)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not args.port:
        print("error: no --port and CONSOLE_PORT is empty", file=sys.stderr)
        return 1

    out = sys.stdout.buffer
    last_error = ""
    # Twister stops this process when the test ends. Until then, reopen the
    # port if it goes away, for example when the board resets.
    while True:
        try:
            with serial.Serial(args.port, args.baud, timeout=0.5) as port:
                last_error = ""
                while True:
                    data = port.read(port.in_waiting or 1)
                    if data:
                        out.write(data)
                        out.flush()
        except serial.SerialException as exc:
            # Twister reads stderr too, so report each new error only once.
            if str(exc) != last_error:
                last_error = str(exc)
                print(f"console_relay: {exc}; retrying", file=sys.stderr, flush=True)
            time.sleep(0.5)


if __name__ == "__main__":
    sys.exit(main())
