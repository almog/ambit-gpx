# POI Import/Export Implementation Plan

## Current state

- Routes: list, import, export, delete — all working via direct flash read/write.
- Waypoints (`ambit-gpx waypoints`): currently reads the "Waypoints" flash area and
  **only ever returns route start/end markers** (types 5/6). User POIs are NOT there.

## What we know from investigation

**The "Waypoints" flash area does not store user POIs.**
It holds auto-generated route start/end marker pairs (one pair per route, stored with
types 5/6). Scanning the full 16KB area with zero user POIs on the watch turned up only
stale route markers — no POI data.

**User POIs live behind dedicated NSP commands.**
openambit's protocol.h defines:
- `0x0B02`  waypoint_count
- `0x0B03`  waypoint_read
- `0x0B04`  nav_memory_delete  ← DESTRUCTIVE — only deletes waypoints, not routes
- `0x0B05`  waypoint_write

On **Ambit3 Peak fw 2.4.17** these commands behave as follows:
- `0x0B02` count  ✅  works — returns `u32` POI count
- `0x0B04` delete ✅  works — wipes all POIs (NOT routes, confirmed)
- `0x0B03` read   ❌  sr=514 for every payload format tried
- `0x0B05` write  ❌  sr=514

This matches openambit's Ambit3 driver setting `navigation_read = NULL, navigation_write = NULL`.
Nobody has reverse-engineered the Ambit3 POI protocol before.

**Other commands probed (0x0B00–0x0B2F):**
Candidates worth re-inspecting after a Suuntolink trace:
- `0x0B0B` → 53B reply (close to waypoint record size; may be "get next POI" streaming)
- `0x0B00` → 536B (bulk device state?)
- `0x0B06/07/08` → 4B each (counters?)
- `0x0B28` → 40B

**DO NOT blind-probe the command space again.** `0x0B04` was discovered this way and
accidentally deleted the test POI that was seeded on the watch.

**USB intercept infra exists:**
`usb_intercept.c` / `usb_intercept.dylib` — DYLD interposer that logs all
`IOHIDDeviceSetReport`/`GetReport` calls to `/tmp/sds_usb_trace.log`.
It was used previously to reverse-engineer the route format.

---

## Phase 1 — Capture ground truth from Suuntolink

**Goal:** obtain exact NSP command codes and payloads for POI enumerate/read/write/delete.

### 1.1 Enhance the intercept

Add millisecond timestamps to each log line (already done in `usb_intercept.c`
during this session if changes were saved; recompile otherwise).

### 1.2 Capture sessions (three separate traces)

Each session: kill SDS, start it under DYLD_INSERT_LIBRARIES, perform the action in
Suuntolink, kill SDS, copy `/tmp/sds_usb_trace.log` to a versioned file.

| Session | Watch state before | Action | Save as |
|---|---|---|---|
| A — baseline | 0 POIs | Open Suuntolink POI view, just read | `traces/session_a_read_zero.log` |
| B — create one | 0 POIs | Add one POI (e.g. `TestA @ 32.0853,34.7818`) | `traces/session_b_create_one.log` |
| C — create + delete | 0 POIs | Add two POIs, delete one | `traces/session_c_create_delete.log` |

> **If Suuntolink refuses POI operations without Movescount:** seed the POI via the
> watch UI (Navigation → POI → Current Location), then open Suuntolink just to read.
> That still gives us the read-path commands, which is enough for export-only support.

### 1.3 Decode the trace with `poc8_parse_intercept.py`

Script (already in progress / to be written) reassembles NSP packets from
`SET_REPORT`/`GET_REPORT` lines and prints a human-readable command timeline:

```
→ 0x0B02  [0 bytes]
← 0x0B02  sr=10  [4 bytes]  01 00 00 00   count=1
→ 0x0B??  [N bytes]  ...
← 0x0B??  sr=10  [55 bytes] ...
```

**Phase 1 exit criteria:** we know the exact read and write command codes plus at least
one raw payload for each direction.

---

## Phase 2 — Decode the POI binary format

1. Diff payloads between session A (0 POIs) and session B (1 POI) to isolate the record.
2. Cross-reference with openambit's `ambit_pack_waypoint_t` (55 bytes, packed):

   ```
   +0  u16  index
   +2  u16  unknown
   +4  char[16]  name
   +20 char[16]  route_name
   +36 u8×5  second, minute, hour, day, month
   +41 u16  year
   +43 i32  latitude   (×1e-7)
   +47 i32  longitude  (×1e-7)
   +51 u8   type       (movescount_waypoint_type_e, 0–33)
   +52 u8   unknown2
   +53 u8   name_count
   +54 u8   status
   ```

   The Ambit3 format is likely similar but offsets may differ.

3. Encode/decode round-trip functions in `route_format.py` (stub already added as
   `encode_pack_waypoint`/`decode_pack_waypoint` with the Ambit2 layout). Update
   offsets to match actual trace data.

4. Check-in raw captured payloads as `tests/fixtures/poi/` golden files.
   `tests/test_poi_format.py` asserts decode → re-encode is byte-identical.

---

## Phase 3 — Read path (export + list)

| Item | Where |
|---|---|
| `AmbitUSB.poi_count()` | `ambit_usb.py` — already stubbed |
| `AmbitUSB.poi_read(index)` | `ambit_usb.py` — update command code from Phase 1 |
| `USBBackend.get_pois()` | `backend_usb.py` — replace old flash-based `get_waypoints()` |
| `gpx_convert.pois_to_gpx()` | emit each POI as `<wpt>` with name, sym, time |
| CLI `ambit-gpx pois export FILE` | `cli.py` — `waypoints` becomes deprecated alias |

Delete the flash-based `decode_waypoints()` path once command-level read is confirmed
working — two paths invite confusion.

**E2E test:** `TestPOIs::test_export` — skipped unless `AMBIT_POI_TEST=1`.
Docstring explains: "seed one POI via watch UI (Navigation → POI → Current Location)
before running".

---

## Phase 4 — Write path (import)

*Only proceed if Phase 1 captures a write trace.*

| Item | Notes |
|---|---|
| `AmbitUSB.poi_write(record)` | uses command from Phase 1 |
| Understand commit sequence | look for write_start / data_tail in trace; openambit uses `0x0B1B` write_start before waypoint_write |
| Append vs. read-all-delete-write-all | check trace; if delete-required, snapshot routes first and verify count post-write |
| `USBBackend.put_poi(name, lat, lon, type)` | high-level wrapper |
| `gpx_convert.gpx_to_pois()` | read `<wpt>` elements from GPX |
| CLI `ambit-gpx pois import FILE` | |
| CLI `ambit-gpx pois delete <n>` / `--all` | |
| Capacity check | Phase 1 diff will reveal the POI limit; enforce with clear error |

**E2E test:** `TestPOIs::test_full_roundtrip` — write N POIs, read back, compare,
always teardown with `nav_memory_delete` (safe: confirmed not to touch routes).

---

## Phase 5 — Ship

- README: new `pois` section, `waypoints` deprecated
- `docs/protocol.md`: document Ambit3 POI commands and wire format, with firmware
  version and trace references (this is the permanent reverse-engineering record)
- Clean up stale `E2E Test` routes on the watch (IDs 6, 7 from failed teardowns)
- All new tests under `@pytest.mark.e2e`, consistent with existing route tests

---

## Risk register

| Risk | Impact | Mitigation |
|---|---|---|
| Suuntolink refuses POI ops without Movescount | Blocks write path | Seed via watch UI; capture read-only; ship export-only first |
| `nav_memory_delete` deletes routes under some conditions | Data loss | Always snapshot route count before/after; add pre-write assertion |
| Ambit3 POI commands differ by firmware | Protocol fragility | Document captured firmware version (`2.4.17`); firmware-gate if needed |
| Blind probing hits destructive command again | Data loss | Never probe; only issue commands observed in Suuntolink traces |

---

## Minimum viable ship

Phases 1 + 2 + 3 + half of 5 (docs + export CLI). Write support depends on Phase 1
yielding a write trace and is the only part that can be dropped without invalidating
the rest.
