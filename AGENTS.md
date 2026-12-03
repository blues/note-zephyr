# AGENTS.md

Guidance for AI coding agents writing Zephyr applications that use this west
module to talk to a Blues Notecard. To change the module itself, see
[Working on this repository](#working-on-this-repository).

- Module: `note-zephyr`, enabled with `CONFIG_BLUES_NOTECARD`. It wraps
  [note-c](https://github.com/blues/note-c), so you call note-c's C API after
  `#include <note.h>`.
- Prefer retrieval to memory. Take every request, argument and response field
  name from the Notecard API reference or the Blues Expert MCP below, never
  from training data.

## Install

Add the module to your west manifest. `submodules: true` is required, because
note-c is a submodule. Then run `west update`.

```yaml
    - name: note-zephyr
      path: modules/note-zephyr
      revision: main
      submodules: true
      url: https://github.com/blues/note-zephyr
```

Enable it in `prj.conf`:

```ini
CONFIG_NEWLIB_LIBC=y
CONFIG_BLUES_NOTECARD=y
CONFIG_BLUES_NOTEHUB_PRODUCT_UID="" # ask the user for their Notehub project's ProductUID
```

## Initialize

There is no init call. The module reads your devicetree, starts the
transport, and registers note-c's memory, timing, mutex and logging hooks at
boot, so call requests from `main()` directly. Add one node with
`compatible = "blues,notecard"` to an overlay (`app.overlay` or
`boards/<board>.overlay`). The parent bus picks the transport. Use one node,
I2C or UART, not both. `feather_i2c` and `feather_serial` are the Feather
header labels on Swan; use your board's I2C or UART node otherwise.

```dts
/* I2C */
&feather_i2c {
	status = "okay";

	notecard@17 {
		compatible = "blues,notecard";
		reg = <0x17>;
		status = "okay";
	};
};
```

```dts
/* Serial: Notecard's main UART, fixed at 9600 */
&feather_serial {
	status = "okay";
	current-speed = <9600>;

	notecard {
		compatible = "blues,notecard";
		status = "okay";
	};
};
```

## Requests and commands

- `NoteNewRequest("name")` builds a `req`. Notecard always answers it. Send it
  with `NoteRequestResponse(req)` to read the reply, or `NoteRequest(req)`
  when success or failure is all you need.
- `NoteNewCommand("name")` builds a `cmd`. Notecard sends no reply, by design,
  so nothing reports whether it took effect. Send it with `NoteRequest(cmd)`,
  which can return `true` even when sending failed, and use a `cmd` only when
  no one needs the result.
- Add arguments with `JAddStringToObject()`, `JAddNumberToObject()`,
  `JAddBoolToObject()` and `JAddObjectToObject()`.
- Both send calls free the request. Never use or free it afterwards.
- `NoteRequest()` returns `false` if allocation fails or the reply has an
  `err` field. Check a reply from `NoteRequestResponse()` with
  `NoteResponseError(rsp)`, which is also `true` for `NULL`, then free it with
  `NoteDeleteResponse(rsp)`.

## Common calls

Point Notecard at a Notehub project and set how often it syncs (`hub.set`):

```c
J *req = NoteNewRequest("hub.set");
if (req != NULL) {
    JAddStringToObject(req, "product", CONFIG_BLUES_NOTEHUB_PRODUCT_UID);
    JAddStringToObject(req, "mode", "periodic");
    JAddNumberToObject(req, "outbound", 60); // minutes between uploads
    NoteRequest(req);
}
```

Data sent to/from Notecard and Notehub are sent in the form of Notes (JSON
events queued in a Notefile and synced between Notecard and Notehub). First
define the Notefile with a template (`note.template`), once at startup. Its body
gives each field's type with a constant from `note.h`, such as `TFLOAT32`,
`TINT32`, `TBOOL` or `TSTRINGV`; see
[Working with Note Templates](https://dev.blues.io/notecard/notecard-walkthrough/low-bandwidth-design.md#working-with-note-templates).
Templated Notes take less memory and data, and a Notefile without a template
holds at most 100 unsynced Notes.

```c
J *tpl = NoteNewRequest("note.template");
if (tpl != NULL) {
    JAddStringToObject(tpl, "file", "sensors.qo");
    J *body = JAddObjectToObject(tpl, "body");
    if (body != NULL) {
        JAddNumberToObject(body, "temp", TFLOAT32);
        NoteRequest(tpl);
    } else {
        JDelete(tpl); // without a body, note.template clears the template
    }
}
```

Then add each Note (`note.add`), with a body that matches the template:

```c
J *req = NoteNewRequest("note.add");
if (req != NULL) {
    JAddStringToObject(req, "file", "sensors.qo");
    J *body = JAddObjectToObject(req, "body");
    if (body != NULL) {
        JAddNumberToObject(body, "temp", 21.5);
    }
    NoteRequest(req);
}
```

Read a value from a reply (`card.temp`):

```c
J *rsp = NoteRequestResponse(NoteNewRequest("card.temp"));
if (!NoteResponseError(rsp)) {
    double celsius = JGetNumber(rsp, "value");
}
NoteDeleteResponse(rsp);
```

## Don't

- Don't invent requests, arguments or response fields. If `api_docs` or the
  Notecard API reference doesn't list a name, it doesn't exist.
- Don't make up a ProductUID or repeat one through the code. Set
  `CONFIG_BLUES_NOTEHUB_PRODUCT_UID` once and ask the user for the value.
- Don't call `NoteSetFn*()` (`NoteSetFnDefault()`, `NoteSetFnI2C()`,
  `NoteSetFnSerial()` and the rest). The module registers them at boot, and
  your call replaces its hooks.
- Don't call `NoteSuspendTransactionDebug()`, `NoteResumeTransactionDebug()`
  or `NoteTurboIO()`. They are deprecated.
- Don't add `"sync": true` to every Note outside a demo. Each one requests an
  immediate sync; let `hub.set` set the upload interval.
- Don't use `env.set`; it is deprecated. Set environment variables in Notehub,
  or use `env.default` for a default value.

## Notecard API

Notecard requests change with Notecard firmware. Look up each one you use:

- Blues Expert MCP, `https://mcp.blues.io/expert/mcp` (no sign-in): read a
  request's arguments with `api_docs`, and check every request you write with
  `api_validate` before you put it in code.
- [Notecard API reference](https://dev.blues.io/api-reference/notecard-api.md),
  with one page per category, such as `card`, `hub` and `note`.

## Docs and tools

- Library guide: <https://dev.blues.io/tools-and-sdks/firmware-libraries/zephyr-library.md>.
  Any dev.blues.io page has a markdown twin: append `.md` to its URL.
- Where sources disagree, `Kconfig.notecard` and the devicetree bindings in
  `dts/bindings/modem/` decide this module's configuration, the note-c
  `note.h` header decides the C API, and the Notecard API reference decides
  request names and arguments.

## Working on this repository

Only when changing this module's own source, tests or CI:

- Follow the build and test steps in the
  [README](https://github.com/blues/note-zephyr/blob/main/README.md) and
  [docs](https://github.com/blues/note-zephyr/blob/main/docs/README.md).
  Build the examples with `west build -b swan_r5 examples/blinky`, with
  `-DDTC_OVERLAY_FILE=../overlays/i2c.overlay` or `uart.overlay`.
- `note-c` is a git submodule. Fix note-c upstream, not here.
