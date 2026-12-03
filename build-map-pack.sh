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
ZSTD_LEVEL="${ZSTD_LEVEL:-15}"
MBTILES_GZIP=0
SIMPLIFY_VALHALLA=1
SIMPLIFY_TOL_M="1.5"
SEQUENTIAL=0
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
  --zstd-level N           SquashFS zstd compression level (default: 15)
  --mbtiles-gzip           Keep gzip-compressed MVT inside map.mbtiles (default: uncompressed)
  --no-simplify-valhalla   Skip 1.5 m non-junction PBF curve pre-simplification
  --simplify-tol-m FLOAT   Douglas-Peucker tolerance in meters (default: 1.5)
  --sequential             Run Tilemaker, Geocoder, and Valhalla sequentially instead of in parallel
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
        --zstd-level) ZSTD_LEVEL="$2"; shift 2 ;;
        --mbtiles-gzip) MBTILES_GZIP=1; shift ;;
        --no-simplify-valhalla) SIMPLIFY_VALHALLA=0; shift ;;
        --simplify-tol-m) SIMPLIFY_TOL_M="$2"; shift 2 ;;
        --sequential) SEQUENTIAL=1; shift ;;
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

if [[ "$SEQUENTIAL" -eq 1 ]]; then
    TM_THREADS="$THREADS"
else
    TM_THREADS=$(( THREADS > 1 ? (THREADS + 1) / 2 : 1 ))
fi
GC_THREADS=$(( THREADS > 8 ? 8 : THREADS ))
VH_THREADS="$THREADS"

echo "=== Building ${REGION}.scootiemap (version=${VERSION}, comp=${COMPRESSION}, threads=${THREADS}) ==="

# ---------------------------------------------------------------------------
# 1. Lean z6-13 vector tiles (`map.mbtiles`)
# ---------------------------------------------------------------------------
run_tilemaker() {
    local tm_cfg="$WORK/tilemaker-config.json"
    python3 - "$SCRIPT_DIR/tilemaker/config.json" "$tm_cfg" "$MBTILES_GZIP" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
if sys.argv[3] == "1":
    cfg["settings"]["compress"] = "gzip"
json.dump(cfg, open(sys.argv[2], "w"), indent=2)
PY

    echo "[1/5] Running Tilemaker (z6-13, threads=${TM_THREADS})..."
    docker run --rm \
        --user "$(id -u):$(id -g)" \
        -v "$SCRIPT_DIR:/repo:ro" \
        -v "$WORK:/work" \
        -v "$(dirname "$PBF_ABS"):/pbf:ro" \
        -w /repo \
        "$TILEMAKER_IMAGE" \
            --threads "$TM_THREADS" \
            --config "/work/tilemaker-config.json" \
            --process "/repo/tilemaker/process.lua" \
            --input "/pbf/$(basename "$PBF_ABS")" \
            --output "/work/stage/map.mbtiles"

    python3 "$SCRIPT_DIR/compact_mbtiles.py" "$STAGE/map.mbtiles"
}

# ---------------------------------------------------------------------------
# 2. Compact binary offline geocoder (`geocoder.bin`, SMGC v1)
# ---------------------------------------------------------------------------
run_geocoder() {
    local gc_pbf="$PBF_ABS"
    if command -v osmium >/dev/null 2>&1; then
        echo "[2/5] Pre-filtering PBF (addresses + admin boundaries) with osmium..."
        gc_pbf="$WORK/geocoder-input.osm.pbf"
        osmium tags-filter --overwrite -o "$gc_pbf" "$PBF_ABS" \
            nwr/addr:street \
            wr/boundary=administrative
    fi

    echo "[2/5] Building binary geocoder (threads=${GC_THREADS})..."
    python3 "$SCRIPT_DIR/build_geocoder.py" \
        --threads "$GC_THREADS" \
        "$gc_pbf" "$STAGE/geocoder.bin"
    rm -f "$WORK/geocoder-input.osm.pbf"
}

# ---------------------------------------------------------------------------
# 3 & 4. Pre-filtered (+ optional curve-simplified) Valhalla routing tiles
# ---------------------------------------------------------------------------
run_valhalla() {
    local vh_input="$PBF_ABS"
    if command -v osmium >/dev/null 2>&1; then
        echo "[3/5] Pre-filtering PBF (moped roads + restrictions + admins) with osmium..."
        vh_input="$WORK/vh-work/filtered.osm.pbf"
        osmium tags-filter --overwrite -o "$vh_input" "$PBF_ABS" \
            w/highway=primary,primary_link,secondary,secondary_link,tertiary,tertiary_link,unclassified,residential,living_street,service,road \
            w/route=ferry \
            'r/type=restriction*' \
            r/route=road,ferry \
            r/type=destination_sign \
            r/type=connectivity \
            r/boundary=administrative
    fi

    local vh_pbf_mount vh_pbf_name
    if [[ "$SIMPLIFY_VALHALLA" -eq 1 ]]; then
        echo "[3/5] Pre-simplifying road curves for Valhalla (${SIMPLIFY_TOL_M} m DP)..."
        python3 "$SCRIPT_DIR/simplify_pbf.py" \
            --tolerance-m "$SIMPLIFY_TOL_M" \
            "$vh_input" "$WORK/vh-work/simplified.osm.pbf"
        rm -f "$WORK/vh-work/filtered.osm.pbf"
        vh_pbf_mount="$WORK/vh-work"
        vh_pbf_name="simplified.osm.pbf"
    elif [[ "$vh_input" != "$PBF_ABS" ]]; then
        echo "[3/5] Skipping Valhalla PBF curve pre-simplification."
        vh_pbf_mount="$WORK/vh-work"
        vh_pbf_name="filtered.osm.pbf"
    else
        echo "[3/5] Skipping Valhalla PBF curve pre-simplification."
        vh_pbf_mount="$(dirname "$PBF_ABS")"
        vh_pbf_name="$(basename "$PBF_ABS")"
    fi

    echo "[4/5] Building pruned Valhalla routing tiles (tz=${TIMEZONE}, threads=${VH_THREADS})..."
    curl -fsSL --retry 3 \
        -o "$WORK/vh-work/default_speeds.json" \
        https://raw.githubusercontent.com/OpenStreetMapSpeeds/schema/master/default_speeds.json

    curl -fsSL --retry 3 \
        -o "$WORK/vh-work/upstream-graph.lua" \
        https://raw.githubusercontent.com/valhalla/valhalla/3.6.3/lua/graph.lua

    cat "$WORK/vh-work/upstream-graph.lua" "$SCRIPT_DIR/valhalla/graph-scootie.lua" \
        > "$WORK/vh-work/graph-scootie.lua"

    docker run --rm \
        --user "$(id -u):$(id -g)" \
        -v "$WORK/vh-work:/vh" \
        -v "$STAGE/valhalla:/tiles" \
        -v "$SCRIPT_DIR/admin-overlays:/admins:ro" \
        -v "$vh_pbf_mount:/pbf:ro" \
        -w /vh \
        "$VALHALLA_IMAGE" bash -euo pipefail -c "
            valhalla_build_config \
                --mjolnir-tile-dir /tiles \
                --mjolnir-admin /vh/admins.sqlite \
                --mjolnir-timezone /vh/timezones.sqlite \
                --mjolnir-concurrency ${VH_THREADS} \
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
cfg['mjolnir']['concurrency'] = ${VH_THREADS}
cfg['mjolnir']['graph_lua_name'] = '/vh/graph-scootie.lua'
cfg['mjolnir']['data_processing']['allow_alt_name'] = False
cfg['mjolnir']['data_processing']['use_rest_area'] = False
cfg['mjolnir'].pop('tile_extract', None)
json.dump(cfg, open('/vh/valhalla.json', 'w'), indent=2)
PY

            valhalla_build_admins -c /vh/valhalla.json /admins/west-europe.osm.pbf /pbf/${vh_pbf_name}
            valhalla_build_tiles -c /vh/valhalla.json /pbf/${vh_pbf_name}
            valhalla_assign_speeds -c /vh/valhalla.json
        "
}

if [[ "$SEQUENTIAL" -eq 1 ]]; then
    run_tilemaker
    run_geocoder
    run_valhalla
else
    echo "Running Tilemaker, Geocoder, and Valhalla pipelines in parallel..."
    ( set -o pipefail; run_tilemaker 2>&1 | sed -u 's/^/[tilemaker] /' ) &
    pid_tm=$!
    ( set -o pipefail; run_geocoder 2>&1 | sed -u 's/^/[geocoder] /' ) &
    pid_gc=$!
    ( set -o pipefail; run_valhalla 2>&1 | sed -u 's/^/[valhalla] /' ) &
    pid_vh=$!

    fail=0
    wait "$pid_tm" || { echo "ERROR: Tilemaker pipeline failed" >&2; fail=1; }
    wait "$pid_gc" || { echo "ERROR: Geocoder pipeline failed" >&2; fail=1; }
    wait "$pid_vh" || { echo "ERROR: Valhalla pipeline failed" >&2; fail=1; }
    [[ "$fail" -eq 0 ]] || exit 1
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
    SQFS_ARGS+=(-comp zstd -Xcompression-level "$ZSTD_LEVEL")
else
    SQFS_ARGS+=(-comp lz4 -Xhc)
fi

rm -f "$OUTPUT_ABS"
mksquashfs "$STAGE" "$OUTPUT_ABS" "${SQFS_ARGS[@]}"

python3 "$SCRIPT_DIR/verify-map-pack.py" "$OUTPUT_ABS"
ls -lh "$OUTPUT_ABS"
