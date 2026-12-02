import json
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from build_geocoder import encode_geocoder, normalize  # noqa: E402
from compact_mbtiles import compact_mbtiles  # noqa: E402
import importlib.util  # noqa: E402

spec = importlib.util.spec_from_file_location("verify_map_pack", ROOT / "verify-map-pack.py")
verify_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify_mod)


class TestCompactAndVerifyBundle(unittest.TestCase):
    def test_compact_and_verify_end_to_end_scootiemap(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / "stage"
            (stage / "valhalla" / "2" / "000").mkdir(parents=True)

            # 1. Create bloated 64KB-page WAL mbtiles and compact it
            mbt = stage / "map.mbtiles"
            con = sqlite3.connect(str(mbt))
            con.execute("PRAGMA page_size = 65536")
            con.execute("PRAGMA journal_mode = WAL")
            con.execute("CREATE TABLE metadata (name TEXT, value TEXT)")
            con.execute("CREATE TABLE tiles (zoom_level INT, tile_column INT, tile_row INT, tile_data BLOB)")
            con.execute("INSERT INTO metadata VALUES ('name', 'test'), ('bounds', '13.3,52.4,13.5,52.6')")
            # Minimal valid raw MVT layer message plus empty 0-byte z0-z5 tiles
            for z in range(6):
                con.execute("INSERT INTO tiles VALUES (?, 0, 0, ?)", (z, b""))
            sample_mvt = b"\x1a\x0b\x78\x02\x0a\x07streets"
            for x in range(10):
                con.execute("INSERT INTO tiles VALUES (13, ?, 2680, ?)", (4400 + x, sample_mvt))
            con.commit()
            con.close()

            old_sz, new_sz, cnt = compact_mbtiles(mbt)
            self.assertEqual(cnt, 10)
            self.assertLess(new_sz, old_sz)

            # 2. Write geocoder.bin
            gc_blob = encode_geocoder([{
                "name": "Berlin",
                "admin_level": 4,
                "population": 3700000,
                "centroid_lat": 52.52,
                "centroid_lon": 13.405,
                "aliases": [("Berlin", normalize("Berlin"))],
                "streets": [{
                    "display": "Alexanderplatz",
                    "postcode": "10178",
                    "centroid_lat": 52.5219,
                    "centroid_lon": 13.4132,
                    "houses": [("1", 52.5219, 13.4132), ("2", 52.5220, 13.4133)],
                }],
            }])
            (stage / "geocoder.bin").write_bytes(gc_blob)

            # 3. Write minimal valid 272-byte Valhalla .gph tile
            gph = bytearray(272)
            struct.pack_into("<I", gph, 224, 272)
            (stage / "valhalla" / "2" / "000" / "001.gph").write_bytes(gph)

            # 4. Write manifest.json
            (stage / "manifest.json").write_text(json.dumps({
                "schema_version": 1,
                "region": "berlin_test",
                "version": "maps-20261201T000000Z",
                "compression": "zstd",
            }), encoding="utf-8")

            # Verify unpacked dir directly
            rep = verify_mod.verify_unpacked_dir(stage)
            self.assertEqual(rep["mbtiles"]["tiles"], 10)
            self.assertEqual(rep["geocoder"]["addresses"], 2)
            self.assertEqual(rep["valhalla"]["gph_count"], 1)

            # If mksquashfs + unsquashfs are present, test real .scootiemap SquashFS-zstd bundle!
            if shutil.which("mksquashfs") and shutil.which("unsquashfs"):
                bundle = Path(tmp) / "berlin_test.scootiemap"
                subprocess.run(
                    ["mksquashfs", str(stage), str(bundle),
                     "-comp", "zstd", "-Xcompression-level", "19", "-b", "128K",
                     "-no-xattrs", "-all-root", "-noappend"],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                rep2 = verify_mod.verify_bundle(bundle)
                self.assertGreater(rep2["bundle_bytes"], 0)
                self.assertEqual(rep2["geocoder"]["places"], 1)


if __name__ == "__main__":
    unittest.main()
