#!/usr/bin/env bash
# Build one self-contained `<region>.scootiemap` v3 container from a Geofabrik PBF.
#
# The single container file stores:
#   tiles       raw z6-13 vector tiles (roads + maxspeed + rivers/lakes)
#   router      chunked compact router pack built from the PBF
#   geocoder    compact binary offline geocoder (SMGC v1)
#   metadata    JSON/style/metadata bytes
#   index       sorted bucket tables with SHA-256 hashes and Merkle roots
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

REGION=""
PBF=""
OUTPUT=""
VERSION=""
SEQUENTIAL=0
TILEMAKER_IMAGE="${TILEMAKER_IMAGE:-tilemaker-deterministic}"
THREADS="${THREADS:-$(nproc)}"

usage() {
    cat <<EOF
Usage: $0 --region NAME --pbf FILE --output FILE.scootiemap [options]

Options:
  --region NAME            Region identifier (e.g. bayern, berlin_brandenburg)
  --pbf FILE               Input regional .osm.pbf
  --output FILE            Output .scootiemap path
  --version TAG            Release version tag (default: UTC timestamp)
  --sequential             Run Tilemaker and Geocoder sequentially instead of in parallel
  --threads N              Parallel build threads (default: nproc)

Environment:
  SCOOTIE_MAPGEN           Path to scootie-mapgen binary
                           (default: ../scootie-mapgen/target/release/scootie-mapgen
                           or scootie-mapgen in PATH)
EOF
    exit 2
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --region) REGION="$2"; shift 2 ;;
        --pbf) PBF="$2"; shift 2 ;;
        --output) OUTPUT="$2"; shift 2 ;;
        --version) VERSION="$2"; shift 2 ;;
        --sequential) SEQUENTIAL=1; shift ;;
        --threads) THREADS="$2"; shift 2 ;;
        -h|--help) usage ;;
        *) echo "Unknown option: $1" >&2; usage ;;
    esac
done

[[ -n "$REGION" && -n "$PBF" && -n "$OUTPUT" ]] || usage
[[ -f "$PBF" ]] || { echo "Input PBF not found: $PBF" >&2; exit 1; }
if [[ -z "$VERSION" ]]; then
    VERSION="maps-$(date -u +%Y%m%dT%H%M%SZ)"
fi

resolve_mapgen() {
    local candidate=""
    if [[ -n "${SCOOTIE_MAPGEN:-}" ]]; then
        candidate="$SCOOTIE_MAPGEN"
        if [[ "$candidate" != */* ]]; then
            candidate="$(command -v -- "$candidate" 2>/dev/null || true)"
        fi
    else
        local default_bin="$SCRIPT_DIR/../scootie-mapgen/target/release/scootie-mapgen"
        if [[ -x "$default_bin" ]]; then
            candidate="$default_bin"
        else
            candidate="$(command -v scootie-mapgen 2>/dev/null || true)"
        fi
    fi
    if [[ -z "$candidate" || ! -x "$candidate" ]]; then
        echo "ERROR: scootie-mapgen not found or not executable (SCOOTIE_MAPGEN='${SCOOTIE_MAPGEN:-}')." >&2
        echo "Build it with: (cd ../scootie-mapgen && cargo build --release)" >&2
        echo "Or set SCOOTIE_MAPGEN=/path/to/scootie-mapgen." >&2
        exit 1
    fi
    MAPGEN="$candidate"
}

resolve_mapgen

PBF_ABS="$(realpath "$PBF")"
OUTPUT_ABS="$(realpath -m "$OUTPUT")"
mkdir -p "$(dirname "$OUTPUT_ABS")"
rm -f "$OUTPUT_ABS"

WORK="$(mktemp -d "${TMPDIR:-/tmp}/scootiemap-${REGION}.XXXXXX")"
cleanup() { rm -rf "$WORK"; }
trap cleanup EXIT

STAGE="$WORK/stage"
mkdir -p "$STAGE"

if [[ "$SEQUENTIAL" -eq 1 ]]; then
    TM_THREADS="$THREADS"
else
    TM_THREADS=$(( THREADS > 1 ? (THREADS + 1) / 2 : 1 ))
fi
GC_THREADS=$(( THREADS > 8 ? 8 : THREADS ))

echo "=== Building ${REGION}.scootiemap (version=${VERSION}, threads=${THREADS}) ==="

# ---------------------------------------------------------------------------
# 1. Lean z6-13 uncompressed vector tiles (`map.mbtiles`)
# ---------------------------------------------------------------------------
run_tilemaker() {
    echo "[1/4] Running Tilemaker (z6-13, threads=${TM_THREADS})..."
    docker run --rm \
        --user "$(id -u):$(id -g)" \
        -v "$SCRIPT_DIR:/repo:ro" \
        -v "$WORK:/work" \
        -v "$(dirname "$PBF_ABS"):/pbf:ro" \
        -w /repo \
        "$TILEMAKER_IMAGE" \
            --threads "$TM_THREADS" \
            --config "/repo/tilemaker/config.json" \
            --process "/repo/tilemaker/process.lua" \
            --input "/pbf/$(basename "$PBF_ABS")" \
            --output "/work/stage/map.mbtiles"
}

# ---------------------------------------------------------------------------
# 2. Compact binary offline geocoder (`geocoder.bin`, SMGC v1)
# ---------------------------------------------------------------------------
run_geocoder() {
    local gc_pbf="$PBF_ABS"
    if command -v osmium >/dev/null 2>&1; then
        echo "[2/4] Pre-filtering PBF (addresses + admin boundaries) with osmium..."
        gc_pbf="$WORK/geocoder-input.osm.pbf"
        osmium tags-filter --overwrite -o "$gc_pbf" "$PBF_ABS" \
            nwr/addr:street \
            wr/boundary=administrative
    fi

    echo "[2/4] Building binary geocoder (threads=${GC_THREADS})..."
    python3 "$SCRIPT_DIR/build_geocoder.py" \
        --threads "$GC_THREADS" \
        "$gc_pbf" "$STAGE/geocoder.bin"
    rm -f "$WORK/geocoder-input.osm.pbf"
}

if [[ "$SEQUENTIAL" -eq 1 ]]; then
    run_tilemaker
    run_geocoder
else
    echo "Running Tilemaker and Geocoder pipelines in parallel..."
    ( set -o pipefail; run_tilemaker 2>&1 | sed -u 's/^/[tilemaker] /' ) &
    pid_tm=$!
    ( set -o pipefail; run_geocoder 2>&1 | sed -u 's/^/[geocoder] /' ) &
    pid_gc=$!

    fail=0
    wait "$pid_tm" || { echo "ERROR: Tilemaker pipeline failed" >&2; fail=1; }
    wait "$pid_gc" || { echo "ERROR: Geocoder pipeline failed" >&2; fail=1; }
    [[ "$fail" -eq 0 ]] || exit 1
fi

# ---------------------------------------------------------------------------
# 3. Single-file `.scootiemap` v3 container (router + tiles + geocoder + index)
# ---------------------------------------------------------------------------
echo "[3/4] Building ${OUTPUT_ABS} with scootie-mapgen..."
"$MAPGEN" scootiemap-build \
    --region "$REGION" \
    --version "$VERSION" \
    --pbf "$PBF_ABS" \
    --tiles "$STAGE/map.mbtiles" \
    --geocoder "$STAGE/geocoder.bin" \
    --out "$OUTPUT_ABS"

# ---------------------------------------------------------------------------
# 4. Verify output container
# ---------------------------------------------------------------------------
echo "[4/4] Verifying ${OUTPUT_ABS}..."
SCOOTIE_MAPGEN="$MAPGEN" python3 "$SCRIPT_DIR/verify-map-pack.py" "$OUTPUT_ABS"
ls -lh "$OUTPUT_ABS"
