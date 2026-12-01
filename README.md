# Scootie Maps

Consolidated single-artifact `.scootiemap` generator for Scootie offline navigation and map rendering.

Each `<region>.scootiemap` file is a read-only `SquashFS` image (`zstd -19`, 128 KB blocks by default; optional `lz4 -Xhc`) that mounts directly on the i.MX6 DBC at `/run/maps` with **zero unpacking**:

```text
/run/maps/
├── manifest.json        # Region metadata, version, counts, component SHA-256s
├── map.mbtiles          # Lean z0-13 vector tiles (moped roads + motorways/trunks + rivers/lakes, kind + maxspeed)
├── geocoder.bin         # Compact binary offline geocoder (SMGC v1: places, aliases, streets, delta-packed house numbers)
└── valhalla/            # Pruned Valhalla 3.6.3 tile_dir (0/1/2/*.gph, moped + public service roads, 1.5 m curve-simplified)
```

## Size Reduction vs Legacy Tiles

| Region | Legacy (`osm` + `valhalla`) | `.scootiemap` (`zstd -19`) |
|---|---:|---:|
| Berlin + Brandenburg | 327 MB | ~42–48 MB (~13%–15%) |
| Nordrhein-Westfalen | 936 MB | ~115–133 MB (~12%–14%) |
| Bayern | 1,065 MB | ~122–140 MB (~12%–13%) |
| Netherlands | 1,087 MB | ~132–152 MB (~12%–14%) |

## Local Usage

```bash
# 1. Build pinned deterministic Tilemaker image once
docker build -t tilemaker-deterministic tools/tilemaker

# 2. Install Python dependencies
pip install -r requirements.txt

# 3. Download a regional OSM extract
bash download-pbf.sh https://download.geofabrik.de/europe/germany/bremen-latest.osm.pbf /tmp/bremen.osm.pbf

# 4. Build and verify the single .scootiemap bundle
./build-map-pack.sh \
  --region bremen \
  --pbf /tmp/bremen.osm.pbf \
  --timezone Europe/Berlin \
  --output output/bremen.scootiemap
```

Install on a Scootie DBC:

```bash
scootie-map-install /path/to/bremen.scootiemap
```

## Testing

```bash
python3 -m unittest discover -s tests
shellcheck build-map-pack.sh download-pbf.sh
```
