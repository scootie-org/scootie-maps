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
import collections
import math
import sys
import time
from pathlib import Path

EARTH_M_PER_DEG_LAT = 111_320.0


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
    cos_lat = max(math.cos(math.radians(mid_lat)), 0.01)
    keep = [False] * n
    keep[0] = True
    keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        s, e = stack.pop()
        if e - s <= 1:
            continue
        max_d = -1.0
        max_i = -1
        a, b = coords[s], coords[e]
        for i in range(s + 1, e):
            d = _perp_dist_m(coords[i], a, b, cos_lat)
            if d > max_d:
                max_d = d
                max_i = i
        if max_d > tolerance_m and max_i != -1:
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

    class PinScanner(osmium.SimpleHandler):
        def __init__(self):
            super().__init__()
            self.node_way_refs = collections.Counter()
            self.pinned = set()

        def node(self, n):
            if len(n.tags) > 0:
                self.pinned.add(n.id)

        def way(self, w):
            if "highway" not in w.tags:
                # Non-highway ways (e.g., boundaries/buildings) don't get simplified,
                # and any shared node with a highway stays pinned.
                for nd in w.nodes:
                    self.pinned.add(nd.ref)
                return
            refs = [nd.ref for nd in w.nodes]
            if not refs:
                return
            self.pinned.add(refs[0])
            self.pinned.add(refs[-1])
            for r in refs:
                self.node_way_refs[r] += 1

        def relation(self, r):
            for m in r.members:
                if m.type == "n":
                    self.pinned.add(m.ref)

    scanner = PinScanner()
    scanner.apply_file(str(input_pbf), locations=False)
    for nid, cnt in scanner.node_way_refs.items():
        if cnt >= 2:
            scanner.pinned.add(nid)
    pinned = scanner.pinned
    del scanner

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
            if "highway" not in w.tags or len(w.nodes) <= 2:
                writer.add_way(w)
                return
            refs = []
            coords = []
            for nd in w.nodes:
                if not nd.location.valid():
                    writer.add_way(w)
                    return
                refs.append(nd.ref)
                coords.append((nd.location.lon, nd.location.lat))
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
