#!/usr/bin/env python3
"""Topology-preserving PBF curve pre-simplification for Valhalla input.

Reduces Valhalla EdgeInfo polyline shape size (~20-30%) with zero routing or
topology changes by running Douglas-Peucker (default 1.5 m tolerance) strictly on
non-junction intermediate vertices of drivable OSM road ways:
  * Preserves way endpoints (first & last node)
  * Preserves every node shared by >= 2 ways (intersections!)
  * Preserves every tagged node (barriers, traffic signals, crossings, stops, ...)
  * Preserves every node referenced by any relation (turn restrictions, routes, ...)
"""

import argparse
import math
import sys
import time
from pathlib import Path

EARTH_M_PER_DEG_LAT = 111_320.0

# Mirror valhalla/graph-scootie.lua so we never spend CPU simplifying ways that
# Valhalla immediately discards (even if simplify_pbf.py is run on an unfiltered PBF).
DROPPED_HIGHWAYS = frozenset({
    "motorway",
    "motorway_link",
    "trunk",
    "trunk_link",
    "track",
    "footway",
    "path",
    "cycleway",
    "steps",
    "pedestrian",
    "bridleway",
    "busway",
    "raceway",
    "construction",
    "proposed",
    "corridor",
    "via_ferrata",
})

DROPPED_SERVICE_SUBTYPES = frozenset({
    "driveway",
    "parking_aisle",
    "alley",
    "drive-through",
    "emergency_access",
})


def is_simplifiable_road(tags) -> bool:
    """Return True if a way's tags represent a moped-routable road worth simplifying."""
    hw = tags.get("highway")
    if not hw or hw in DROPPED_HIGHWAYS:
        return False
    if hw == "service" and tags.get("service") in DROPPED_SERVICE_SUBTYPES:
        return False
    return True


def _perp_dist_m(p, a, b, cos_lat: float) -> float:
    """Perpendicular distance in meters from point p=(lon,lat) to segment a->b."""
    ax, ay = a[0] * cos_lat * EARTH_M_PER_DEG_LAT, a[1] * EARTH_M_PER_DEG_LAT
    bx, by = b[0] * cos_lat * EARTH_M_PER_DEG_LAT, b[1] * EARTH_M_PER_DEG_LAT
    px, py = p[0] * cos_lat * EARTH_M_PER_DEG_LAT, p[1] * EARTH_M_PER_DEG_LAT
    dx, dy = bx - ax, by - ay
    seg_sq = dx * dx + dy * dy
    if seg_sq == 0.0:
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / seg_sq
    t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    cx, cy = ax + t * dx, ay + t * dy
    return math.hypot(px - cx, py - cy)


def simplify_chain_dp(coords: list, tolerance_m: float) -> list:
    """Iterative Douglas-Peucker on a list of (lon, lat); returns kept indices."""
    n = len(coords)
    if n <= 2 or tolerance_m <= 0.0:
        return list(range(n))
    mid_lat = coords[n // 2][1]
    scale_x = max(math.cos(math.radians(mid_lat)), 0.01) * EARTH_M_PER_DEG_LAT
    scale_y = EARTH_M_PER_DEG_LAT
    xs = [c[0] * scale_x for c in coords]
    ys = [c[1] * scale_y for c in coords]
    tol_sq = tolerance_m * tolerance_m

    keep = [False] * n
    keep[0] = True
    keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        s, e = stack.pop()
        if e - s <= 1:
            continue
        ax, ay = xs[s], ys[s]
        dx = xs[e] - ax
        dy = ys[e] - ay
        seg_sq = dx * dx + dy * dy
        max_d_sq = -1.0
        max_i = -1
        if seg_sq == 0.0:
            for i in range(s + 1, e):
                ex = xs[i] - ax
                ey = ys[i] - ay
                d_sq = ex * ex + ey * ey
                if d_sq > max_d_sq:
                    max_d_sq = d_sq
                    max_i = i
        else:
            inv_seg_sq = 1.0 / seg_sq
            for i in range(s + 1, e):
                px = xs[i] - ax
                py = ys[i] - ay
                t = (px * dx + py * dy) * inv_seg_sq
                if t <= 0.0:
                    d_sq = px * px + py * py
                elif t >= 1.0:
                    ex = xs[i] - xs[e]
                    ey = ys[i] - ys[e]
                    d_sq = ex * ex + ey * ey
                else:
                    ex = px - t * dx
                    ey = py - t * dy
                    d_sq = ex * ex + ey * ey
                if d_sq > max_d_sq:
                    max_d_sq = d_sq
                    max_i = i
        if max_d_sq > tol_sq and max_i != -1:
            keep[max_i] = True
            stack.append((s, max_i))
            stack.append((max_i, e))
    return [i for i, k in enumerate(keep) if k]


def simplify_way_nodes(node_ids: list, coords: list, pinned: set, tolerance_m: float) -> list:
    """Simplify a way's node list while keeping all pinned indices & endpoints intact.

    `pinned` is a set of node IDs that MUST NOT be removed (intersections, tagged
    nodes, relation members).
    """
    n = len(node_ids)
    if n <= 2 or tolerance_m <= 0.0:
        return list(node_ids)
    # Split way at every pinned node into independent sub-chains
    out = []
    seg_start = 0
    for i in range(1, n):
        if i == n - 1 or node_ids[i] in pinned:
            sub_coords = coords[seg_start : i + 1]
            kept_rel = simplify_chain_dp(sub_coords, tolerance_m)
            for k in kept_rel:
                idx = seg_start + k
                if not out or out[-1] != node_ids[idx] or idx == n - 1:
                    out.append(node_ids[idx])
            seg_start = i
    return out


def simplify_pbf(input_pbf: Path, output_pbf: Path, tolerance_m: float = 1.5) -> dict:
    """Two-pass topology-preserving PBF curve simplification."""
    import osmium

    t0 = time.monotonic()

    # Pass 1: filter in C++ so untagged nodes (~98%) and non-highway ways never cross into Python.
    pinned = set()
    seen_once = set()
    fp = (
        osmium.FileProcessor(str(input_pbf))
        .with_filter(osmium.filter.EmptyTagFilter().enable_for(osmium.osm.NODE))
        .with_filter(osmium.filter.KeyFilter("highway").enable_for(osmium.osm.WAY))
    )
    for obj in fp:
        if obj.is_node():
            pinned.add(obj.id)
        elif obj.is_way():
            if not is_simplifiable_road(obj.tags):
                continue
            first_ref = None
            last_ref = None
            for nd in obj.nodes:
                r = nd.ref
                if first_ref is None:
                    first_ref = r
                last_ref = r
                if r in seen_once:
                    pinned.add(r)
                else:
                    seen_once.add(r)
            if first_ref is not None:
                pinned.add(first_ref)
                pinned.add(last_ref)
        elif obj.is_relation():
            for m in obj.members:
                if m.type == "n":
                    pinned.add(m.ref)
    del seen_once

    nodes_before = 0
    nodes_after = 0
    ways_simplified = 0

    if output_pbf.exists():
        output_pbf.unlink()
    writer = osmium.SimpleWriter(str(output_pbf))

    class Simplifier(osmium.SimpleHandler):
        def node(self, n):
            writer.add_node(n)

        def way(self, w):
            nonlocal nodes_before, nodes_after, ways_simplified
            if len(w.nodes) <= 2 or not is_simplifiable_road(w.tags):
                writer.add_way(w)
                return
            refs = []
            coords = []
            for nd in w.nodes:
                loc = nd.location
                if not loc.valid():
                    writer.add_way(w)
                    return
                refs.append(nd.ref)
                coords.append((loc.lon, loc.lat))
            nodes_before += len(refs)
            kept = simplify_way_nodes(refs, coords, pinned, tolerance_m)
            nodes_after += len(kept)
            if len(kept) < len(refs):
                ways_simplified += 1
                mw = osmium.osm.mutable.Way(w)
                mw.nodes = kept
                writer.add_way(mw)
            else:
                writer.add_way(w)

        def relation(self, r):
            writer.add_relation(r)

    try:
        Simplifier().apply_file(str(input_pbf), locations=True, idx="flex_mem")
    finally:
        writer.close()

    elapsed = time.monotonic() - t0
    dropped = nodes_before - nodes_after
    pct = 100.0 * dropped / max(nodes_before, 1)
    print(
        f"Simplified {input_pbf.name} ({tolerance_m} m DP): "
        f"dropped {dropped:,}/{nodes_before:,} road vertices ({pct:.1f}%) "
        f"across {ways_simplified:,} ways in {elapsed:.1f}s",
        flush=True,
    )
    return {
        "nodes_before": nodes_before,
        "nodes_after": nodes_after,
        "ways_simplified": ways_simplified,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="Input .osm.pbf")
    parser.add_argument("output", type=Path, help="Output simplified .osm.pbf")
    parser.add_argument(
        "--tolerance-m", type=float, default=1.5,
        help="Douglas-Peucker tolerance in meters (default: 1.5)",
    )
    args = parser.parse_args(argv)
    simplify_pbf(args.input, args.output, args.tolerance_m)
    return 0


if __name__ == "__main__":
    sys.exit(main())
