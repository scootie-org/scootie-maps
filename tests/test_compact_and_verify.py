import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from compact_mbtiles import compact_mbtiles  # noqa: E402


def write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


class TestCompactMbtiles(unittest.TestCase):
    def test_compact_mbtiles_rewrites_sqlite_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            mbt = Path(tmp) / "map.mbtiles"
            con = sqlite3.connect(str(mbt))
            con.execute("PRAGMA page_size = 65536")
            con.execute("PRAGMA journal_mode = WAL")
            con.execute("CREATE TABLE metadata (name TEXT, value TEXT)")
            con.execute("CREATE TABLE tiles (zoom_level INT, tile_column INT, tile_row INT, tile_data BLOB)")
            con.execute("INSERT INTO metadata VALUES ('name', 'test'), ('bounds', '13.3,52.4,13.5,52.6')")
            sample_mvt = b"\x1a\x0b\x78\x02\x0a\x07streets"
            for x in range(10):
                con.execute("INSERT INTO tiles VALUES (13, ?, 2680, ?)", (4400 + x, sample_mvt))
            con.commit()
            con.close()

            old_sz, new_sz, cnt = compact_mbtiles(mbt)
            self.assertEqual(cnt, 10)
            self.assertLess(new_sz, old_sz)

            con = sqlite3.connect(f"file:{mbt}?mode=ro", uri=True)
            try:
                self.assertEqual(con.execute("SELECT COUNT(*) FROM tiles").fetchone()[0], 10)
                self.assertEqual(con.execute("SELECT value FROM metadata WHERE name='bounds'").fetchone()[0],
                                 "13.3,52.4,13.5,52.6")
                self.assertEqual(con.execute("PRAGMA page_size").fetchone()[0], 4096)
                self.assertEqual(con.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
            finally:
                con.close()


class TestVerifyMapPackScript(unittest.TestCase):
    def _run_verify(self, tmp: Path, env_extra=None):
        env = os.environ.copy()
        env.pop("SCOOTIE_MAPGEN", None)
        env.update(env_extra or {})
        bundle = tmp / "region.scootiemap"
        bundle.write_bytes(b"SCMAP03\0container")
        return bundle, subprocess.run(
            [sys.executable, str(ROOT / "verify-map-pack.py"), str(bundle)],
            env=env, capture_output=True, text=True, check=False,
        )

    def test_verify_delegates_to_scootiemap_verify(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            log = tmp / "mapgen.log"
            fake = tmp / "scootie-mapgen"
            write_executable(fake, """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$@" > "$MAPGEN_LOG"
echo "verify ok region=test"
""")
            bundle, result = self._run_verify(tmp, {
                "SCOOTIE_MAPGEN": str(fake),
                "MAPGEN_LOG": str(log),
            })
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("OK region.scootiemap", result.stdout)
            self.assertIn("verify ok region=test", result.stdout)
            args = log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(args, ["scootiemap-verify", "--file", str(bundle)])

    def test_verify_reports_mapgen_failure(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            fake = tmp / "scootie-mapgen"
            write_executable(fake, """#!/usr/bin/env bash
echo "corrupt header" >&2
exit 1
""")
            _, result = self._run_verify(tmp, {"SCOOTIE_MAPGEN": str(fake)})
            self.assertEqual(result.returncode, 1)
            self.assertIn("VERIFY FAILED", result.stderr)
            self.assertIn("corrupt header", result.stderr)

    def test_verify_missing_mapgen_exits_2(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            _, result = self._run_verify(tmp, {"SCOOTIE_MAPGEN": "/nonexistent/scootie-mapgen"})
            self.assertEqual(result.returncode, 2)
            self.assertIn("scootie-mapgen not found", result.stderr)


if __name__ == "__main__":
    unittest.main()
