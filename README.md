# ambit-gpx

A CLI tool to manage GPS routes on Suunto Ambit watches, replacing the discontinued Movescount/Moveslink service.

It communicates with your watch through **Suuntolink's** built-in `SDSApplicationServer` process (which owns the USB HID connection), so Suuntolink must be installed, but you don't need to use the Suuntolink UI.

**Supported watches:** any Ambit model that Suuntolink supports — original Ambit, Ambit2 (including R and S variants), and Ambit3 (Peak, Sport, Run, Vertical). Developed and tested on the **Ambit3 Peak**; other models should work but are untested.


---

## Requirements

- macOS (Suuntolink's `SDSApplicationServer` is macOS-only)
- [Suuntolink](https://www.suunto.com/en-gb/Support/software-support/suuntolink/) installed
- Python 3.10+

## Installation

**With [pipx](https://pipx.pypa.io/) (recommended — installs `ambit-gpx` as a standalone tool):**

```bash
pipx install git+https://github.com/almog/suunto-ambit-import-gpx
```

**With [uv](https://docs.astral.sh/uv/getting-started/installation/):**

```bash
uv tool install git+https://github.com/almog/suunto-ambit-import-gpx
```

**From source:**

```bash
git clone https://github.com/almog/suunto-ambit-import-gpx
cd suunto-ambit-import-gpx
uv sync
```

After installing with pipx or uv tool, `ambit-gpx` is available system-wide. Replace `uv run ambit-gpx` with `ambit-gpx` in all commands below.

---

## Usage

Plug the watch in via USB — Suuntolink's background service starts automatically.

```
$ uv run ambit-gpx list
ID     Points   Name
----------------------------------------
1      334      Mont Blanc Circuit
2      847      Tour du Queyras
3      3        Test
```

The route name defaults to the GPX filename stem. Use `--name` to set it explicitly:

```
$ uv run ambit-gpx import ~/Downloads/gr20_south.gpx --name "GR20 South"
Importing 'GR20 South' (612 points)...
Done. 'GR20 South' uploaded as route 4.

$ uv run ambit-gpx list
ID     Points   Name
----------------------------------------
1      334      Mont Blanc Circuit
2      847      Tour du Queyras
3      3        Test
4      612      GR20 South
```

Export a route back to GPX, or dump everything to a folder:

```
$ uv run ambit-gpx export 4 gr20.gpx
Saved 'route_4' → gr20.gpx (612 points)

$ uv run ambit-gpx export --all --dir ~/routes/backup
Saved 'route_1' → ~/routes/backup/route_1.gpx (334 points)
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

---

## Command reference

### `list`

```bash
uv run ambit-gpx list
```

Shows all routes on the watch. Names are shown for routes imported via this tool (stored in `~/.ambit-gpx/routes.json`); routes loaded by Suuntolink directly show a blank name.

### `import`

```bash
uv run ambit-gpx import <file.gpx>
uv run ambit-gpx import <file.gpx> --name "Custom Name"   # override name (max 50 chars)
```

- Route ID is assigned automatically (lowest unused positive integer).
- Watch limit: 50 routes, 1000 points per route.
- Files with more than 1000 points are simplified automatically.

### `export`

```bash
uv run ambit-gpx export <id>                        # saves to route_<id>.gpx
uv run ambit-gpx export <id> my_trail.gpx           # custom filename
uv run ambit-gpx export --all --dir ./exports       # all routes to a directory
```

### `delete`

```bash
uv run ambit-gpx delete <id>     # remove one route
uv run ambit-gpx delete --all    # remove all routes
```

Deletion works by re-uploading all remaining routes (the SDS API has no single-route delete). For routes not in the local cache, the name is set to `Route <id>`.

### `simplify`

```bash
uv run ambit-gpx simplify <file.gpx>                # preview point reduction
uv run ambit-gpx simplify <file.gpx> -o out.gpx     # write simplified file
```

Preview how many points would be removed to fit the 1000-point watch limit, without connecting to the watch. With `--output`, writes the simplified GPX to a file.

### `waypoints`

```bash
uv run ambit-gpx waypoints                    # exports to waypoints.gpx
uv run ambit-gpx waypoints my_pois.gpx        # custom filename
```

Exports all waypoints (POIs) stored on the watch to a GPX file.

---

## How it works

Suuntolink installs a macOS LaunchAgent that starts `SDSApplicationServer` when the watch is plugged in. `SDSApplicationServer` owns the USB HID connection and exposes a local WebSocket API on `ws://localhost:9701–9746`. This tool sends JSON messages over that WebSocket directly, without going through Suuntolink's UI or Suunto's cloud.

---

## Credits

This tool stands on the shoulders of the [openambit](https://github.com/openambitproject/openambit) project, which reverse-engineered the Suunto Ambit USB HID and NSP protocol. The SDS WebSocket API used here was discovered by inspecting Suuntolink's bundled JavaScript source.

---

## Suuntolink dependency

This tool relies on Suuntolink's `SDSApplicationServer` binary to communicate with the watch over USB. Since the Ambit line is discontinued, Suunto could remove the Suuntolink download at any time.

**To protect against this**, back up the essential runtime files into the project:

```bash
mkdir -p vendor/suuntolink
cp /Applications/Suuntolink.app/Contents/Resources/app/SDSApplicationServer vendor/suuntolink/
cp /Applications/Suuntolink.app/Contents/Resources/app/Devices.xml vendor/suuntolink/
cp /Applications/Suuntolink.app/Contents/Resources/app/ServiceAdapter.xml vendor/suuntolink/
```

The tool checks for the system install first, and falls back to `vendor/suuntolink/` automatically.

---

## Limitations

| | |
|---|---|
| Windows / Linux | Not supported (`SDSApplicationServer` is macOS-only) |
| Route names on `list`/`export` | Only shown for routes imported via this tool (the watch doesn't return names on GET) |
