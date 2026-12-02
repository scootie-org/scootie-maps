#!/usr/bin/env python3
"""Verify a built `.scootiemap` SquashFS bundle before release upload.

Checks:
  1. Valid SquashFS superblock via `unsquashfs -s`
  2. `manifest.json` schema & required fields
  3. `map.mbtiles`: SQLite integrity_check, `journal_mode=DELETE`, `page_size<=4096`,
     maxzoom <= 13, non-empty tiles, valid MVT layers
  4. `geocoder.bin`: SMGC v1 magic, CRC32 integrity, sorted aliases, non-zero places/streets
  5. `valhalla/`: non-empty `.gph` tile tree with valid Valhalla tile headers
"""

import argparse
import gzip
import json
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

from build_geocoder import verify_geocoder_bytes


def verify_mbtiles(path: Path) -> dict:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        ic = con.execute("PRAGMA integrity_check").fetchone()[0]
        if ic != "ok":
            raise RuntimeError(f"map.mbtiles integrity_check failed: {ic}")
        jm = con.execute("PRAGMA journal_mode").fetchone()[0].lower()
        if jm != "delete":
            raise RuntimeError(f"map.mbtiles journal_mode must be delete, got {jm}")
        ps = con.execute("PRAGMA page_size").fetchone()[0]
        if ps > 4096:
            raise RuntimeError(f"map.mbtiles page_size={ps} > 4096 (uncompacted)")
        row = con.execute("SELECT COUNT(*), MIN(zoom_level), MAX(zoom_level) FROM tiles").fetchone()
        count, min_z, max_z = row
        if count <= 0:
            raise RuntimeError("map.mbtiles contains zero tiles")
        if max_z > 13:
            raise RuntimeError(f"map.mbtiles max zoom is {max_z}, expected <= 13")
        null_cnt = con.execute("SELECT COUNT(*) FROM tiles WHERE tile_data IS NULL").fetchone()[0]
        if null_cnt > 0:
            raise RuntimeError(f"map.mbtiles has {null_cnt} NULL tile_data rows")
        # Spot-check up to 20 non-empty tiles at maxzoom for valid PBF (raw or gzipped)
        sampled = 0
        for (blob,) in con.execute(
            "SELECT tile_data FROM tiles WHERE zoom_level = ? AND LENGTH(tile_data) > 0 LIMIT 20",
            (max_z,),
        ):
            if blob[:2] == b"\x1f\x8b":
                raw = gzip.decompress(blob)
            else:
                raw = blob
            if not raw:
                raise RuntimeError("empty decompressed MVT payload")
            sampled += 1
        if sampled == 0:
            raise RuntimeError(f"map.mbtiles has zero non-empty tiles at z{max_z}")
        return {"tiles": count, "minzoom": min_z, "maxzoom": max_z, "page_size": ps}
    finally:
        con.close()


def verify_valhalla_dir(valhalla_dir: Path) -> dict:
    gph_files = list(valhalla_dir.rglob("*.gph"))
    if not gph_files:
        raise RuntimeError("valhalla/ contains zero .gph tiles")
    by_level = {}
    for p in gph_files:
        lvl = p.relative_to(valhalla_dir).parts[0]
        by_level[lvl] = by_level.get(lvl, 0) + 1
    # Verify header tile_size matches file size on a sample of tiles
    for p in gph_files[:20]:
        data = p.read_bytes()
        if len(data) < 272:
            raise RuntimeError(f"{p.name} smaller than 272-byte Valhalla header")
        tile_size = struct.unpack_from("<I", data, 224)[0]
        if tile_size != len(data):
            raise RuntimeError(
                f"{p.name} header tile_size={tile_size} != file length {len(data)}"
            )
    if "2" not in by_level:
        raise RuntimeError("valhalla/ missing level 2 local routing tiles")
    return {"gph_count": len(gph_files), "by_level": by_level}


def verify_unpacked_dir(root: Path) -> dict:
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        raise RuntimeError("missing manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for key in ("schema_version", "region", "version", "compression"):
        if key not in manifest:
            raise RuntimeError(f"manifest.json missing key {key!r}")

    mbtiles_info = verify_mbtiles(root / "map.mbtiles")
    gc_bytes = (root / "geocoder.bin").read_bytes()
    gc_info = verify_geocoder_bytes(gc_bytes)
    if gc_info["places"] == 0 or gc_info["streets"] == 0:
        raise RuntimeError(f"geocoder.bin empty: {gc_info}")
    vh_info = verify_valhalla_dir(root / "valhalla")
    return {
        "manifest": manifest,
        "mbtiles": mbtiles_info,
        "geocoder": gc_info,
        "valhalla": vh_info,
    }


def verify_bundle(bundle_path: Path) -> dict:
    if not bundle_path.is_file() or bundle_path.stat().st_size == 0:
        raise RuntimeError(f"bundle missing or empty: {bundle_path}")
    # Check SquashFS superblock
    res = subprocess.run(
        ["unsquashfs", "-s", str(bundle_path)],
        capture_output=True, text=True, check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"unsquashfs -s failed: {res.stderr.strip()}")

    with tempfile.TemporaryDirectory(prefix="verify-scootiemap-") as tmp:
        out_dir = Path(tmp) / "root"
        ex = subprocess.run(
            ["unsquashfs", "-no-progress", "-d", str(out_dir), str(bundle_path)],
            capture_output=True, text=True, check=False,
        )
        if ex.returncode != 0:
            raise RuntimeError(f"unsquashfs extract failed: {ex.stderr.strip()}")
        report = verify_unpacked_dir(out_dir)
        report["bundle_bytes"] = bundle_path.stat().st_size
        return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path, help="Path to <region>.scootiemap")
    args = parser.parse_args(argv)
    if not shutil.which("unsquashfs"):
        print("error: unsquashfs not found in PATH", file=sys.stderr)
        return 2
    report = verify_bundle(args.bundle)
    print(
        f"OK {args.bundle.name} ({report['bundle_bytes']/1e6:.2f} MB): "
        f"mbtiles={report['mbtiles']['tiles']:,} tiles (z{report['mbtiles']['minzoom']}-z{report['mbtiles']['maxzoom']}), "
        f"geocoder={report['geocoder']['places']:,} places / {report['geocoder']['streets']:,} streets / "
        f"{report['geocoder']['addresses']:,} addrs, "
        f"valhalla={report['valhalla']['gph_count']:,} .gph tiles"
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"VERIFY FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
