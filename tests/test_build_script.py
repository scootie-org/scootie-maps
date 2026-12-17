import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


FAKE_DOCKER = """#!/usr/bin/env bash
set -euo pipefail
{ printf 'docker'; for arg in "$@"; do printf ' %s' "$arg"; done; printf '\\n'; } >> "$FAKE_LOG"
work=""
out=""
prev=""
for arg in "$@"; do
    if [[ "$prev" == "-v" && "$arg" == *:/work ]]; then
        work="${arg%:/work}"
    elif [[ "$prev" == "--output" ]]; then
        out="$arg"
    fi
    prev="$arg"
done
[[ -n "$work" && "$out" == /work/* ]] || { echo "fake docker: bad args" >&2; exit 1; }
rel="${out#/work/}"
mkdir -p "$work/$(dirname "$rel")"
printf 'SQLite format 3\\0fake tiles' > "$work/$rel"
"""

FAKE_PYTHON = """#!/usr/bin/env bash
set -euo pipefail
{ printf 'python3'; for arg in "$@"; do printf ' %s' "$arg"; done; printf '\\n'; } >> "$FAKE_LOG"
if [[ "${1:-}" == *"/build_geocoder.py" ]]; then
    out="${@: -1}"
    mkdir -p "$(dirname "$out")"
    printf 'SMGCfake-geocoder' > "$out"
    exit 0
fi
exec "$REAL_PYTHON" "$@"
"""

FAKE_MAPGEN = """#!/usr/bin/env bash
set -euo pipefail
{ printf 'mapgen'; for arg in "$@"; do printf ' %s' "$arg"; done; printf '\\n'; } >> "$FAKE_LOG"
if [[ "${1:-}" == "scootiemap-verify" ]]; then
    [[ "${2:-}" == "--file" && -s "${3:-}" ]] || exit 1
    printf 'verify ok file=%s\\n' "$3"
    exit 0
fi
if [[ "${1:-}" == "scootiemap-build" ]]; then
    out=""
    prev=""
    for arg in "$@"; do
        if [[ "$prev" == "--out" ]]; then out="$arg"; fi
        prev="$arg"
    done
    [[ -n "$out" ]] || exit 1
    mkdir -p "$(dirname "$out")"
    printf 'SCMAP03\\0fake-container' > "$out"
    printf 'built out=%s\\n' "$out"
    exit 0
fi
exit 2
"""


class TestBuildMapPackScript(unittest.TestCase):
    def _fake_env(self, tmp: Path, log: Path) -> dict:
        fakebin = tmp / "bin"
        fakebin.mkdir()
        write_executable(fakebin / "docker", FAKE_DOCKER)
        write_executable(fakebin / "python3", FAKE_PYTHON)
        write_executable(fakebin / "scootie-mapgen", FAKE_MAPGEN)
        env = os.environ.copy()
        env.update({
            "PATH": f"{fakebin}:/usr/bin:/bin",
            "SCOOTIE_MAPGEN": str(fakebin / "scootie-mapgen"),
            "FAKE_LOG": str(log),
            "REAL_PYTHON": sys.executable,
            "TMPDIR": str(tmp / "tmpdir"),
        })
        (tmp / "tmpdir").mkdir()
        return env

    def test_build_invokes_mapgen_with_expected_contract(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            log = tmp / "tools.log"
            env = self._fake_env(tmp, log)
            pbf = tmp / "bremen.osm.pbf"
            pbf.write_bytes(b"fake pbf")

            result = subprocess.run(
                [str(ROOT / "build-map-pack.sh"),
                 "--region", "bremen",
                 "--version", "maps-test",
                 "--pbf", str(pbf),
                 "--output", "out/bremen.scootiemap"],
                cwd=tmp, env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

            output = (tmp / "out" / "bremen.scootiemap").resolve()
            self.assertTrue(output.is_file())
            self.assertTrue(output.read_bytes().startswith(b"SCMAP03\0"))

            lines = log.read_text(encoding="utf-8").splitlines()
            build_lines = [
                shlex.split(line) for line in lines
                if line.startswith("mapgen scootiemap-build ")
            ]
            self.assertEqual(len(build_lines), 1, lines)
            tokens = build_lines[0]
            args = dict(zip(tokens[2::2], tokens[3::2]))
            self.assertEqual(args["--region"], "bremen")
            self.assertEqual(args["--version"], "maps-test")
            self.assertEqual(args["--pbf"], str(pbf.resolve()))
            self.assertTrue(args["--tiles"].endswith("/stage/map.mbtiles"))
            self.assertTrue(args["--geocoder"].endswith("/stage/geocoder.bin"))
            self.assertEqual(args["--out"], str(output))

            verify_lines = [
                shlex.split(line) for line in lines
                if line.startswith("mapgen scootiemap-verify ")
            ]
            self.assertEqual(verify_lines, [
                ["mapgen", "scootiemap-verify", "--file", str(output)]
            ])

            docker_lines = [line for line in lines if line.startswith("docker ")]
            self.assertEqual(len(docker_lines), 1, lines)
            self.assertIn("--output /work/stage/map.mbtiles", docker_lines[0])
            self.assertIn("tilemaker-deterministic", docker_lines[0])

            # Temp work directories are removed after the build.
            self.assertEqual(list((tmp / "tmpdir").iterdir()), [])

    def test_missing_mapgen_fails_before_running_stages(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            log = tmp / "tools.log"
            env = self._fake_env(tmp, log)
            env["SCOOTIE_MAPGEN"] = "/nonexistent/scootie-mapgen"
            pbf = tmp / "bremen.osm.pbf"
            pbf.write_bytes(b"fake pbf")

            result = subprocess.run(
                [str(ROOT / "build-map-pack.sh"),
                 "--region", "bremen",
                 "--pbf", str(pbf),
                 "--output", "out/bremen.scootiemap"],
                cwd=tmp, env=env, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("scootie-mapgen not found", result.stderr)
            self.assertIn("cargo build --release", result.stderr)
            self.assertIn("SCOOTIE_MAPGEN", result.stderr)
            self.assertFalse(log.exists())


if __name__ == "__main__":
    unittest.main()
