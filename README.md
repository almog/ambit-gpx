# ambit-gpx

A CLI tool to manage GPS routes on Suunto Ambit watches, replacing the discontinued Movescount/Moveslink service.

Manage routes and waypoints offline **directly over USB HID** without
SuuntoLink or a cloud account. `sync-gps` downloads GPS assistance data
from Suunto unless you supply a local orbit file with `--file`.

**Supported watch:** Ambit3 Peak. Direct USB uses the Peak's device ID and
checks its known route and GPS memory layout before writing. Other Ambit3
variants are unverified.

---

## Requirements

- Python 3.10+
- [`hidapi`](https://github.com/libusb/hidapi) (installed automatically with the `usb` or `all` extras)
- macOS, Linux, or any platform with hidapi support

No Suuntolink required.

## Installation

**With [pipx](https://pipx.pypa.io/) (recommended — installs `ambit-gpx` as a standalone tool):**

```bash
pipx install "git+https://github.com/almog/ambit-gpx[usb]"
```

**With [uv](https://docs.astral.sh/uv/getting-started/installation/):**

```bash
uv tool install "git+https://github.com/almog/ambit-gpx[usb]"
```

**From source:**

```bash
git clone https://github.com/almog/ambit-gpx
cd ambit-gpx
uv sync --extra usb
```

After installing with pipx or uv tool, `ambit-gpx` is available system-wide. Replace `uv run ambit-gpx` with `ambit-gpx` in all commands below.

---

## Usage

Plug the watch in via USB.

> **macOS note:** Quit Moveslink2 and SuuntoLink before using direct USB.
> The USB backend never stops or launches other apps. If SuuntoLink already
> has the watch open, you can also use the SDS backend.

```
$ uv run ambit-gpx list
ID     Points   Name
----------------------------------------
1      334      Mont Blanc
2      847      Tour du Queyras
3      3        Test
```

The route name defaults to the track or route name, then the GPX filename stem. Use `--name` to set it explicitly:

```
$ uv run ambit-gpx import ~/Downloads/gr20_south.gpx --name "GR20 South"
Importing 'GR20 South' (612 points)...
Done. 'GR20 South' uploaded as route 4.

$ uv run ambit-gpx list
ID     Points   Name
----------------------------------------
1      334      Mont Blanc
2      847      Tour du Queyras
3      3        Test
4      612      GR20 South
```

Export a route back to GPX, or dump everything to a folder:

```
$ uv run ambit-gpx export 4 gr20.gpx
Saved 'GR20 South' → gr20.gpx (612 points)

$ uv run ambit-gpx export --all --dir ~/routes/backup
Saved 'Mont Blanc' → ~/routes/backup/Mont Blanc.gpx (334 points)
...
```

Delete by ID:

```
$ uv run ambit-gpx delete 3
Deleted route 3.
```

Files with more than 1000 points are automatically simplified (the watch limit):

```
$ uv run ambit-gpx import long_trail.gpx
Importing 'long_trail' (4312 points)...
  Simplified to 987 points (limit is 1000)
Done. 'long_trail' uploaded as route 5.
```

Preview simplification without touching the watch:

```
$ uv run ambit-gpx simplify long_trail.gpx
Original: 4312 points
Simplified: 987 points (77% reduction)
```

Export all waypoints (POIs) stored on the watch:

```
$ uv run ambit-gpx waypoints
Exported 12 waypoints → waypoints.gpx
```

Update assisted GPS data so the watch can acquire GPS faster:

```
$ uv run ambit-gpx sync-gps
GPS data updated (71426 bytes).

$ uv run ambit-gpx sync-gps
GPS data already up to date.
```

---

## Command reference

### `list`

```bash
uv run ambit-gpx list
```

Shows all routes stored on the watch, including their names and point counts.

### `import`

```bash
uv run ambit-gpx import <file.gpx>
uv run ambit-gpx import <file.gpx> --name "Custom Name"   # override name
```

- Watch limit: 50 routes, 1000 points per route.
- Route markers and standalone POIs share 250 slots. Each route needs at
  least two slots for its start and end. SDS also counts intermediate markers.
- Route names: up to 15 UTF-8 bytes over USB, 50 characters over SDS.
- USB waypoint names must be 1 to 15 printable ASCII characters.
- Files with more than 1000 points are simplified automatically.
- Import accepts one nonempty track segment or route. Split files containing
  multiple tracks, segments, or routes before importing. Empty paths and
  standalone waypoints are ignored.

### `export`

```bash
uv run ambit-gpx export <id>                        # saves to <Name>.gpx
uv run ambit-gpx export <id> my_trail.gpx           # custom filename
uv run ambit-gpx export --all --dir ./exports       # all routes to a directory
```

Generated filenames get a suffix if already taken. An explicit output path
must be unused. An incomplete export exits with a nonzero status.

### `delete`

```bash
uv run ambit-gpx delete <id>     # remove one route
uv run ambit-gpx delete --all    # remove all routes
```

Use direct USB for single-route deletion if SDS cannot supply the full
headers of remaining routes. The tool refuses to guess missing metadata.

### `simplify`

```bash
uv run ambit-gpx simplify <file.gpx>                # preview point reduction
uv run ambit-gpx simplify <file.gpx> -o out.gpx     # write simplified file
```

Preview how many points would be removed to fit the 1000-point watch limit, without connecting to the watch.
Each track segment and route is simplified separately. Both `simplify` and
`import` use elevation changes as well as turns to select points, so a
straight climb and descent can retain its summit. The output retains
standalone waypoints, metadata and extensions on retained points. Files that
need no reduction are copied unchanged. Import still takes one path at a time.

### `waypoints`

```bash
uv run ambit-gpx waypoints                    # exports to waypoints.gpx
uv run ambit-gpx waypoints my_pois.gpx        # custom filename
```

Exports all waypoints (POIs) stored on the watch to a GPX file.
Choose an unused filename. The command refuses to overwrite an existing
file, including the default `waypoints.gpx`. An empty watch creates no file.

### `import-waypoints`

```bash
uv run ambit-gpx import-waypoints <file.gpx>
```

Replaces all waypoints on the watch with those from a GPX file. Only `<wpt>` (waypoint) elements are imported; tracks and routes are ignored.

Export and restore with the same backend to preserve the waypoint category.
GPX files store the category in `<type>` and the creation time in `<time>`.
The generic icon converts between USB and SDS. If a Suunto category has no
verified mapping to the selected backend, the entire import stops before
connecting to the watch. Use the backend that exported the file.

Before replacing a nonempty USB waypoint list, the tool saves the originals
to `~/.ambit-gpx/recovery-*.gpx`. It removes that file after verifying the
new list. After a failed write, inspect the recovery file and use
`import-waypoints` to restore it.

**Example: Add a single POI to the watch**

```bash
cat > myspot.gpx << 'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<gpx xmlns="http://www.topografix.com/GPX/1/1" version="1.1">
  <wpt lat="59.3293" lon="18.0686">
    <name>Stockholm</name>
  </wpt>
</gpx>
EOF

uv run ambit-gpx import-waypoints myspot.gpx
```

The watch will now show "Stockholm" in Navigation → POIs.

**To preserve existing waypoints while adding new ones:**

```bash
# Export current waypoints
uv run ambit-gpx waypoints backup.gpx

# Edit backup.gpx to add your new <wpt> elements, then write back:
uv run ambit-gpx import-waypoints backup.gpx
```

### `sync-gps`

```bash
uv run ambit-gpx sync-gps                    # download and write current assisted GPS data
uv run ambit-gpx sync-gps --file gps.bin     # write a local GPS orbit binary
uv run ambit-gpx --backend sds sync-gps      # use Suuntolink's SGEE updater
```

Updates the watch's assisted GPS / SGEE data. This is the same class of GPS orbit data SuuntoLink/Suunto App syncs to reduce time to first GPS fix.

With the default USB backend, the command downloads the current GPS orbit binary and writes it directly to the watch. If the watch already has the same data, it skips the write and reports that GPS data is already up to date.

USB verifies the file format, size and destination before writing and reads
the data back afterward. If the watch returns a blank GPS header, USB checks
the stored file and its checksum before comparing dates. If freshness cannot
be verified, the update stops. `--force` skips this freshness check (including
downgrade protection), but still checks the incoming file, destination and
readback. SDS reports when it starts an update, not
when the update finishes.

---

## Backends

The default backend is `usb` (direct HID). A legacy `sds` backend is also available for users who prefer routing through Suuntolink's `SDSApplicationServer`.
Install both dependencies with `uv sync --extra all` when working from source.

```bash
uv run ambit-gpx --backend sds list    # use Suuntolink backend
uv run ambit-gpx --backend usb list    # use direct USB backend (default)
```

The backend can also be set via the `AMBIT_BACKEND` environment variable.

> **SDS backend limitation:** The SDS LegacyPOI API ignores the `name` field on waypoints and auto-assigns a timestamp-based name (`YYMMDDTHH:MM:SS`). Custom waypoint names can only be set from the watch UI. For full name control, use the default `usb` backend.

---

## Tests

```bash
uv run --extra all pytest                                  # Unit tests and simulated watch
uv run --extra all pytest -m e2e -k usb                    # Read-only USB tests
uv run --extra all pytest -m e2e -k usb --allow-writes     # Include USB write tests
```

The default suite uses a simulated USB watch to exercise GPX round trips,
GPS updates, and recovery from interrupted writes. It needs no hardware.

Replace `-k usb` with `-k sds` to test SDS separately. Without `--allow-writes`,
pytest deselects write tests during collection. The flag alone does not select
hardware tests. Use it only when your routes and POIs are backed up or safe to lose.
An interruption can prevent cleanup. The waypoint write test requires an empty
POI list, and SDS route write tests require an empty route list.
The USB GPS write test downloads from Suunto, requires a verified existing
orbit file, and only writes a strictly newer version. This update stays on the
watch. To exclude it, use `-k "usb and not TestGpsOrbit"` with `--allow-writes`.

## How it works

The tool speaks the Suunto NSP (Native Serial Protocol) directly over USB HID, using the same binary protocol the watch firmware expects. Routes and waypoints are read and written by directly accessing the watch's flash memory areas — no intermediary process needed.

---

## Credits

This tool stands on the shoulders of the [openambit](https://github.com/openambitproject/openambit) project, which reverse-engineered the Suunto Ambit USB HID and NSP protocol.
