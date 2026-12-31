#!/usr/bin/env python3
"""
ambit-gpx — manage routes on a Suunto Ambit3 Peak watch.

Supports two backends:
  --backend sds   Use Suuntolink's SDSApplicationServer (macOS, requires Suuntolink)
  --backend usb   Direct USB HID communication (cross-platform, default)

Commands:
  list              Show all routes stored on the watch
  import <file.gpx> Upload a GPX file as a new route
  export <id>       Download a route from the watch to a GPX file
  export --all      Download all routes to a directory
  delete <id>       Delete a route from the watch
"""

import os
import sys
from datetime import timezone
from pathlib import Path

import click

from ambit_gpx.files import atomic_write
from ambit_gpx.gpx_convert import MAX_POINTS, gpx_to_route_points, route_points_to_gpx, simplify_gpx
from ambit_gpx.poi_format import waypoint_type


# ---------------------------------------------------------------------------
# Backend factory
# ---------------------------------------------------------------------------

def _create_backend(backend_name: str):
    """Create and connect a backend instance."""
    if backend_name == "sds":
        from ambit_gpx.backend_sds import SDSBackend
        return SDSBackend()
    elif backend_name == "usb":
        from ambit_gpx.backend_usb import USBBackend
        return USBBackend()
    else:
        raise click.ClickException(f"Unknown backend: {backend_name!r}. Use 'sds' or 'usb'.")


def _get_backend(ctx) -> object:
    """Get connected backend from Click context. Prints errors and exits on failure."""
    backend_name = ctx.obj.get("backend", "sds")
    try:
        backend = _create_backend(backend_name)
        backend.connect()
        return backend
    except ImportError as e:
        if backend_name == "usb":
            click.echo(
                "Error: USB backend requires 'hidapi'. Install with: pip install ambit-gpx[usb]",
                err=True,
            )
        elif backend_name == "sds":
            click.echo(
                "Error: SDS backend requires 'websocket-client'. Install with: pip install ambit-gpx[sds]",
                err=True,
            )
        else:
            click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    except (RuntimeError, OSError) as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


# ---------------------------------------------------------------------------
# CLI group
# ---------------------------------------------------------------------------

@click.group()
@click.option("--backend", "-b", type=click.Choice(["sds", "usb"]), default="usb",
              envvar="AMBIT_BACKEND",
              help="Communication backend (default: usb, env: AMBIT_BACKEND)")
@click.pass_context
def cli(ctx, backend):
    """Manage GPS routes on a Suunto Ambit3 Peak watch."""
    ctx.ensure_object(dict)
    ctx.obj["backend"] = backend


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
        data, original, count = simplify_gpx(Path(gpx_file).read_bytes())
    except Exception as exc:
        raise click.ClickException(f"Error reading GPX: {exc}") from exc

    click.echo(f"Original: {original} points")
    if count == original:
        click.echo(f"No simplification needed (limit is {MAX_POINTS}).")
    else:
        reduction = round((1 - count / original) * 100)
        click.echo(f"Simplified: {count} points ({reduction}% reduction)")

    if output:
        try:
            if count != original or Path(gpx_file).resolve() != Path(output).resolve():
                atomic_write(Path(output), data)
        except OSError as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(f"Written to {output}")


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------

@cli.command("list")
@click.pass_context
def cmd_list(ctx):
    """List all routes currently stored on the watch."""
    backend = _get_backend(ctx)
    try:
        headers = backend.list_routes()
        if not headers:
            click.echo("No routes on watch.")
            return

        click.echo(f"{'ID':<6} {'Points':<8} {'Name'}")
        click.echo("-" * 40)
        for h in headers:
            click.echo(f"{str(h['Id']):<6} {str(h['RoutePointCount']):<8} {h['Name']}")
    except (RuntimeError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        backend.close()


# ---------------------------------------------------------------------------
# import
# ---------------------------------------------------------------------------

@cli.command("import")
@click.argument("gpx_file", type=click.Path(exists=True))
@click.option("--name", "-n", default=None, help="Override route name (default: GPX filename stem)")
@click.pass_context
def cmd_import(ctx, gpx_file, name):
    """Import one GPX track segment or route as a new route on the watch."""
    try:
        route_name, points, original_count = gpx_to_route_points(gpx_file, name)
    except Exception as e:
        click.echo(f"Error reading GPX: {e}", err=True)
        sys.exit(1)

    click.echo(f"Importing '{route_name}' ({original_count} points)...")

    if original_count > len(points):
        click.echo(f"  Simplified to {len(points)} points (limit is {MAX_POINTS})")

    backend = _get_backend(ctx)
    try:
        new_id = backend.put_route(route_name, points)
        click.echo(f"Done. '{route_name}' uploaded as route {new_id}.")
    except OSError as exc:
        raise click.ClickException(f"{exc}. Check the route list before retrying.") from exc
    except RuntimeError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    finally:
        backend.close()


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------

@cli.command("export")
@click.argument("route_id", required=False, type=click.IntRange(min=1))
@click.argument("output", type=click.Path(), default=None, required=False)
@click.option("--all", "export_all", is_flag=True, help="Export all routes to a directory")
@click.option("--dir", "out_dir", default=".", show_default=True, help="Output directory (with --all)")
@click.pass_context
def cmd_export(ctx, route_id, output, export_all, out_dir):
    """
    Download a route from the watch to a GPX file.

    ROUTE_ID  Numeric ID shown by 'ambit-gpx list' (omit with --all)
    OUTPUT    Output .gpx filename (default: route name or route_<id>.gpx)
    """
    if export_all and route_id is not None:
        raise click.UsageError("Use either a ROUTE_ID or --all, not both.")
    if not export_all and route_id is None:
        click.echo("Error: provide a ROUTE_ID or use --all.", err=True)
        sys.exit(1)

    backend = _get_backend(ctx)
    try:
        if export_all:
            headers = backend.list_routes()
            if not headers:
                click.echo("No routes on watch.")
                return
            os.makedirs(out_dir, exist_ok=True)
            failures = 0
            for h in headers:
                try:
                    _export_one(backend, h["Id"], h["Name"], out_dir=out_dir)
                except (RuntimeError, OSError) as exc:
                    click.echo(f"Route {h['Id']}: {exc}", err=True)
                    failures += 1
            if failures:
                raise click.ClickException(f"Could not export {failures} of {len(headers)} routes.")
        else:
            # Try to get the name from route list
            headers = backend.list_routes()
            name = next((h["Name"] for h in headers if h["Id"] == route_id), f"route_{route_id}")
            _export_one(backend, route_id, name, output=output)
    except (RuntimeError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        backend.close()


def _export_one(backend, route_id: int, name: str, output=None, out_dir="."):
    points = backend.get_route(route_id)
    if not points:
        raise RuntimeError(f"Route {route_id} has no points")
    gpx_str = route_points_to_gpx(name, points)
    generated = output is None
    if output is None:
        safe_name = "".join(c if c.isalnum() or c in " _-" else "_" for c in name).strip()
        if not safe_name:
            safe_name = f"route_{route_id}"
        output = os.path.join(out_dir, f"{safe_name}.gpx")

    suffix = 0
    while True:
        try:
            _write_export(output, gpx_str)
            break
        except FileExistsError:
            if not generated:
                raise
            suffix += 1
            output = os.path.join(out_dir, f"{safe_name}_{route_id}_{suffix}.gpx")
    click.echo(f"Saved '{name}' -> {output} ({len(points)} points)")


def _write_export(output, data: str) -> None:
    f = open(output, "x", encoding="utf-8")
    try:
        with f:
            f.write(data)
    except OSError:
        os.unlink(output)
        raise


# ---------------------------------------------------------------------------
# delete
# ---------------------------------------------------------------------------

@cli.command("delete")
@click.argument("route_id", required=False, type=click.IntRange(min=1))
@click.option("--all", "delete_all", is_flag=True, help="Delete ALL routes from the watch")
@click.pass_context
def cmd_delete(ctx, route_id, delete_all):
    """
    Delete a route from the watch.

    ROUTE_ID  Numeric ID shown by 'ambit-gpx list' (omit with --all)
    """
    if delete_all and route_id is not None:
        raise click.UsageError("Use either a ROUTE_ID or --all, not both.")
    if not delete_all and route_id is None:
        click.echo("Error: provide a ROUTE_ID or use --all.", err=True)
        sys.exit(1)

    backend = _get_backend(ctx)
    try:
        if delete_all:
            headers = backend.list_routes()
            if not headers:
                click.echo("No routes on watch.")
                return
            backend.delete_all_routes()
            click.echo(f"Deleted all {len(headers)} routes.")
        else:
            backend.delete_route(route_id)
            click.echo(f"Deleted route {route_id}.")
    except OSError as exc:
        raise click.ClickException(f"{exc}. Check the route list before retrying.") from exc
    except RuntimeError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    finally:
        backend.close()


# ---------------------------------------------------------------------------
# waypoints
# ---------------------------------------------------------------------------

@cli.command("waypoints")
@click.argument("output", type=click.Path(), default="waypoints.gpx", required=False)
@click.pass_context
def cmd_waypoints(ctx, output):
    """
    Export all waypoints (POIs) stored on the watch to a GPX file.

    OUTPUT  Output .gpx filename (default: waypoints.gpx)
    """
    from ambit_gpx.gpx_convert import waypoints_to_gpx

    if os.path.lexists(output):
        raise click.ClickException(f"{output} already exists. Choose another output filename.")

    backend = _get_backend(ctx)
    try:
        waypoints = backend.get_waypoints()
    except (RuntimeError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        backend.close()

    if not waypoints:
        click.echo("No waypoints on watch.")
        return

    gpx = waypoints_to_gpx(waypoints)
    try:
        _write_export(output, gpx.to_xml())
    except OSError as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(f"Exported {len(gpx.waypoints)} waypoints -> {output}")


# ---------------------------------------------------------------------------
# import-waypoints
# ---------------------------------------------------------------------------

@cli.command("import-waypoints")
@click.argument("gpx_file", type=click.Path(exists=True))
@click.pass_context
def cmd_import_waypoints(ctx, gpx_file):
    """
    Import waypoints from a GPX file to the watch.

    Replaces ALL existing waypoints on the watch with those from the GPX file.
    Only <wpt> elements are imported; tracks and routes are ignored.
    """
    import gpxpy

    try:
        with open(gpx_file, "r", encoding="utf-8") as f:
            gpx = gpxpy.parse(f)
    except Exception as e:
        click.echo(f"Error reading GPX: {e}", err=True)
        sys.exit(1)

    waypoints = []
    for wpt in gpx.waypoints:
        if (wpt.latitude is None or wpt.longitude is None
                or not -90 <= wpt.latitude <= 90 or not -180 <= wpt.longitude <= 180):
            raise click.ClickException("Invalid waypoint coordinates")
        wp = {
            "Name": (wpt.name or "").strip() or "WPT",
            "Latitude": wpt.latitude,
            "Longitude": wpt.longitude,
        }
        if wpt.time:
            ts = wpt.time
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            wp["Timestamp"] = ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
            wp["_creation"] = int(ts.timestamp())
        if wpt.type and wpt.type.startswith(("suunto:nsp:", "suunto:sds:")):
            _, protocol, value = wpt.type.split(":", 2)
            if not value.isdecimal() or len(value) > 5 or int(value) > 65535:
                raise click.ClickException(f"Invalid waypoint type: {wpt.type}")
            source_key = "Type" if protocol == "nsp" else "_type"
            target = ctx.obj["backend"]
            target_key = "Type" if target == "usb" else "_type"
            try:
                wp[target_key] = waypoint_type({"Name": wp["Name"], source_key: int(value)}, target)
            except RuntimeError as exc:
                raise click.ClickException(str(exc)) from exc
        waypoints.append(wp)

    if not waypoints:
        click.echo("No <wpt> elements found in GPX file.", err=True)
        sys.exit(1)

    click.echo(f"Importing {len(waypoints)} waypoint(s)...")
    click.echo("WARNING: This will replace ALL existing waypoints on the watch.")

    backend = _get_backend(ctx)
    try:
        backend.put_waypoints(waypoints)
        click.echo(f"Done. {len(waypoints)} waypoint(s) written.")
    except (RuntimeError, OSError, AttributeError) as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    finally:
        backend.close()


# ---------------------------------------------------------------------------
# sync-gps
# ---------------------------------------------------------------------------

@cli.command("sync-gps")
@click.option("--file", "source", type=click.Path(exists=True), default=None,
              help="Use a local GPS orbit binary instead of downloading current data")
@click.option("--force", is_flag=True, help="Write/start update even if the backend reports data is current")
@click.pass_context
def cmd_sync_gps(ctx, source, force):
    """Update assisted GPS data so the watch gets a faster GPS fix."""
    backend = _get_backend(ctx)
    try:
        result = backend.sync_gps(source=source, force=force)
        status = result.get("status")
        if status == "up_to_date":
            click.echo("GPS data already up to date.")
        elif status == "updated":
            size = result.get("bytes")
            suffix = f" ({size} bytes)" if size else ""
            click.echo(f"GPS data updated{suffix}.")
        elif status == "started":
            click.echo("GPS data update started via SuuntoLink.")
        else:
            click.echo(f"GPS data sync finished: {status or 'unknown status'}")
    except (RuntimeError, OSError, AttributeError) as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    finally:
        backend.close()


if __name__ == "__main__":
    cli()
