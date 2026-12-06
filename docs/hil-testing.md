# Hardware-in-the-Loop Testing

`note-zephyr` is a Notecard driver, so most of what can go wrong in it goes
wrong against real hardware: I2C framing, transport timeouts, response parsing.
The build-only workflow catches none of that. The [HIL Tests][workflow]
workflow runs the module against a real Notecard on two
[Notestations][notestation], one with a Cygnet and one with a Swan. A
Notestation is a Raspberry Pi that tunnels a physical Notecard workstation over
the Blues Tailnet.

[workflow]: ../.github/workflows/hil-tests.yml
[notestation]: https://github.com/blues/notestation

## What runs

The workflow runs one job for each board. Each job picks its station by tags:

| Board | Station tags | Station now | How the job flashes |
|---|---|---|---|
| `cygnet` | `mcu_cygnet mcu_debugger` | `barcelona-notestation-1`: Cygnet in a Notecarrier-F v1.5, NOTE-WBEXW | Over GDB, through the MCU debug probe. Seconds. |
| `swan_r5` | `mcu_swan alt_odfu_capable` | `barcelona-notestation-2`: Swan in a Notecarrier-F v1.3, NOTE-MBGLW | Through the Notecard (ODFU), because the station has no MCU debug probe. About 1 to 1.5 minutes for each flash. |

Each job runs two stages, in order, because they fail differently:

1. **blinky smoke test.** Flashes `examples/blinky` with the I2C overlay and
   waits for `Entering main loop...` on the console. blinky only reaches that
   line after its startup `hub.set` succeeds, so this one string proves the
   whole chain — reserve, flash, boot, talk to the Notecard, console capture.
   When this fails, the problem is the plumbing, not the tests.
2. **`tests/notecard` ztest suite.** The actual assertions, run under
   [twister][twister] in `--device-testing` mode.

[twister]: https://docs.zephyrproject.org/latest/develop/test/twister.html

The suite deliberately avoids anything needing cellular or Notehub
connectivity. A test that waited for a sync would fail for reasons that have
nothing to do with this module, and a flaky HIL job gets ignored, which makes
it worse than no job at all. Every case talks to the Notecard over the local
transport and asserts on the response:

| Case | What a failure means |
|---|---|
| `test_card_version` | The transport is broken. Read this one first — if it fails, the rest will too. Asserts only that `version` comes back non-empty; `api` is not a field every Notecard firmware returns. |
| `test_consecutive_requests_are_stable` | Reads are being truncated or misaligned. Issues `card.version` three times and requires an identical answer; a bare "did it error" check would miss this. |
| `test_hub_set` | A write-path regression. Every example issues `hub.set` at startup, so this breaks all of them. |
| `test_note_add_queues_locally` | Nested request bodies are mishandled. Queues to `hil.qo` without syncing. |
| `test_unknown_request_returns_error` | Errors are being swallowed. Without this, every case above could pass against a transport that silently dropped failures. |

## Running it

The workflow runs on PRs and pushes to `main` — see
[When it runs](#when-it-runs). To run it by hand, use the Actions tab or:

```bash
gh workflow run hil-tests.yml --repo blues/note-zephyr
```

Inputs:

| Input | Default | Notes |
|---|---|---|
| `board` | `both` | `cygnet` or `swan_r5` runs only that board's job. |
| `cygnet_notestation` | *(empty)* | A specific hostname for the Cygnet job, e.g. `barcelona-notestation-1`. Overrides the tags `mcu_cygnet mcu_debugger`. |
| `swan_notestation` | *(empty)* | A specific hostname for the Swan job, e.g. `barcelona-notestation-2`. Overrides the tags `mcu_swan alt_odfu_capable`. |
| `console_env` | `NS_HOST_MCU_USB` | Which reserved device carries the Zephyr console — see below. |
| `zephyr_version` | `v4.4.0` | Pinned rather than tracking `main`, so a HIL failure means a note-zephyr regression rather than Zephyr drift. |

## The console device

`cygnet.dts` and `swan_r5.dts` put both `zephyr,console` and
`zephyr,shell-uart` on `lpuart1`, a hardware UART on the Feather header. That
would be the nicer console to use — it survives a reset and never
re-enumerates — but **the Notestations do not wire it**.
`barcelona-notestation-1` exposes only `host_mcu_usb` and `notecard_usb`, and
`barcelona-notestation-2` adds only `notecard_aux_uart`. On both,
`NS_HOST_MCU_UART0` and `NS_HOST_MCU_UART1` are empty. `note-c`'s HIL workflow
uses `host_mcu_usb` for the same reason.

So both HIL builds apply this repo's [`notestation`](../snippets/notestation)
snippet, which moves the console onto the host MCU's native USB —
`required_snippets` in `testcase.yaml` for the suite, `-S notestation` for the
blinky build. It is provided by the module via `snippet_root` in
`zephyr/module.yml`, so it resolves by name in any west workspace that includes
note-zephyr, with no path arguments. It brings in the USB device stack and
initialises CDC ACM at boot, so no application code changes. `cygnet.dts`
leaves the Cygnet's USB peripheral off, so the snippet's
`boards/cygnet.overlay` turns it on, with HSI48 as its 48 MHz clock.
`swan_r5.dts` turns the Swan's USB controller on already.

It deliberately uses the *legacy* `CONFIG_USB_DEVICE_STACK`. On the Swan, a
new-stack build links cleanly and then never enumerates, and since the console
*is* the USB device that failed, the board says nothing about why — it presents
to CI as a Notestation fault. `cygnet.yaml` at `v4.4.0` declares neither stack;
the legacy `usb_dc_stm32` driver runs the Cygnet's USB FS device peripheral,
and this workflow tests that on hardware. See
[the snippet's README](../snippets/notestation/README.md).

That buys a working console at the cost of a soft-USB device, which needs these
things to be true:

- **`--flash-before`.** Twister's default is to open the serial port *before*
  flashing, which is right for a hardware UART but wrong here: flashing tears
  the USB endpoint down underneath an open handle. This is the flicker class
  `note-c`'s workflow documents at length.
- **The flash script waits for the device to return.** The reader opens the
  port straight after the flash command exits, so `notestation_flash.py` polls
  until the reservation's symlink is back *and* can be opened. Existence alone
  is not enough — the symlink can reappear before the endpoint accepts an open.
- **The flash script discards the old firmware's output.** See
  [Old output on the console](#old-output-on-the-console).
- **`CONFIG_BOOT_DELAY=20000`**, set by the snippet. Otherwise the board can
  emit the ztest banner into a port nobody is reading yet, and twister waits
  for output that has already gone.
- **Twister reads through `scripts/hil/console_relay.py`**, passed to
  `--device-serial-pty`, not through `--device-serial`. With `--device-serial`,
  twister's `--flash-before` path first waits for the port to show in
  pyserial's `list_ports.comports()`. That never lists a Notestation pty, so
  the wait always runs to its cap of `max(10, 0.2 * --device-flash-timeout)`
  seconds. The Swan job's ODFU flash needs a flash timeout of 900 s, so that
  cap is 180 s, far past the boot delay. Twister starts the relay as soon as the
  flash command returns.

### Old output on the console

The reservation's console is a pty that `notestation-client` keeps open for the
whole reservation. Output that nobody reads stays in the tunnel, also across a
flash. pyserial clears the local pty when it opens the port, but output that is
still on its way from the station can arrive after that, and a reader that does
not clear the port gets all of it. Without care, the smoke test could match an
old blinky's `Entering main loop...`, or twister could parse an earlier run's
ztest summary, and pass on a board that never ran the new image.

So `notestation_flash.py` resets the MCU after each flash, and after the port
comes back, it reads and discards what is there until the port is quiet for
1 s (5 s at most). The new image is then still in its 20 s boot delay, so all
that this discards is old output. The script prints each discarded line with an
`[old]` prefix, which shows what the board ran before.

If the selected device is empty on the reserved Notestation, the workflow fails
immediately and prints every `NS_*` device the reservation *did* expose, so a
station wired differently is a one-input fix rather than a mystery. That is much
better than the alternative: a run that reserves, flashes, then hangs on a
silent port until the job timeout.

If a Notestation ever does wire `lpuart1` through to the Pi, that is the better
console: set `console_env` to the matching `NS_HOST_MCU_UART*`, drop
`--flash-before` and the `notestation` snippet, and the soft-USB machinery above
becomes unnecessary.

## Running the suite locally

You need Tailnet access, `pyserial`, and `notestation-client` on `PATH`:
v3.9.0 or later for the Cygnet, and v3.10.0 or later for the Swan's ODFU flash.
The commands below are for the Cygnet. For the Swan, use `-p swan_r5`, the tags
`mcu_swan,alt_odfu_capable`, and `--device-flash-timeout 900`.

```bash
# Reserve. --detach returns at the grant, and a background process holds the
# reservation until the release.
RESV_DIR=$(notestation-client reserve --tags mcu_cygnet,mcu_debugger --detach --json \
  | jq -r .reservation_dir)

# Build, then run against the hardware. Run these from the west topdir, not
# from the note-zephyr directory, and adjust -T and the script paths to match.
# -W is required: the notestation snippet uses the legacy USB device stack,
# whose deprecated macros cannot be demoted below -Werror. See
# snippets/notestation/README.md.
west twister -p cygnet -T tests \
  --fixture notecard_i2c --build-only -W -O twister-out

export NS_HOSTNAME=$(jq -r .hostname "$RESV_DIR/reservation.json")
export CONSOLE_PORT="$RESV_DIR/host_mcu_usb"

# -W must match the --build-only invocation above. Twister compares the
# resulting Kconfig, and a mismatch in CONFIG_COMPILER_WARNINGS_AS_ERRORS makes
# cmake reconfigure and rebuild -- which --test-only should never do, and which
# eats the test's time budget before the board is ever flashed.
west twister -p cygnet -T tests \
  --fixture notecard_i2c --test-only --no-clean -W -O twister-out \
  --device-testing \
  --device-serial-pty "$PWD/scripts/hil/console_relay.py,--port,$CONSOLE_PORT" \
  --device-flash-timeout 120 \
  --flash-before \
  --flash-command "$PWD/scripts/hil/notestation_flash.py"

notestation-client release --notestation "$NS_HOSTNAME"
```

Note the `--fixture notecard_i2c`: without it twister builds the suite but
skips executing it, because `testcase.yaml` declares that fixture. Building
without the flag is a useful compile check on its own.

## How the pieces fit

Twister cannot flash a board it cannot see, and the board is on the far end of
a Tailnet tunnel. Two hooks bridge that:

- **`scripts/hil/notestation_flash.py`** is passed to twister's
  `--flash-command`. Twister calls it with `--build-dir`. The script picks the
  flash path from `reservation.json`:
  - With a `host_mcu` debug server (the Cygnet station), it flashes
    `<build-dir>/zephyr/zephyr.elf` over GDB to the OpenOCD instance the
    Notestation runs for the reservation, on the `gdb_port` it finds in
    `reservation.json`. Then it resets the MCU over OpenOCD's telnet port.
  - With no MCU debugger (the Swan station), it runs `notestation-client flash`
    with `<build-dir>/zephyr/zephyr.bin`. The client sends the image through
    the Notecard, which programs the MCU over the Notecarrier's ALT DFU wiring
    (ODFU). This needs `notestation-client` v3.10.0 or later, and only the
    reservation's Notecard port. Then the script resets the MCU with
    `notestation-client reset --host-mcu`, so that the boot delay starts at a
    time the script knows.

  Both paths then wait for the console and discard old output (see
  [The console device](#the-console-device)).

  On the debugger path, the script deliberately does **not** use
  `notestation-client flash`. For a host MCU ELF, that command syncs the ELF to
  the Notestation over SSH first:

  ```
  ssh to barcelona-notestation-1: handshake failed: unable to authenticate
  ```

  which needs an SSH credential a CI runner has no business holding. The GDB
  port needs nothing beyond the Tailnet connection the reservation already
  required. `note-c`'s HIL workflow flashes the same way, for the same reason.

  GDB comes from the Zephyr SDK (`arm-zephyr-eabi-gdb`) — a plain `gdb` cannot
  flash an ARM target. `action-zephyr-setup` neither puts the toolchain on
  `PATH` nor exports `ZEPHYR_SDK_INSTALL_DIR`, so the script also searches the
  usual SDK install roots. The script requires GDB to report `Transfer rate`
  before calling the flash a success, because GDB can exit 0 having written
  nothing.
- **`--device-serial-pty`** runs `scripts/hil/console_relay.py`, which copies
  the reservation's PTY symlink to twister, with `--flash-before` so nothing
  holds the port open across the flash. See
  [The console device](#the-console-device) for why that combination is
  required.

`scripts/hil/console_expect.py` handles the smoke test, which is an ordinary
application rather than a test binary and so has no twister harness. It exits
non-zero on a timeout and fails fast if a `<err>` line or a Zephyr fatal shows
up before the expected string.

Its failure patterns name the fatal banners individually rather than matching
the row of asterisks Zephyr wraps them in. Zephyr uses that same framing for
ordinary notices — `***** delaying boot 3000ms (per build configuration) *****`
appears on every boot, because the snippet sets `CONFIG_BOOT_DELAY` — so a
pattern of just `***** ` fails every healthy run.

## Why the console needs a specific USB VID/PID

A Notestation names its serial devices with a udev rule that matches on USB
**VID/PID**, and the server then opens the resulting node by name:

```
SUBSYSTEM=="tty", ATTRS{idVendor}=="30a4", ATTRS{idProduct}=="0003", \
  MODE="0666", SYMLINK+="<hostname>_mcu_usb"
```

The [notestation repo's `ADMIN.md`][admin] maps `mcu_usb` on a Cygnet to
`30a4:0003`, and also to `30a4:0004` on a station with no Starnote (`0004` is
the Starnote's PID). On a Swan it maps `mcu_usb` to `0483:5740` (ST's Virtual
COM Port) and `30a4:0002`. Zephyr defaults to `2fe3:0100`, which matches none
of them.

[admin]: https://github.com/blues/notestation/blob/main/notestation/ADMIN.md

The failure this produces is badly disguised. The board enumerates perfectly --
the host assigns it a device address and keeps sending it SOF packets -- it is
simply never *named*. `/dev/<hostname>_mcu_usb` is never created, the server's
`os.OpenFile` fails with `ENOENT` on every reconnect, the client never receives
its `deviceReadyByte`, and the reservation's `host_mcu_usb` symlink never comes
back. From CI it looks exactly like a Notestation fault, and a fresh
reservation *does* have the symlink -- because until we flash, the board is
still running whatever firmware was on it before, whose VID/PID does match.

So the [`notestation`](../snippets/notestation) snippet sets
`CONFIG_USB_DEVICE_VID=0x30A4`, and its `boards/cygnet.conf` sets
`CONFIG_USB_DEVICE_PID=0x0003`, which works with or without a Starnote.
`boards/swan_r5.conf` sets `0x0002` for a Swan.

If a station is provisioned for a different MCU, check that map before assuming
these values are right.

## Diagnosing the board itself

Because the console is the USB device under test, a board that cannot bring up
USB also cannot say why — `usb_dc_stm32` logs the failure to a console that
does not exist. `scripts/hil/usb_probe.py --board <board>` reaches around that.
It reads the USB and clock registers directly over the `gdb_port` the
reservation already exposes:

- On a Cygnet: `PWR_CR2.USV`, the USB and CRS clock enables, the HSI48 state,
  `CLK48SEL`, `USB_CNTR.PDWN`, `USB_BCDR.DPPU` (the D+ pull-up) and the
  host-assigned address in `USB_DADDR`.
- On a Swan: `PWR_CR2.USV`, the HSI48 state, `CLK48SEL`, and the OTG
  transceiver power, soft-disconnect and status registers.

It needs no firmware change, so it observes the real configuration, and it
always resets the core back to running afterwards. The workflow runs it
automatically when the smoke test fails. On a station with no MCU debugger,
such as the Swan station, nothing can read the registers, so the script says so
and exits 0.

## Recovering a halted board

A board left halted by a debugger presents no USB device at all, since the
host MCU's USB console only exists while the core is running. The Notestation
then drops the `host_mcu_usb` symlink, and `reserve_notestation` **fails for
everyone** — it waits 30s for that symlink and gives up:

```
Waiting for interface symlinks to appear...
Timed out after 30s waiting for: Host MCU USB symlink at .../host_mcu_usb
```

That is a station-wide problem, not a note-zephyr one: any workflow reserving
that Notestation hits it, including note-c's HIL job.

A halt is not the only way to get there, and not the most likely one. Firmware
whose USB VID/PID matches no udev rule on the station produces exactly the same
symptom while the core runs perfectly — see [Why the console needs a specific
USB VID/PID](#why-the-console-needs-a-specific-usb-vidpid). Run
`scripts/hil/usb_probe.py` before assuming a halt: if it reports a
host-assigned device address, the board is enumerated and naming is the
problem.

Because the action fails before exporting anything, **this workflow cannot
recover the board itself**. Recovery needs someone on the Tailnet:

```bash
# Needs notestation-client v3.9.0 or later. --detach returns at the grant: the
# client waits at most 10 s for a missing port such as host_mcu_usb.
notestation-client reserve --notestation barcelona-notestation-1 --detach
notestation-client reset --host-mcu --notestation barcelona-notestation-1
notestation-client release --notestation barcelona-notestation-1
```

The client resets the MCU through a GPIO on its reset pin when the station has
one, as the Swan station does, and over OpenOCD otherwise.
`scripts/hil/notestation_flash.py --reset-only` resets the MCU too, given a
reservation directory: over OpenOCD's telnet port when the reservation has an
MCU debugger, and with `notestation-client reset --host-mcu` when it does not.

To stop it happening in the first place, the flash script resets the target
over OpenOCD's telnet interface *after* GDB has detached, rather than relying
on `monitor reset run` inside the GDB session — what state the core is left in
when GDB disconnects depends on the OpenOCD target's gdb-detach event handling,
and leaving it halted is what causes the above.

## When it runs

| Trigger | Covers |
|---|---|
| `pull_request` against `main` | Every PR, except forks and Dependabot (see below) |
| `workflow_dispatch` | Manual runs, and re-testing a wedged station |
| `push` to `main` | Every merge, including Dependabot bumps the PR trigger skips |

Running on every PR is affordable here: the repo averages under two PRs a
month. The Cygnet job holds its Notestation for roughly five minutes. The Swan
job holds its Notestation about two minutes longer, because each of its two
flashes goes through the Notecard. The `concurrency` group cancels a PR's own
in-flight run when it is pushed to, so only distinct PRs ever queue.

### Dependabot

Dependabot PRs are skipped, and this is a stopgap rather than a decision.
GitHub runs them against a **separate Dependabot secret store**, which is empty
for this repo — so `TAILSCALE_OAUTH_*` would be blank and the job would fail on
credentials rather than on anything real. A job that is red for a bogus reason
gets ignored, which is worse than no job.

That is unfortunate, because Dependabot PRs here are `note-c` bumps, and a
`note-c` bump is the single most likely thing to break the Notecard transport.
They account for most of this repo's PRs.

To fix it properly, copy `TAILSCALE_OAUTH_CLIENT_ID`,
`TAILSCALE_OAUTH_CLIENT_SECRET`, `BLUES_NOTE_ZEPHYR_AUTOMATION_APP_ID` and
`BLUES_NOTE_ZEPHYR_AUTOMATION_PRIVATE_KEY` into **Settings → Secrets and
variables → Dependabot**, then drop the `github.actor != 'dependabot[bot]'`
clause from the job's `if:`. Until then the push-to-main run catches a bad
bump when it merges.

### Forks

Fork PRs cannot see the secrets either. The job's `if:` skips them rather than
failing, so HIL results are simply absent on fork contributions; a maintainer
can run `workflow_dispatch` against the branch if a fork PR needs the coverage.

## Credentials

Two separate things, following the pattern in
[`blues/hub`'s notestation-e2e workflow][hub-e2e] rather than the older
approach in `blues/note-c`:

[hub-e2e]: https://github.com/blues/hub/blob/master/.github/workflows/notestation-e2e.yml

| Name | Kind | Used for |
|---|---|---|
| `TAILSCALE_OAUTH_CLIENT_ID` | org secret | Joining the Blues Tailnet |
| `TAILSCALE_OAUTH_CLIENT_SECRET` | org secret | Joining the Blues Tailnet |
| `BLUES_NOTE_ZEPHYR_AUTOMATION_APP_ID` | repo **variable** | GitHub App that mints the `notestation` download token |
| `BLUES_NOTE_ZEPHYR_AUTOMATION_PRIVATE_KEY` | repo secret | Private key for that app |

The Tailscale pair is org-level, so nothing needs copying into this repo. Note
these are **not** `note-c`'s `TS_OAUTH_CLIENT_ID`/`TS_OAUTH_CLIENT_SECRET` —
those are repo-local to note-c, and using those names here yields an empty
value and an `OAuth identity empty` failure.

`notestation-client` ships from the private `blues/notestation` repo. Rather
than a long-lived PAT, the workflow mints a short-lived token with
`actions/create-github-app-token`, scoped to `owner: blues` and
`repositories: notestation`. The app id is a *variable* rather than a secret
because it is not sensitive.

For that to work, the note-zephyr automation GitHub App has to be **installed
on `blues/notestation` with contents read access**. If it is not, the
`Generate GitHub App token` step fails immediately — that is the signal to ask
whoever administers the Blues GitHub Apps to grant it, the same grant
`BLUES_HUB_AUTOMATION_APP_ID` already has.
