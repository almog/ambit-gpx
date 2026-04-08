#!/usr/bin/env python3
"""
ambit-gpx — manage routes on a Suunto Ambit3 Peak watch.

Uses Suuntolink's SDSApplicationServer as the USB proxy, so the watch must
be connected (which auto-starts SDSApplicationServer via a macOS LaunchAgent).

Commands:
  list              Show all routes stored on the watch
  import <file.gpx> Upload a GPX file as a new route
  export <id>       Download a route from the watch to a GPX file
  export --all      Download all routes to a directory
  delete <id>       Delete a route from the watch
"""

import json
import os
import sys

import click

from ambit_gpx.gpx_convert import MAX_POINTS, build_sds_payload, gpx_to_route_points, route_points_to_gpx
from ambit_gpx.sds_client import SDSClient, connect

# ---------------------------------------------------------------------------
# Local route name cache
# Stores {serial: {route_id_str: name}} so we can re-POST routes with their
# original names when deleting (the SDS GET response omits route names).
# ---------------------------------------------------------------------------

CACHE_PATH = os.path.expanduser("~/.ambit-gpx/routes.json")


def _load_cache() -> dict:
    try:
        with open(CACHE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_cache(cache: dict):
    os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
    with open(CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(cache, f, indent=2)


# ---------------------------------------------------------------------------
# Shared context
# ---------------------------------------------------------------------------

def _get_client_and_serial() -> tuple[SDSClient, str]:
    """Open connection and return (client, serial). Prints errors and exits."""
    try:
        client, port = connect(auto_start=True)
    except RuntimeError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)

    resp = client.get_devices()
    if resp.get("Status") != 200:
        click.echo("Error: could not reach connected devices.", err=True)
        client.close()
        sys.exit(1)

    b = resp.get("Body") or {}
    serials = b.get("Devices", [])
    if not serials:
        click.echo(
            "Error: no watch connected. Plug in your Ambit3 Peak and try again.",
            err=True,
        )
        client.close()
        sys.exit(1)

    serial = serials[0]
    return client, serial


# ---------------------------------------------------------------------------
# CLI group
# ---------------------------------------------------------------------------

@click.group()
def cli():
    """Manage GPS routes on a Suunto Ambit3 Peak watch."""


# ---------------------------------------------------------------------------
# simplify
# ---------------------------------------------------------------------------

@cli.command("simplify")
@click.argument("gpx_file", type=click.Path(exists=True))
@click.option("--output", "-o", default=None, help="Write simplified GPX to this file instead of printing stats")
def cmd_simplify(gpx_file, output):
    """
    Preview or apply GPX simplification without touching the watch.

    Shows how many points would be reduced to fit the watch limit of 1000.
    With --output, writes the simplified GPX to a file.
    """
    try:
        from ambit_gpx.gpx_convert import MAX_POINTS, _simplify, _stem
        import gpxpy

        with open(gpx_file, "r", encoding="utf-8") as f:
            gpx = gpxpy.parse(f)

        raw = []
        if gpx.tracks:
            for seg in gpx.tracks[0].segments:
                for pt in seg.points:
                    raw.append((pt.latitude, pt.longitude, pt.elevation))
        elif gpx.routes:
            for pt in gpx.routes[0].points:
                raw.append((pt.latitude, pt.longitude, pt.elevation))
        else:
            click.echo("Error: no tracks or routes found in GPX file.", err=True)
            sys.exit(1)

    except Exception as e:
        click.echo(f"Error reading GPX: {e}", err=True)
        sys.exit(1)

    original = len(raw)
    click.echo(f"Original: {original} points")

    if original <= MAX_POINTS:
        click.echo(f"No simplification needed (limit is {MAX_POINTS}).")
        return

    simplified = _simplify(raw, MAX_POINTS)
    reduction = round((1 - len(simplified) / original) * 100)
    click.echo(f"Simplified: {len(simplified)} points ({reduction}% reduction)")

    if output:
        from ambit_gpx.gpx_convert import _build_route_points, route_points_to_gpx
        pts = _build_route_points(simplified)
        name = _stem(gpx_file)
        with open(output, "w", encoding="utf-8") as f:
            f.write(route_points_to_gpx(name, pts))
        click.echo(f"Written to {output}")


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------

@cli.command("list")
def cmd_list():
    """List all routes currently stored on the watch."""
    client, serial = _get_client_and_serial()
    try:
        resp = client.get_route_list(serial)
        if resp.get("Status") != 200:
            click.echo(f"Error: failed to list routes (status {resp.get('Status')})", err=True)
            sys.exit(1)

        ids = (resp.get("Body") or {}).get("Content", {}).get("ids") or []
        if not ids:
            click.echo("No routes on watch.")
            return

        cache = _load_cache().get(serial, {})
        click.echo(f"{'ID':<6} {'Points':<8} {'Name'}")
        click.echo("-" * 40)
        for rid in ids:
            r = client.get_route(serial, rid)
            pts = len((r.get("Body") or {}).get("RoutePoints") or []) if r.get("Status") == 200 else "?"
            name = cache.get(str(rid), "")
            click.echo(f"{str(rid):<6} {str(pts):<8} {name}")
    finally:
        client.close()


# ---------------------------------------------------------------------------
# import
# ---------------------------------------------------------------------------

@cli.command("import")
@click.argument("gpx_file", type=click.Path(exists=True))
@click.option("--name", "-n", default=None, help="Override route name (default: GPX filename stem)")
def cmd_import(gpx_file, name):
    """Import a GPX file as a new route on the watch."""
    try:
        route_name, points, original_count = gpx_to_route_points(gpx_file, name)
    except Exception as e:
        click.echo(f"Error reading GPX: {e}", err=True)
        sys.exit(1)

    click.echo(f"Importing '{route_name}' ({original_count} points)...")

    if original_count > len(points):
        click.echo(f"  Simplified to {len(points)} points (limit is {MAX_POINTS})")

    client, serial = _get_client_and_serial()
    try:
        existing_ids = set(
            (client.get_route_list(serial).get("Body") or {})
            .get("Content", {})
            .get("ids") or []
        )
        # Pick the lowest positive integer not already in use
        new_id = 1
        while new_id in existing_ids:
            new_id += 1
        if len(existing_ids) >= 50:
            click.echo("Error: watch already has 50 routes (maximum).", err=True)
            sys.exit(1)

        payload = build_sds_payload(route_name, points, route_id=new_id)
        resp = client.put_route(serial, payload)
    finally:
        client.close()

    if resp.get("Status") == 200:
        # Save name to local cache so delete can re-POST with correct name
        cache = _load_cache()
        cache.setdefault(serial, {})[str(new_id)] = route_name
        _save_cache(cache)
        click.echo(f"Done. '{route_name}' uploaded as route {new_id}.")
    else:
        click.echo(f"Error: upload failed (status {resp.get('Status')})", err=True)
        body = resp.get("Body")
        if body:
            click.echo(json.dumps(body, indent=2), err=True)
        sys.exit(1)


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------

@cli.command("export")
@click.argument("route_id", required=False, default=None)
@click.argument("output", type=click.Path(), default=None, required=False)
@click.option("--all", "export_all", is_flag=True, help="Export all routes to a directory")
@click.option("--dir", "out_dir", default=".", show_default=True, help="Output directory (with --all)")
def cmd_export(route_id, output, export_all, out_dir):
    """
    Download a route from the watch to a GPX file.

    ROUTE_ID  Numeric ID shown by 'ambit-gpx list' (omit with --all)
    OUTPUT    Output .gpx filename (default: route_<id>.gpx)
    """
    if not export_all and route_id is None:
        click.echo("Error: provide a ROUTE_ID or use --all.", err=True)
        sys.exit(1)

    client, serial = _get_client_and_serial()
    try:
        if export_all:
            ids = (client.get_route_list(serial).get("Body") or {}).get("Content", {}).get("ids") or []
            if not ids:
                click.echo("No routes on watch.")
                return
            os.makedirs(out_dir, exist_ok=True)
            for rid in ids:
                _export_one(client, serial, rid, out_dir=out_dir)
        else:
            _export_one(client, serial, route_id, output=output)
    finally:
        client.close()


def _export_one(client: SDSClient, serial: str, route_id, output=None, out_dir="."):
    resp = client.get_route(serial, route_id)
    if resp.get("Status") != 200:
        click.echo(f"Error: could not fetch route {route_id} (status {resp.get('Status')})", err=True)
        return

    body = resp.get("Body") or {}
    points = body.get("RoutePoints") or []
    cache = _load_cache().get(serial, {})
    name = cache.get(str(route_id), f"route_{route_id}")

    gpx_str = route_points_to_gpx(name, points)

    if output is None:
        safe_name = "".join(c if c.isalnum() or c in " _-" else "_" for c in name).strip()
        output = os.path.join(out_dir, f"{safe_name}.gpx")

    with open(output, "w", encoding="utf-8") as f:
        f.write(gpx_str)
    click.echo(f"Saved '{name}' → {output} ({len(points)} points)")


# ---------------------------------------------------------------------------
# delete
# ---------------------------------------------------------------------------

@cli.command("delete")
@click.argument("route_id", required=False)
@click.option("--all", "delete_all", is_flag=True, help="Delete ALL routes from the watch")
def cmd_delete(route_id, delete_all):
    """
    Delete a route from the watch.

    ROUTE_ID  Numeric ID shown by 'ambit-gpx list' (omit with --all)
    """
    if not delete_all and route_id is None:
        click.echo("Error: provide a ROUTE_ID or use --all.", err=True)
        sys.exit(1)

    client, serial = _get_client_and_serial()
    try:
        existing_ids = set(
            (client.get_route_list(serial).get("Body") or {})
            .get("Content", {}).get("ids") or []
        )

        if delete_all:
            if not existing_ids:
                click.echo("No routes on watch.")
                return
            resp = client.post_routes(serial, [])
            if resp.get("Status") == 200:
                cache = _load_cache()
                cache.pop(serial, None)
                _save_cache(cache)
                click.echo(f"Deleted all {len(existing_ids)} routes.")
            else:
                click.echo(
                    f"Error: delete all failed (POST status {resp.get('Status')}).",
                    err=True,
                )
                sys.exit(1)
        else:
            route_id = int(route_id)
            if route_id not in existing_ids:
                click.echo(f"Error: route {route_id} not found on watch.", err=True)
                sys.exit(1)
            _delete_one(client, serial, route_id, existing_ids)
    finally:
        client.close()


def _delete_one(client: SDSClient, serial: str, route_id: int, existing_ids: set):
    """
    Delete a single route.

    Suuntolink has no DEL endpoint for routes; it deletes by POSTing the complete
    set of remaining routes (replace-all). We replicate that here.
    Route names are read from the local cache (~/.ambit-gpx/routes.json); routes
    not in the cache get a generic name that is stored back to the cache.
    """
    remaining_ids = sorted(i for i in existing_ids if i != route_id)

    # Fetch route data for every route we want to keep
    remaining_routes = []
    cache = _load_cache()
    serial_cache = cache.setdefault(serial, {})

    for rid in remaining_ids:
        r = client.get_route(serial, rid)
        if r.get("Status") != 200:
            click.echo(
                f"Error: could not fetch route {rid} needed for delete "
                f"(status {r.get('Status')}). Aborting.",
                err=True,
            )
            return
        points = (r.get("Body") or {}).get("RoutePoints") or []
        name = serial_cache.get(str(rid), f"Route {rid}")
        serial_cache[str(rid)] = name  # ensure it's in cache
        remaining_routes.append(build_sds_payload(name, points, route_id=rid))

    resp = client.post_routes(serial, remaining_routes)
    if resp.get("Status") == 200:
        # Remove deleted route from cache
        serial_cache.pop(str(route_id), None)
        _save_cache(cache)
        click.echo(f"Deleted route {route_id}.")
    else:
        click.echo(
            f"Error: delete failed (POST status {resp.get('Status')}).",
            err=True,
        )
        body = resp.get("Body")
        if body:
            click.echo(json.dumps(body, indent=2), err=True)


# ---------------------------------------------------------------------------
# waypoints
# ---------------------------------------------------------------------------

@cli.command("waypoints")
@click.argument("output", type=click.Path(), default="waypoints.gpx", required=False)
def cmd_waypoints(output):
    """
    Export all waypoints (POIs) stored on the watch to a GPX file.

    OUTPUT  Output .gpx filename (default: waypoints.gpx)
    """
    import gpxpy
    import gpxpy.gpx

    client, serial = _get_client_and_serial()
    try:
        resp = client.get_waypoints(serial)
    finally:
        client.close()

    if resp.get("Status") != 200:
        click.echo(f"Error: could not fetch waypoints (status {resp.get('Status')})", err=True)
        sys.exit(1)

    body = resp.get("Body") or {}
    # The POI list may be under different keys depending on firmware
    waypoints = (
        body.get("POIs")
        or body.get("Waypoints")
        or body.get("Content", {}).get("POIs")
        or body.get("Content", {}).get("Waypoints")
        or []
    )

    if not waypoints:
        click.echo("No waypoints on watch.")
        return

    gpx = gpxpy.gpx.GPX()
    for wp in waypoints:
        lat = wp.get("Latitude") if "Latitude" in wp else wp.get("latitude")
        lon = wp.get("Longitude") if "Longitude" in wp else wp.get("longitude")
        alt = wp.get("Altitude") if "Altitude" in wp else wp.get("altitude")
        name = wp.get("Name") if "Name" in wp else wp.get("name", "")
        if lat is None or lon is None:
            continue
        wpt = gpxpy.gpx.GPXWaypoint(latitude=lat, longitude=lon, elevation=alt, name=name)
        gpx.waypoints.append(wpt)

    with open(output, "w", encoding="utf-8") as f:
        f.write(gpx.to_xml())

    click.echo(f"Exported {len(gpx.waypoints)} waypoints → {output}")


if __name__ == "__main__":
    cli()
