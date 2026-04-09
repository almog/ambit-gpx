#!/usr/bin/env python3
"""
POC 7: Automated route binary format discovery.

Dumps the Ambit3 Routes flash area via direct USB and correlates
against known SDS reference data to reverse-engineer the binary layout.

Usage:
    1. Ensure the watch is plugged in
    2. python poc7_format_discovery.py

Output:
    - routes_dump.bin: Raw flash dump
    - Format analysis printed to stdout
"""

import json
import math
import struct
import sys

from ambit_gpx.ambit_usb import AmbitUSB


def hex_dump(data: bytes, offset: int = 0, limit: int = 256, indent: str = "  "):
    for i in range(0, min(len(data), limit), 16):
        addr = offset + i
        hexs = " ".join(f"{data[i+j]:02x}" for j in range(min(16, len(data) - i)))
        ascs = "".join(
            chr(data[i+j]) if 32 <= data[i+j] < 127 else '.'
            for j in range(min(16, len(data) - i))
        )
        print(f"{indent}{addr:06x}: {hexs:<48} {ascs}")


def find_int32_1e7(data: bytes, value: float, tolerance: float = 0.0001) -> list[int]:
    """Find offsets where int32 × 1e-7 matches a coordinate value."""
    target = int(round(value * 1e7))
    packed = struct.pack('<i', target)
    matches = []
    for i in range(len(data) - 3):
        if data[i:i+4] == packed:
            matches.append(i)
    # Also try with small rounding variants
    for delta in [-1, 1]:
        alt_packed = struct.pack('<i', target + delta)
        for i in range(len(data) - 3):
            if data[i:i+4] == alt_packed and i not in matches:
                matches.append(i)
    return sorted(matches)


def find_float32(data: bytes, value: float, tolerance: float = 0.001) -> list[int]:
    """Find offsets where float32 LE matches value."""
    matches = []
    for i in range(len(data) - 3):
        v = struct.unpack_from('<f', data, i)[0]
        if abs(v - value) < tolerance:
            matches.append(i)
    return matches


def find_string(data: bytes, s: str) -> list[int]:
    """Find all offsets of a null-terminated string."""
    encoded = s.encode('ascii')
    matches = []
    pos = 0
    while True:
        idx = data.find(encoded, pos)
        if idx < 0:
            break
        matches.append(idx)
        pos = idx + 1
    return sorted(matches)


def analyze_header(data: bytes):
    """Analyze the first bytes of the Routes area for header structure."""
    print("\n" + "=" * 70)
    print("HEADER ANALYSIS (first 128 bytes)")
    print("=" * 70)
    hex_dump(data, limit=128)

    # Try common header interpretations
    print("\n  Interpretations:")
    for off in range(0, min(32, len(data)), 2):
        u16 = struct.unpack_from('<H', data, off)[0]
        u32 = struct.unpack_from('<I', data, off)[0] if off + 4 <= len(data) else 0
        if 0 < u16 < 1000:
            print(f"    offset {off:3d}: u16={u16:<6d}  u32={u32}")


def analyze_coordinate_encoding(data: bytes, reference: dict):
    """Search for all known coordinates in multiple encodings."""
    print("\n" + "=" * 70)
    print("COORDINATE ENCODING DISCOVERY")
    print("=" * 70)

    encodings_found = {}

    for route_id, rdata in reference["routes"].items():
        pts = rdata.get("all_points", [])
        if not pts:
            continue

        first = pts[0]
        lat, lon = first["Latitude"], first["Longitude"]
        alt = first.get("Altitude", 0)

        print(f"\n--- Route {route_id}: lat={lat}, lon={lon}, alt={alt} ---")

        # Try int32 × 1e-7 (most likely for GPS devices)
        lat_matches = find_int32_1e7(data, lat)
        lon_matches = find_int32_1e7(data, lon)
        if lat_matches:
            print(f"  int32×1e-7 lat: {', '.join(f'0x{m:04x}' for m in lat_matches[:5])}")
            for m in lat_matches[:3]:
                # Check if lon follows at m+4
                if m + 4 <= len(data) - 4:
                    next_val = struct.unpack_from('<i', data, m + 4)[0] * 1e-7
                    if abs(next_val - lon) < 0.001:
                        print(f"    *** LAT+LON pair at 0x{m:04x}! (lat,lon) int32×1e-7")
                        encodings_found.setdefault("int32_1e7_lat_lon", []).append(m)
                        # Check what follows: altitude?
                        if m + 8 <= len(data) - 4:
                            next_i32 = struct.unpack_from('<i', data, m + 8)[0]
                            next_i16 = struct.unpack_from('<h', data, m + 8)[0]
                            next_u16 = struct.unpack_from('<H', data, m + 8)[0]
                            next_f32 = struct.unpack_from('<f', data, m + 8)[0]
                            print(f"    +8: i32={next_i32} i16={next_i16} u16={next_u16} f32={next_f32:.2f}")
                            if abs(next_i32 - alt) < 10:
                                print(f"    *** ALT as i32 at +8! val={next_i32}")
                            if abs(next_i16 - alt) < 10:
                                print(f"    *** ALT as i16 at +8! val={next_i16}")
                        # Show context
                        start = max(0, m - 8)
                        end = min(len(data), m + 24)
                        hex_dump(data[start:end], offset=start, limit=end - start)

        if lon_matches:
            print(f"  int32×1e-7 lon: {', '.join(f'0x{m:04x}' for m in lon_matches[:5])}")

        # Try float32
        lat_f = find_float32(data, lat)
        lon_f = find_float32(data, lon)
        if lat_f:
            print(f"  float32 lat: {', '.join(f'0x{m:04x}' for m in lat_f[:5])}")
            for m in lat_f[:3]:
                if m + 4 <= len(data) - 4:
                    next_val = struct.unpack_from('<f', data, m + 4)[0]
                    if abs(next_val - lon) < 0.001:
                        print(f"    *** LAT+LON pair at 0x{m:04x}! float32")
                        encodings_found.setdefault("float32_lat_lon", []).append(m)
        if lon_f:
            print(f"  float32 lon: {', '.join(f'0x{m:04x}' for m in lon_f[:5])}")

        # Try int32 × 1e-7 for altitude (unlikely but check)
        alt_i32 = []
        alt_packed = struct.pack('<i', int(alt))
        for i in range(len(data) - 3):
            if data[i:i+4] == alt_packed:
                alt_i32.append(i)
        if alt_i32:
            print(f"  int32 alt={int(alt)}: {', '.join(f'0x{m:04x}' for m in alt_i32[:5])}")

        # Try int16 for altitude
        if -32768 <= alt <= 32767:
            alt_i16_packed = struct.pack('<h', int(alt))
            alt_i16 = []
            for i in range(len(data) - 1):
                if data[i:i+2] == alt_i16_packed:
                    alt_i16.append(i)
            if alt_i16:
                # Filter: only show if near a known coordinate offset
                nearby = [a for a in alt_i16 if any(abs(a - c) < 20 for c in
                          (lat_matches + lon_matches + lat_f + lon_f))]
                if nearby:
                    print(f"  int16 alt={int(alt)} (near coords): {', '.join(f'0x{m:04x}' for m in nearby[:5])}")

    return encodings_found


def analyze_route_structure(data: bytes, reference: dict, encodings: dict):
    """Given found coordinate offsets, determine the per-point record size and layout."""
    print("\n" + "=" * 70)
    print("ROUTE POINT STRUCTURE ANALYSIS")
    print("=" * 70)

    # For each route, find consecutive coordinate pairs and measure stride
    for route_id, rdata in reference["routes"].items():
        pts = rdata.get("all_points", [])
        if len(pts) < 3:
            continue

        print(f"\n--- Route {route_id} ({len(pts)} points) ---")

        # Find first and second point coordinates
        p0_lat = int(round(pts[0]["Latitude"] * 1e7))
        p1_lat = int(round(pts[1]["Latitude"] * 1e7))
        p2_lat = int(round(pts[2]["Latitude"] * 1e7))

        p0_packed = struct.pack('<i', p0_lat)
        p1_packed = struct.pack('<i', p1_lat)
        p2_packed = struct.pack('<i', p2_lat)

        # Find all occurrences
        p0_offsets = [i for i in range(len(data) - 3) if data[i:i+4] == p0_packed]
        p1_offsets = [i for i in range(len(data) - 3) if data[i:i+4] == p1_packed]
        p2_offsets = [i for i in range(len(data) - 3) if data[i:i+4] == p2_packed]

        if not p0_offsets or not p1_offsets:
            # Try float32
            for off in range(len(data) - 3):
                v = struct.unpack_from('<f', data, off)[0]
                if abs(v - pts[0]["Latitude"]) < 0.0001:
                    p0_offsets.append(off)
                if abs(v - pts[1]["Latitude"]) < 0.0001:
                    p1_offsets.append(off)
                if abs(v - pts[2]["Latitude"]) < 0.0001:
                    p2_offsets.append(off)

        if not p0_offsets or not p1_offsets:
            print("  Could not find consecutive points")
            continue

        # Find stride: distance between point 0 lat and point 1 lat
        for off0 in p0_offsets:
            for off1 in p1_offsets:
                stride = off1 - off0
                if 4 < stride < 64:  # reasonable per-point record size
                    # Verify: point 2 should be at off0 + 2*stride
                    expected_p2 = off0 + 2 * stride
                    if expected_p2 + 4 <= len(data):
                        check_p2 = struct.unpack_from('<i', data, expected_p2)[0]
                        actual_p2 = int(round(pts[2]["Latitude"] * 1e7))
                        if abs(check_p2 - actual_p2) <= 1:
                            print(f"  *** STRIDE = {stride} bytes per point!")
                            print(f"  Points start at offset 0x{off0:04x}")
                            print(f"  Point record layout (stride={stride}):")

                            # Dump the first 3 point records
                            for pi in range(min(3, len(pts))):
                                poff = off0 + pi * stride
                                record = data[poff:poff + stride]
                                print(f"\n  Point {pi} at 0x{poff:04x}:")
                                hex_dump(record, offset=poff, limit=stride)

                                # Try to interpret fields
                                lat_raw = struct.unpack_from('<i', record, 0)[0]
                                lon_raw = struct.unpack_from('<i', record, 4)[0]
                                print(f"    [0:4]  lat = {lat_raw * 1e-7:.7f} (expected {pts[pi]['Latitude']:.7f})")
                                print(f"    [4:8]  lon = {lon_raw * 1e-7:.7f} (expected {pts[pi]['Longitude']:.7f})")

                                # Try various field interpretations for remaining bytes
                                for foff in range(8, stride, 2):
                                    remaining = stride - foff
                                    vals = {}
                                    if remaining >= 4:
                                        vals['i32'] = struct.unpack_from('<i', record, foff)[0]
                                        vals['u32'] = struct.unpack_from('<I', record, foff)[0]
                                        vals['f32'] = struct.unpack_from('<f', record, foff)[0]
                                    if remaining >= 2:
                                        vals['i16'] = struct.unpack_from('<h', record, foff)[0]
                                        vals['u16'] = struct.unpack_from('<H', record, foff)[0]
                                    vals['u8'] = record[foff]
                                    print(f"    [{foff}:{foff+2}]  {vals}")

                            # Analyze what's BEFORE the first point (route header)
                            header_start = max(0, off0 - 128)
                            header_data = data[header_start:off0]
                            print(f"\n  Data preceding first point (0x{header_start:04x} - 0x{off0:04x}):")
                            hex_dump(header_data, offset=header_start, limit=len(header_data))
                            return stride, off0  # return first confirmed result

    return None, None


def analyze_route_names(data: bytes, reference: dict):
    """Search for route names in the flash data."""
    print("\n" + "=" * 70)
    print("ROUTE NAME SEARCH")
    print("=" * 70)

    # Common names that might appear
    test_strings = ["Start", "End", "Route", "route"]
    for s in test_strings:
        matches = find_string(data, s)
        if matches:
            print(f"  '{s}' found at: {', '.join(f'0x{m:04x}' for m in matches[:10])}")
            for m in matches[:3]:
                start = max(0, m - 16)
                end = min(len(data), m + len(s) + 32)
                hex_dump(data[start:end], offset=start, limit=end - start)


def analyze_distance_encoding(data: bytes, reference: dict, point_offset: int, stride: int):
    """Once we know point layout, try to find RelativeDistance encoding."""
    print("\n" + "=" * 70)
    print("RELATIVE DISTANCE ENCODING")
    print("=" * 70)

    for route_id, rdata in reference["routes"].items():
        pts = rdata.get("all_points", [])
        if len(pts) < 5:
            continue

        print(f"\n--- Route {route_id} ---")

        # Find where this route's points start
        p0_lat = int(round(pts[0]["Latitude"] * 1e7))
        p0_packed = struct.pack('<i', p0_lat)
        for i in range(len(data) - 3):
            if data[i:i+4] == p0_packed:
                # Verify it's the right spot by checking point 1
                p1_lat = int(round(pts[1]["Latitude"] * 1e7))
                if i + stride + 4 <= len(data):
                    check = struct.unpack_from('<i', data, i + stride)[0]
                    if abs(check - p1_lat) <= 1:
                        # Found! Now check RelativeDistance for each point
                        print(f"  Points start at 0x{i:04x}")
                        for pi in [0, 1, 2, len(pts) // 2, len(pts) - 1]:
                            if pi >= len(pts):
                                continue
                            poff = i + pi * stride
                            record = data[poff:poff + stride]
                            rel_dist = pts[pi].get("RelativeDistance", 0)

                            # Try u32 × 1e-6 (0 to 1000000)
                            for foff in range(8, stride - 3):
                                u32 = struct.unpack_from('<I', record, foff)[0]
                                if u32 <= 1000001:
                                    scaled = u32 / 1000000.0
                                    if abs(scaled - rel_dist) < 0.01:
                                        print(f"  Point {pi}: u32 at +{foff} = {u32} -> {scaled:.6f} (expected {rel_dist:.6f})")

                            # Try float32
                            for foff in range(8, stride - 3):
                                f32 = struct.unpack_from('<f', record, foff)[0]
                                if abs(f32 - rel_dist) < 0.01:
                                    print(f"  Point {pi}: f32 at +{foff} = {f32:.6f} (expected {rel_dist:.6f})")
                        break


def main():
    print("POC 7: Ambit3 Route Binary Format Discovery")
    print("=" * 70)

    # Load reference data
    try:
        with open("poc_reference_data.json", "r") as f:
            reference = json.load(f)
        print(f"Reference: {len(reference.get('routes', {}))} routes loaded")
        for rid, rdata in reference["routes"].items():
            pts = rdata.get("all_points", [])
            print(f"  Route {rid}: {len(pts)} points")
    except FileNotFoundError:
        print("WARNING: poc_reference_data.json not found — analysis will be limited")
        reference = {"routes": {}}

    # Connect and dump
    usb = AmbitUSB()
    try:
        info = usb.connect()
        print(f"\nConnected: {info.model} serial={info.serial} fw={'.'.join(map(str, info.firmware))}")

        # Get memory map
        mem = usb.get_memory_map()
        print(f"\nMemory areas:")
        for name, area in mem.items():
            print(f"  {name:20s}  addr=0x{area.addr:08x}  size={area.size:8d}")

        routes_area = mem.get("Routes")
        if not routes_area:
            print("ERROR: No Routes area in memory map!")
            sys.exit(1)

        # Dump Routes area
        print(f"\nDumping Routes: 0x{routes_area.addr:08x}, {routes_area.size} bytes...")
        raw = usb.read_flash(routes_area.addr, routes_area.size)
        print(f"Read {len(raw)} bytes")

        with open("routes_dump.bin", "wb") as f:
            f.write(raw)
        print("Saved to routes_dump.bin")

        # Also dump Waypoints
        wp_area = mem.get("Waypoints")
        if wp_area:
            print(f"\nDumping Waypoints: 0x{wp_area.addr:08x}, {wp_area.size} bytes...")
            wp_raw = usb.read_flash(wp_area.addr, wp_area.size)
            with open("waypoints_dump.bin", "wb") as f:
                f.write(wp_raw)
            print(f"Saved {len(wp_raw)} bytes to waypoints_dump.bin")

    finally:
        usb.close()

    # Analyze
    print("\n\n" + "#" * 70)
    print("# BINARY FORMAT ANALYSIS")
    print("#" * 70)

    analyze_header(raw)
    analyze_route_names(raw, reference)
    encodings = analyze_coordinate_encoding(raw, reference)
    stride, point_offset = analyze_route_structure(raw, reference, encodings)

    if stride and point_offset:
        analyze_distance_encoding(raw, reference, point_offset, stride)

    # Summary
    print("\n\n" + "=" * 70)
    print("SUMMARY")
    print("=" * 70)
    if encodings:
        print(f"Coordinate encodings found: {list(encodings.keys())}")
    if stride:
        print(f"Point record stride: {stride} bytes")
    if point_offset:
        print(f"First point at offset: 0x{point_offset:04x}")
    if not encodings and not stride:
        print("No coordinate matches found. The data may be compressed or use an unknown encoding.")
        print("Try running poc6_dump_routes.py for a more verbose analysis.")


if __name__ == "__main__":
    main()
