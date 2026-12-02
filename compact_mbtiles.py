#!/usr/bin/env python3
"""Compact an MBTiles SQLite archive for SquashFS packaging.

Rewrites the database with:
  * PRAGMA page_size = 4096 (eliminates Tilemaker's 64 KB page slack, saving 13-17%)
  * PRAGMA journal_mode = DELETE (mandatory for read-only SquashFS mounting)
  * Tiles inserted in spatial (zoom_level, tile_column, tile_row) order so
    neighboring tiles share the same 128 KB SquashFS zstd/lz4 compression block.
"""

import argparse
import os
import sqlite3
import sys
import tempfile
from pathlib import Path


def compact_mbtiles(path: Path) -> tuple[int, int, int]:
    """Compact `path` atomically in place. Returns (old_size, new_size, tile_count)."""
    old_size = path.stat().st_size
    fd, tmp_name = tempfile.mkstemp(prefix=".compact-", suffix=".mbtiles", dir=path.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        dst = sqlite3.connect(str(tmp_path))
        dst.execute("PRAGMA page_size = 4096")
        dst.execute("PRAGMA journal_mode = DELETE")
        dst.execute("PRAGMA synchronous = OFF")
        dst.execute("CREATE TABLE metadata (name TEXT, value TEXT)")
        dst.execute("CREATE UNIQUE INDEX metadata_idx ON metadata (name)")
        dst.execute(
            "CREATE TABLE tiles ("
            "zoom_level INTEGER, tile_column INTEGER, tile_row INTEGER, tile_data BLOB)"
        )

        dst.executemany(
            "INSERT INTO metadata (name, value) VALUES (?, ?)",
            src.execute("SELECT name, value FROM metadata ORDER BY name"),
        )

        tile_count = 0
        batch = []
        for row in src.execute(
            "SELECT zoom_level, tile_column, tile_row, tile_data "
            "FROM tiles WHERE tile_data IS NOT NULL AND LENGTH(tile_data) > 0 "
            "ORDER BY zoom_level, tile_column, tile_row"
        ):
            batch.append(row)
            if len(batch) >= 2000:
                dst.executemany(
                    "INSERT INTO tiles (zoom_level, tile_column, tile_row, tile_data) "
                    "VALUES (?, ?, ?, ?)",
                    batch,
                )
                tile_count += len(batch)
                batch.clear()
        if batch:
            dst.executemany(
                "INSERT INTO tiles (zoom_level, tile_column, tile_row, tile_data) "
                "VALUES (?, ?, ?, ?)",
                batch,
            )
            tile_count += len(batch)

        dst.execute(
            "CREATE UNIQUE INDEX tile_index ON tiles (zoom_level, tile_column, tile_row)"
        )
        dst.commit()
        dst.execute("VACUUM")
        dst.execute("PRAGMA journal_mode = DELETE")
        dst.close()
        src.close()

        os.replace(tmp_path, path)
        new_size = path.stat().st_size
        return old_size, new_size, tile_count
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mbtiles", type=Path, help="Path to map.mbtiles to compact in place")
    args = parser.parse_args(argv)
    old_sz, new_sz, count = compact_mbtiles(args.mbtiles)
    print(
        f"Compacted {args.mbtiles}: {count:,} tiles, "
        f"{old_sz/1e6:.2f} MB -> {new_sz/1e6:.2f} MB ({100*new_sz/max(old_sz,1):.1f}%)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
