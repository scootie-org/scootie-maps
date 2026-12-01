#!/usr/bin/env bash
# Build one self-contained `<region>.scootiemap` SquashFS bundle from a Geofabrik PBF.
#
# Output structure inside the SquashFS image:
#   /manifest.json       Region, version, compression, counts, component hashes
#   /map.mbtiles         Lean z0-13 vector tiles (roads + maxspeed + rivers/lakes)
#   /geocoder.bin        Compact binary offline geocoder (SMGC v1)
#   /valhalla/0,1,2/...  Pruned Valhalla tile_dir (.gph files, moped-only + public service)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

REGION=""
PBF=""
TIMEZONE="Europe/Berlin"
OUTPUT=""
VERSION=""
COMPRESSION="zstd"
MBTILES_GZIP=0
SIMPLIFY_VALHALLA=1
SIMPLIFY_TOL_M="1.5"
TILEMAKER_IMAGE="${TILEMAKER_IMAGE:-tilemaker-deterministic}"
VALHALLA_IMAGE="${VALHALLA_IMAGE:-ghcr.io/valhalla/valhalla:3.6.3}"
THREADS="${THREADS:-$(nproc)}"

usage() {
    cat <<EOF
Usage: $0 --region NAME --pbf FILE --output FILE.scootiemap [options]

Options:
  --region NAME            Region identifier (e.g. bayern, berlin_brandenburg)
  --pbf FILE               Input regional .osm.pbf
  --output FILE            Output .scootiemap path
  --timezone TZ            IANA timezone for Valhalla nodes (default: Europe/Berlin)
  --version TAG            Release version tag (default: UTC timestamp)
  --comp zstd|lz4          SquashFS compression codec (default: zstd)
  --mbtiles-gzip           Keep gzip-compressed MVT inside map.mbtiles (default: uncompressed)
  --no-simplify-valhalla   Skip 1.5 m non-junction PBF curve pre-simplification
  --simplify-tol-m FLOAT   Douglas-Peucker tolerance in meters (default: 1.5)
  --threads N              Parallel build threads (default: nproc)
EOF
    exit 2
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --region) REGION="$2"; shift 2 ;;
        --pbf) PBF="$2"; shift 2 ;;
        --output) OUTPUT="$2"; shift 2 ;;
        --timezone) TIMEZONE="$2"; shift 2 ;;
        --version) VERSION="$2"; shift 2 ;;
        --comp) COMPRESSION="$2"; shift 2 ;;
        --mbtiles-gzip) MBTILES_GZIP=1; shift ;;
        --no-simplify-valhalla) SIMPLIFY_VALHALLA=0; shift ;;
        --simplify-tol-m) SIMPLIFY_TOL_M="$2"; shift 2 ;;
        --threads) THREADS="$2"; shift 2 ;;
        -h|--help) usage ;;
        *) echo "Unknown option: $1" >&2; usage ;;
    esac
done

[[ -n "$REGION" && -n "$PBF" && -n "$OUTPUT" ]] || usage
[[ -f "$PBF" ]] || { echo "Input PBF not found: $PBF" >&2; exit 1; }
[[ "$COMPRESSION" == "zstd" || "$COMPRESSION" == "lz4" ]] || {
    echo "Unsupported --comp '$COMPRESSION' (expected zstd or lz4)" >&2
    exit 2
}
if [[ -z "$VERSION" ]]; then
    VERSION="maps-$(date -u +%Y%m%dT%H%M%SZ)"
fi

PBF_ABS="$(realpath "$PBF")"
OUTPUT_ABS="$(realpath -m "$OUTPUT")"
mkdir -p "$(dirname "$OUTPUT_ABS")"

WORK="$(mktemp -d "${TMPDIR:-/tmp}/scootiemap-${REGION}.XXXXXX")"
cleanup() { rm -rf "$WORK"; }
trap cleanup EXIT

STAGE="$WORK/stage"
mkdir -p "$STAGE/valhalla" "$WORK/vh-work"

echo "=== Building ${REGION}.scootiemap (version=${VERSION}, comp=${COMPRESSION}) ==="

# ---------------------------------------------------------------------------
# 1. Lean z0-13 vector tiles (`map.mbtiles`)
# ---------------------------------------------------------------------------
TM_CFG="$WORK/tilemaker-config.json"
python3 - "$SCRIPT_DIR/tilemaker/config.json" "$TM_CFG" "$MBTILES_GZIP" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
if sys.argv[3] == "1":
    cfg["settings"]["compress"] = "gzip"
json.dump(cfg, open(sys.argv[2], "w"), indent=2)
PY

echo "[1/5] Running Tilemaker (z0-13)..."
docker run --rm \
    -v "$SCRIPT_DIR:/repo:ro" \
    -v "$WORK:/work" \
    -v "$(dirname "$PBF_ABS"):/pbf:ro" \
    -w /repo \
    "$TILEMAKER_IMAGE" \
        --threads "$THREADS" \
        --config "/work/tilemaker-config.json" \
        --process "/repo/tilemaker/process.lua" \
        --input "/pbf/$(basename "$PBF_ABS")" \
        --output "/work/stage/map.mbtiles"

# Tilemaker container runs as root; restore ownership before compaction.
if [[ ! -w "$STAGE/map.mbtiles" ]]; then
    sudo chown "$(id -u):$(id -g)" "$STAGE/map.mbtiles"
fi
python3 "$SCRIPT_DIR/compact_mbtiles.py" "$STAGE/map.mbtiles"

# ---------------------------------------------------------------------------
# 2. Compact binary offline geocoder (`geocoder.bin`, SMGC v1)
# ---------------------------------------------------------------------------
echo "[2/5] Building binary geocoder..."
python3 "$SCRIPT_DIR/build_geocoder.py" "$PBF_ABS" "$STAGE/geocoder.bin"

# ---------------------------------------------------------------------------
# 3. Optional topology-preserving PBF curve simplification for Valhalla
# ---------------------------------------------------------------------------
VH_PBF_MOUNT="$(dirname "$PBF_ABS")"
VH_PBF_NAME="$(basename "$PBF_ABS")"
if [[ "$SIMPLIFY_VALHALLA" -eq 1 ]]; then
    echo "[3/5] Pre-simplifying road curves for Valhalla (${SIMPLIFY_TOL_M} m DP)..."
    python3 "$SCRIPT_DIR/simplify_pbf.py" \
        --tolerance-m "$SIMPLIFY_TOL_M" \
        "$PBF_ABS" "$WORK/vh-work/simplified.osm.pbf"
    VH_PBF_MOUNT="$WORK/vh-work"
    VH_PBF_NAME="simplified.osm.pbf"
else
    echo "[3/5] Skipping Valhalla PBF curve pre-simplification."
fi

# ---------------------------------------------------------------------------
# 4. Pruned Valhalla routing tiles (`tile_dir` layout, no `tiles.tar`)
# ---------------------------------------------------------------------------
echo "[4/5] Building pruned Valhalla routing tiles (tz=${TIMEZONE})..."
curl -fsSL --retry 3 \
    -o "$WORK/vh-work/default_speeds.json" \
    https://raw.githubusercontent.com/OpenStreetMapSpeeds/schema/master/default_speeds.json

curl -fsSL --retry 3 \
    -o "$WORK/vh-work/upstream-graph.lua" \
    https://raw.githubusercontent.com/valhalla/valhalla/3.6.3/lua/graph.lua

cat "$WORK/vh-work/upstream-graph.lua" "$SCRIPT_DIR/valhalla/graph-scootie.lua" \
    > "$WORK/vh-work/graph-scootie.lua"

docker run --rm \
    -v "$WORK/vh-work:/vh" \
    -v "$STAGE/valhalla:/tiles" \
    -v "$SCRIPT_DIR/admin-overlays:/admins:ro" \
    -v "$VH_PBF_MOUNT:/pbf:ro" \
    -w /vh \
    "$VALHALLA_IMAGE" bash -euo pipefail -c "
        valhalla_build_config \
            --mjolnir-tile-dir /tiles \
            --mjolnir-admin /vh/admins.sqlite \
            --mjolnir-timezone /vh/timezones.sqlite \
            --mjolnir-include-bicycle false \
            --mjolnir-include-pedestrian false \
            --mjolnir-include-driveways false \
            --mjolnir-include-construction false \
            --mjolnir-include-platforms false \
            --mjolnir-default-speeds-config /vh/default_speeds.json \
            > /vh/valhalla.json

        spatialite /vh/timezones.sqlite \"CREATE TABLE tz_world (id INTEGER PRIMARY KEY AUTOINCREMENT, TZID TEXT);
            SELECT AddGeometryColumn('tz_world','geom',4326,'MULTIPOLYGON',2);
            INSERT INTO tz_world (TZID, geom) VALUES ('${TIMEZONE}', CastToMulti(GeomFromText('POLYGON((-12 34,-12 60,30 60,30 34,-12 34))',4326)));
            SELECT CreateSpatialIndex('tz_world','geom');\"

        python3 - <<'PY'
import json
cfg = json.load(open('/vh/valhalla.json'))
cfg['mjolnir']['graph_lua_name'] = '/vh/graph-scootie.lua'
cfg['mjolnir']['data_processing']['allow_alt_name'] = False
cfg['mjolnir']['data_processing']['use_rest_area'] = False
cfg['mjolnir'].pop('tile_extract', None)
json.dump(cfg, open('/vh/valhalla.json', 'w'), indent=2)
PY

        valhalla_build_admins -c /vh/valhalla.json /admins/west-europe.osm.pbf /pbf/${VH_PBF_NAME}
        valhalla_build_tiles -c /vh/valhalla.json /pbf/${VH_PBF_NAME}
        valhalla_assign_speeds -c /vh/valhalla.json
    "

if [[ ! -w "$STAGE/valhalla" ]]; then
    sudo chown -R "$(id -u):$(id -g)" "$STAGE/valhalla"
fi

# ---------------------------------------------------------------------------
# 5. Manifest & SquashFS packaging (`<region>.scootiemap`)
# ---------------------------------------------------------------------------
echo "[5/5] Writing manifest.json and packing ${OUTPUT_ABS} (${COMPRESSION})..."
PYTHONPATH="$SCRIPT_DIR" python3 - "$STAGE" "$REGION" "$VERSION" "$COMPRESSION" "$MBTILES_GZIP" "$SIMPLIFY_VALHALLA" <<'PY'
import datetime, hashlib, json, sqlite3, sys
from pathlib import Path
from build_geocoder import verify_geocoder_bytes

stage = Path(sys.argv[1])
region, version, comp = sys.argv[2], sys.argv[3], sys.argv[4]
mbt_gzip = sys.argv[5] == "1"
simplified = sys.argv[6] == "1"

def file_sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

con = sqlite3.connect(f"file:{stage / 'map.mbtiles'}?mode=ro", uri=True)
meta = dict(con.execute("SELECT name, value FROM metadata").fetchall())
tile_count = con.execute("SELECT COUNT(*) FROM tiles").fetchone()[0]
con.close()

gc = verify_geocoder_bytes((stage / "geocoder.bin").read_bytes())
gph_files = list((stage / "valhalla").rglob("*.gph"))
vh_raw = sum(p.stat().st_size for p in gph_files)

manifest = {
    "schema_version": 1,
    "region": region,
    "version": version,
    "built_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "compression": comp,
    "mbtiles_gzip": mbt_gzip,
    "valhalla_simplified": simplified,
    "bounds": meta.get("bounds", ""),
    "mbtiles": {
        "tiles": tile_count,
        "raw_bytes": (stage / "map.mbtiles").stat().st_size,
        "sha256": file_sha256(stage / "map.mbtiles"),
    },
    "geocoder": {
        "places": gc["places"],
        "aliases": gc["aliases"],
        "streets": gc["streets"],
        "addresses": gc["addresses"],
        "raw_bytes": gc["size_bytes"],
        "sha256": file_sha256(stage / "geocoder.bin"),
    },
    "valhalla": {
        "tiles": len(gph_files),
        "raw_bytes": vh_raw,
    },
}
(stage / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
PY

SQFS_ARGS=(-b 128K -no-xattrs -all-root -noappend -processors "$THREADS")
if [[ "$COMPRESSION" == "zstd" ]]; then
    SQFS_ARGS+=(-comp zstd -Xcompression-level 19)
else
    SQFS_ARGS+=(-comp lz4 -Xhc)
fi

rm -f "$OUTPUT_ABS"
mksquashfs "$STAGE" "$OUTPUT_ABS" "${SQFS_ARGS[@]}"

python3 "$SCRIPT_DIR/verify-map-pack.py" "$OUTPUT_ABS"
ls -lh "$OUTPUT_ABS"
