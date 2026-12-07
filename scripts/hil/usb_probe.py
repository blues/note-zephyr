#!/usr/bin/env python3
"""Read the host MCU's USB and clock registers over SWD, to find out why it is
not enumerating. Knows the Cygnet (STM32L433) and the Swan (STM32L4R5).

The HIL console is the board's own USB CDC ACM device, so when USB fails to
come up the board has no way to say why -- ``usb_dc_stm32`` reports the failure
with ``LOG_ERR`` to a console that does not exist. This reaches around that by
reading the peripheral registers directly through the OpenOCD GDB server the
reservation already exposes, which needs no firmware change and no extra port.

Halting the core to read memory is what wedges a Notestation, so this always
resets the target back to running afterwards, including on failure.

On a station with no MCU debug probe, nothing can read the registers. The
script then says so and exits 0, so that it does not hide the real failure.

Usage:
    usb_probe.py --board cygnet --reservation-dir "$NS_RESERVATION_DIR" \
        [--elf path/to.elf]
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys

from notestation_flash import find_gdb, openocd_reset_run, read_reservation

REGISTERS: dict[str, list[tuple[str, int]]] = {
    # STM32L433. Addresses and bits from RM0394 and stm32l433xx.h. The USB FS
    # device registers are 16 bits wide in 32-bit slots.
    "cygnet": [
        ("PWR_CR2",      0x40007004),  # bit 10 USV: VDDUSB supply valid
        ("RCC_APB1ENR1", 0x40021058),  # bit 26 USBFSEN, bit 24 CRSEN
        ("RCC_CRRCR",    0x40021098),  # bit 0 HSI48ON, bit 1 HSI48RDY
        ("RCC_CCIPR",    0x40021088),  # bits 27:26 CLK48SEL
        ("CRS_CR",       0x40006000),  # bit 5 CEN, bit 6 AUTOTRIMEN
        ("USB_CNTR",     0x40006840),  # bit 1 PDWN, bit 0 FRES
        ("USB_ISTR",     0x40006844),
        ("USB_FNR",      0x40006848),  # bits 10:0 FN, bit 13 LCK
        ("USB_DADDR",    0x4000684C),  # bit 7 EF, bits 6:0 ADD
        ("USB_BCDR",     0x40006858),  # bit 15 DPPU: D+ pull-up
    ],
    # STM32L4R5. Addresses and bits from RM0432.
    "swan_r5": [
        ("PWR_CR2",     0x40007004),  # bit 10 USV: VDDUSB supply valid
        ("RCC_CRRCR",   0x40021098),  # bit 0 HSI48ON, bit 1 HSI48RDY
        ("RCC_CCIPR",   0x40021088),  # bits 27:26 CLK48SEL
        ("OTG_GOTGCTL", 0x50000000),
        ("OTG_GAHBCFG", 0x50000008),
        ("OTG_GCCFG",   0x50000038),  # bit 16 PWRDWN, bit 21 VBDEN
        ("OTG_DCFG",    0x50000800),
        ("OTG_DCTL",    0x50000804),  # bit 1 SDIS: soft disconnect
        ("OTG_DSTS",    0x50000808),
    ],
}


def decode(name: str, value: int) -> str:
    """Return a human-readable note for the bits that decide enumeration."""
    if name == "PWR_CR2":
        return "VDDUSB " + ("ENABLED" if value & (1 << 10) else "DISABLED <-- USB cannot work")
    if name == "RCC_APB1ENR1":
        usb = "USB clock on" if value & (1 << 26) else "USB clock OFF <-- driver never started"
        crs = "CRS clock on" if value & (1 << 24) else "CRS clock off"
        return f"{usb}, {crs}"
    if name == "RCC_CRRCR":
        on = "on" if value & 1 else "OFF"
        ready = "ready" if value & (1 << 1) else "NOT READY"
        flag = "" if (value & 0b11) == 0b11 else "  <-- HSI48 is the USB 48MHz source"
        return f"HSI48 {on}, {ready}{flag}"
    if name == "RCC_CCIPR":
        sel = (value >> 26) & 0b11
        return f"CLK48SEL={sel} ({['HSI48', 'PLLSAI1', 'PLL', 'MSI'][sel]})"
    if name == "OTG_GCCFG":
        pwrdwn = "powered" if value & (1 << 16) else "POWERED DOWN <-- transceiver off"
        vbden = "VBUS-sensing on" if value & (1 << 21) else "VBUS-sensing off"
        return f"transceiver {pwrdwn}, {vbden}"
    if name == "OTG_DCTL":
        return "pull-up " + ("SOFT-DISCONNECTED <-- host cannot see the device"
                             if value & (1 << 1) else "connected")
    if name == "OTG_DSTS":
        return f"suspended={bool(value & 1)}, enumerated_speed={(value >> 1) & 0b11}"
    if name == "CRS_CR":
        # Zephyr does not turn the CRS on for STM32L4, so "off" is normal.
        cen = "on" if value & (1 << 5) else "off"
        trim = "on" if value & (1 << 6) else "off"
        return f"CRS counter {cen}, auto-trim {trim}"
    if name == "USB_CNTR":
        if value & 0b11:
            return ("POWERED DOWN or HELD IN RESET <-- transceiver off"
                    f" (PDWN={bool(value & 2)}, FRES={bool(value & 1)})")
        return "transceiver powered, out of reset"
    if name == "USB_FNR":
        locked = "locked to host SOF" if value & (1 << 13) else "NOT locked to host SOF"
        return f"frame {value & 0x7FF}, {locked}"
    if name == "USB_DADDR":
        enabled = "enabled" if value & (1 << 7) else "DISABLED"
        addr = value & 0x7F
        note = "host has enumerated it" if addr else "no address <-- not enumerated"
        return f"function {enabled}, address {addr} ({note})"
    if name == "USB_BCDR":
        return "D+ pull-up " + ("connected" if value & (1 << 15)
                                else "OFF <-- host cannot see the device")
    return ""


def probe(gdb: str, registers: list[tuple[str, int]], hostname: str, port: int,
          elf: str | None) -> bool:
    command = [
        gdb, "--batch", "--nx",
        "-ex", "set confirm off",
        "-ex", "set pagination off",
        "-ex", f"target extended-remote {hostname}:{port}",
        # Do not reset: the point is to see the state the running firmware left
        # the peripheral in.
        "-ex", "monitor halt",
        "-ex", "info registers pc",
    ]
    for name, addr in registers:
        command += ["-ex", f'printf "REG {name} = 0x%08x\\n", *(unsigned int *){addr:#x}']
    command += ["-ex", "detach"]
    if elf:
        command.append(elf)

    print(f"Probing USB registers via GDB at {hostname}:{port}", flush=True)
    result = subprocess.run(command, capture_output=True, text=True)
    output = result.stdout + result.stderr
    print(output, flush=True)

    values = dict(re.findall(r"REG (\S+) = (0x[0-9a-fA-F]+)", output))
    if not values:
        print("error: no registers were read; the probe tells us nothing",
              file=sys.stderr)
        return False

    print("\n--- decoded ---", flush=True)
    for name, _ in registers:
        raw = values.get(name)
        if raw is None:
            continue
        note = decode(name, int(raw, 16))
        print(f"  {name:<12} {raw}  {note}", flush=True)
    return True


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--board", required=True, choices=sorted(REGISTERS),
                        help="Zephyr board name, which sets the register map")
    parser.add_argument("--reservation-dir", required=True)
    parser.add_argument("--elf", default=None,
                        help="optional ELF, so GDB can symbolise the PC")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    resv = read_reservation(args.reservation_dir)
    if resv.gdb_port is None:
        print(f"usb_probe: skipped. The reservation on {resv.hostname} has no "
              "host_mcu debug server (station tag mcu_debugger), so nothing "
              "can read the USB registers.", flush=True)
        return 0

    gdb = find_gdb()
    if not gdb:
        print("error: no arm-zephyr-eabi-gdb on PATH", file=sys.stderr)
        return 1

    try:
        ok = probe(gdb, REGISTERS[args.board], resv.hostname, resv.gdb_port,
                   args.elf)
    finally:
        # Always leave the core running, whatever the probe did. A halted MCU
        # presents no USB device, which makes the station unreservable for
        # everyone -- see docs/hil-testing.md.
        openocd_reset_run(resv.hostname, resv.telnet_port)

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
