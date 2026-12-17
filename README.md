# Scootie Maps

Single-file `.scootiemap` v3 (`SCMAP03`) container builder for Scootie offline navigation and map rendering.

Each `<region>.scootiemap` file is a deterministic, read-only container that holds every initial map component:

```text
<region>.scootiemap
├── header            # magic SCMAP03, region/version, component descriptors, Merkle roots
├── tiles             # raw z6-13 vector tiles (roads + speed limits + rivers/lakes)
├── router            # record-addressable router row pack (SCRROW1/SCRIDX01)
├── geocoder          # record-addressable geocoder pack (SCRGEO1/SCRGIDX1), materialized as SMGC v1
├── metadata          # JSON/style/metadata bytes
└── index             # sorted per-component bucket tables with SHA-256 hashes
```

The container is not SquashFS and needs no unpacking during installation. Device tooling materializes the active map view (`map.mbtiles`, `geocoder.bin`, router pack, and manifest/index) from the container on install or update.

## Build Pipeline

`build-map-pack.sh` runs three stages:

1. Tilemaker builds lean z6-13 uncompressed vector tiles into `map.mbtiles`.
2. `build_geocoder.py` builds the canonical `geocoder.bin` (SMGC v1).
3. `scootie-mapgen scootiemap-build` builds the row-pack router and geocoder packs and packs tiles, both packs, metadata, and index into one `.scootiemap`.

## Local Usage

```bash
# 1. Build pinned deterministic Tilemaker image once
docker build -t tilemaker-deterministic tools/tilemaker

# 2. Build scootie-mapgen in the sibling repository
(cd ../scootie-mapgen && cargo build --release)

# 3. Install Python dependencies
pip install -r requirements.txt

# 4. Download a regional OSM extract
bash download-pbf.sh https://download.geofabrik.de/europe/germany/bremen-latest.osm.pbf /tmp/bremen.osm.pbf

# 5. Build the single .scootiemap container
./build-map-pack.sh \
  --region bremen \
  --pbf /tmp/bremen.osm.pbf \
  --version maps-20261201T000000Z \
  --output output/bremen.scootiemap
```

`SCOOTIE_MAPGEN` overrides the generator binary path. Without it, the script looks for `../scootie-mapgen/target/release/scootie-mapgen`, then `scootie-mapgen` in `PATH`.

Verify a built container directly:

```bash
./verify-map-pack.py output/bremen.scootiemap
# or: scootie-mapgen scootiemap-verify --file output/bremen.scootiemap
```

Install on a Scootie DBC:

```bash
scootie-map-install /path/to/bremen.scootiemap
```

## Testing

```bash
python3 -m unittest discover -s tests -v
shellcheck build-map-pack.sh download-pbf.sh
```
