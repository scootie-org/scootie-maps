#!/usr/bin/env python3
"""Verify a built `.scootiemap` v3 container before release upload.

Delegates container and payload validation to `scootie-mapgen scootiemap-verify`,
using `SCOOTIE_MAPGEN` when set or the sibling release build / PATH binary.
"""

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_MAPGEN = ROOT.parent / "scootie-mapgen" / "target" / "release" / "scootie-mapgen"


class VerifyError(RuntimeError):
    pass


class MapgenNotFound(VerifyError):
    pass


def resolve_mapgen() -> str:
    override = os.environ.get("SCOOTIE_MAPGEN", "")
    if override:
        if "/" in override:
            if os.path.isfile(override) and os.access(override, os.X_OK):
                return override
        else:
            found = shutil.which(override)
            if found:
                return found
        raise MapgenNotFound(
            f"scootie-mapgen not found or not executable: {override}. "
            "Build it with `cargo build --release` in ../scootie-mapgen or set SCOOTIE_MAPGEN."
        )
    if DEFAULT_MAPGEN.is_file() and os.access(DEFAULT_MAPGEN, os.X_OK):
        return str(DEFAULT_MAPGEN)
    found = shutil.which("scootie-mapgen")
    if found:
        return found
    raise MapgenNotFound(
        "scootie-mapgen not found in PATH or at "
        f"{DEFAULT_MAPGEN}. Build it with `cargo build --release` in ../scootie-mapgen "
        "or set SCOOTIE_MAPGEN."
    )


def verify_bundle(bundle_path: Path, mapgen: str | None = None) -> dict:
    if not bundle_path.is_file() or bundle_path.stat().st_size == 0:
        raise VerifyError(f"bundle missing or empty: {bundle_path}")
    mapgen = mapgen or resolve_mapgen()
    result = subprocess.run(
        [mapgen, "scootiemap-verify", "--file", str(bundle_path)],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "no output"
        raise VerifyError(
            f"scootiemap-verify failed with exit code {result.returncode}: {detail}"
        )
    return {
        "path": str(bundle_path),
        "bytes": bundle_path.stat().st_size,
        "verify_output": result.stdout.strip(),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path, help="Path to <region>.scootiemap")
    args = parser.parse_args(argv)
    try:
        mapgen = resolve_mapgen()
    except MapgenNotFound as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    report = verify_bundle(args.bundle, mapgen)
    print(f"OK {args.bundle.name} ({report['bytes'] / 1e6:.2f} MB)")
    if report["verify_output"]:
        print(report["verify_output"])
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"VERIFY FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
