#!/usr/bin/env python3
"""Build the compact binary offline geocoder (`geocoder.bin`, SMGC v1) from an OSM PBF.

Replaces both the MVT zoom-14 `addresses` layer and the 5 SQLite `places*` tables
(dropping unused `polygon_wkb` geometry) with a single flat, memory-mappable binary
index designed for zero-dependency, near-zero-RAM prefix lookup on the i.MX6 DBC.

Binary format (SMGC v1, little-endian):
  Header (64 B):
    magic[4]="SMGC", version(u32)=1, flags(u32)=0, crc32(u32) over payload[64:],
    place_count(u32), alias_count(u32), street_count(u32), address_count(u32),
    strings_off(u32), strings_len(u32), places_off(u32), aliases_off(u32),
    streets_off(u32), houses_off(u32), houses_len(u32), reserved(u32)=0
  StringPool:  deduplicated UTF-8 bytes
  Places[]:    32 B each (<IHBBIIiiII)
  Aliases[]:   16 B each (<IHHII), sorted by (norm_bytes, place_idx)
  Streets[]:   36 B each (<IHHIIBBHiiII), grouped per place, sorted by (norm_bytes, pc_bytes)
  HouseBlobs:  per-street varint count + entries of:
                 hdr(u8): bit7=abs_coords, bits0..6=hn_len
                 hn_utf8[hn_len]
                 if abs_coords==0: dlat_e5(i16), dlon_e5(i16) relative to street centroid
                 if abs_coords==1: lat_e6(i32), lon_e6(i32)
"""

import argparse
import collections
import math
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import os
import re
import struct
import sys
import time
import zlib
from pathlib import Path

MAGIC = b"SMGC"
VERSION = 1
HEADER_FMT = "<4s15I"
HEADER_SIZE = struct.calcsize(HEADER_FMT)
assert HEADER_SIZE == 64

PLACE_FMT = "<IHBBIIiiII"
PLACE_SIZE = struct.calcsize(PLACE_FMT)
assert PLACE_SIZE == 32

ALIAS_FMT = "<IHHII"
ALIAS_SIZE = struct.calcsize(ALIAS_FMT)
assert ALIAS_SIZE == 16

STREET_FMT = "<IHHIIBBHiiII"
STREET_SIZE = struct.calcsize(STREET_FMT)
assert STREET_SIZE == 36

SIMPLIFY_TOLERANCE_DEG = 0.0005  # ~50 m for PIP boundary polygons
ADMIN_LEVELS = {"4", "6", "8", "9"}
DIRECTION_STOP = {"West", "Ost", "Nord", "Süd"}
GENERIC_DISTRICT_WORDS = {
    "bezirk",
    "stadtbezirk",
    "ortsbezirk",
    "stadtteil",
    "ortsteil",
    "arrondissement",
    "quartier",
    "secteur",
    "kreis",
}
LEADING_DISTRICT_NUM_RE = re.compile(r"^\d+(?:(?:\.|\s*[-–:/])\s*|\s+)")
STREET_NAME_SUFFIX_RE = re.compile(
    r"(straße|strasse|weg|allee|gasse|platz|ring)$", re.IGNORECASE
)
NATURAL_HN_RE = re.compile(r"^(\d+)(.*)$")


@lru_cache(maxsize=262144)
def normalize(name: str) -> str:
    """Fold place/street names to normalized ASCII search keys.

    MUST match `scootie-ui/src/geocoder.rs::normalize()` byte-for-byte.
    Tested against `tests/normalize_cases.txt` in both Python and Rust.
    """
    out = []
    for c in name:
        u = ord(c)
        if u in (0x00C4, 0x00E4):
            out.append("ae")
        elif u in (0x00D6, 0x00F6):
            out.append("oe")
        elif u in (0x00DC, 0x00FC):
            out.append("ue")
        elif u == 0x00DF:
            out.append("ss")
        elif u in (0x00C0, 0x00E0, 0x00C1, 0x00E1, 0x00C2, 0x00E2,
                   0x00C3, 0x00E3, 0x00C5, 0x00E5):
            out.append("a")
        elif u in (0x00C7, 0x00E7):
            out.append("c")
        elif u in (0x00C8, 0x00E8, 0x00C9, 0x00E9,
                   0x00CA, 0x00EA, 0x00CB, 0x00EB):
            out.append("e")
        elif u in (0x00CC, 0x00EC, 0x00CD, 0x00ED,
                   0x00CE, 0x00EE, 0x00CF, 0x00EF):
            out.append("i")
        elif u in (0x00D1, 0x00F1):
            out.append("n")
        elif u in (0x00D2, 0x00F2, 0x00D3, 0x00F3, 0x00D4, 0x00F4,
                   0x00D5, 0x00F5, 0x00D8, 0x00F8):
            out.append("o")
        elif u in (0x00D9, 0x00F9, 0x00DA, 0x00FA, 0x00DB, 0x00FB):
            out.append("u")
        elif u in (0x00DD, 0x00FD, 0x0178, 0x00FF):
            out.append("y")
        elif u in (0x0152, 0x0153):
            out.append("oe")
        elif u in (0x00C6, 0x00E6):
            out.append("ae")
        elif c.isalnum():
            out.append(c.lower())
        elif c in (" ", "-"):
            out.append(c)
    r = "".join(out)
    r = r.replace("str ", "strasse ")
    if r.endswith("str"):
        r = r[:-3] + "strasse"
    r = r.replace("pl ", "platz ")
    if r.endswith("pl"):
        r = r[:-2] + "platz"
    return r


def _clean_place_alias(raw: str) -> str:
    """Strip numbered district prefixes (e.g. `01 Altstadt-Lehel` -> `Altstadt-Lehel`)
    and drop non-alphabetic / purely generic numbered district names."""
    s = raw.strip()
    if not s:
        return ""
    if s[0].isdigit():
        s = LEADING_DISTRICT_NUM_RE.sub("", s).strip()
        if not s or s[0].isdigit() or normalize(s) in GENERIC_DISTRICT_WORDS:
            return ""
    return s


def gen_aliases(tags: dict, name: str):
    """Yield (display, normalized) pairs for all searchable name variants of a place.

    Every emitted alias normalizes to start with an ASCII letter (`a`..`z`) so
    numbered OSM districts (`01 Altstadt-Lehel`, `1. Bezirk`) and numeric
    `alt_name`/`old_name` tags never pollute the city selector with digits.
    """
    seen = {}

    def add(raw: str):
        disp = _clean_place_alias(raw)
        if not disp:
            return
        nrm = normalize(disp)
        if not nrm or not ("a" <= nrm[0] <= "z") or nrm in seen:
            return
        seen[nrm] = disp

    cleaned_name = _clean_place_alias(name) if name else ""
    if cleaned_name:
        add(cleaned_name)
    for src_key in ("name:de", "name:en", "name:nl", "name:fr",
                    "name:lb", "name:it", "alt_name", "old_name"):
        v = tags.get(src_key)
        if not v:
            continue
        for part in re.split(r"[;,]", v):
            p = part.strip()
            if p:
                add(p)
    if cleaned_name and "-" in cleaned_name:
        for seg in cleaned_name.split("-"):
            seg = seg.strip()
            if len(seg) >= 4 and seg not in DIRECTION_STOP:
                add(seg)
    return [(disp, nrm) for nrm, disp in seen.items()]


def natural_hn_key(hn: str):
    """Sort house numbers naturally: 1, 1a, 2, 10, 10b, non-numeric last."""
    m = NATURAL_HN_RE.match(hn.strip())
    if m:
        return (0, int(m.group(1)), m.group(2).lower(), hn)
    return (1, 0, hn.lower(), hn)


def encode_varint(v: int) -> bytes:
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def decode_varint(buf: bytes, pos: int):
    val = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7


class StringPool:
    def __init__(self):
        self._buf = bytearray()
        self._map = {}

    def intern(self, s: str, max_len: int = 65535):
        raw = s.encode("utf-8")[:max_len]
        # Ensure we didn't split a multibyte UTF-8 sequence when truncating
        raw = raw.decode("utf-8", errors="ignore").encode("utf-8")
        hit = self._map.get(raw)
        if hit is not None:
            return hit
        off = len(self._buf)
        self._buf.extend(raw)
        pair = (off, len(raw))
        self._map[raw] = pair
        return pair

    @property
    def data(self) -> bytes:
        return bytes(self._buf)


def _centroid_e5_from_e6(value_e6: int) -> int:
    """Round a 1e-6 street centroid to 1e-5 exactly like the readers
    (`rust_round(lat_e6 / 1e6 * 1e5)`), avoiding Python's float ties-to-even
    mismatch between encoder and decoder."""
    if value_e6 >= 0:
        return int(math.floor(value_e6 / 10.0 + 0.5))
    return int(math.ceil(value_e6 / 10.0 - 0.5))


def encode_house_blob(centroid_lat: float, centroid_lon: float, houses: list) -> bytes:
    """Encode a street's house numbers: list of (housenumber, lat, lon)."""
    if not houses:
        return b""
    # Deduplicate exact same house number on the same street (keep first)
    dedup = {}
    for hn, lat, lon in houses:
        hn_clean = hn.strip()
        if not hn_clean or hn_clean in dedup:
            continue
        dedup[hn_clean] = (lat, lon)
    ordered = sorted(dedup.items(), key=lambda kv: natural_hn_key(kv[0]))

    c_lat_e5 = _centroid_e5_from_e6(round(centroid_lat * 1e6))
    c_lon_e5 = _centroid_e5_from_e6(round(centroid_lon * 1e6))
    out = bytearray(encode_varint(len(ordered)))
    for hn, (lat, lon) in ordered:
        hb = hn.encode("utf-8")[:127]
        hb = hb.decode("utf-8", errors="ignore").encode("utf-8")
        dlat = round(lat * 1e5) - c_lat_e5
        dlon = round(lon * 1e5) - c_lon_e5
        if -32768 <= dlat <= 32767 and -32768 <= dlon <= 32767:
            out.append(len(hb))
            out.extend(hb)
            out.extend(struct.pack("<hh", dlat, dlon))
        else:
            out.append(0x80 | len(hb))
            out.extend(hb)
            out.extend(struct.pack("<ii", round(lat * 1e6), round(lon * 1e6)))
    return bytes(out)


def encode_geocoder(places_data: list) -> bytes:
    """Encode structured place/street/house records into SMGC v1 bytes.

    Each item in `places_data` is a dict:
      {
        "name": str,
        "admin_level": int,
        "population": int,
        "centroid_lat": float,
        "centroid_lon": float,
        "aliases": [(display, norm), ...],
        "streets": [
           {
             "display": str,
             "postcode": str,
             "centroid_lat": float,
             "centroid_lon": float,
             "houses": [(housenumber, lat, lon), ...],
           }, ...
        ]
      }
    """
    pool = StringPool()
    places_buf = bytearray()
    alias_entries = []
    streets_buf = bytearray()
    houses_buf = bytearray()

    # Deterministic order: larger/more populated places first, then name.
    ordered_places = sorted(
        places_data,
        key=lambda p: (-p.get("population", 0), -len(p.get("streets", ())), normalize(p["name"]), p["name"]),
    )

    total_streets = 0
    total_addresses = 0

    for place_idx, p in enumerate(ordered_places):
        name_off, name_len = pool.intern(p["name"])
        street_start = total_streets

        # Sort streets within this place by (norm, postcode, display)
        prepared_streets = []
        for st in p.get("streets", ()):
            norm = normalize(st["display"])
            if not norm:
                continue
            pc = (st.get("postcode") or "").strip()
            prepared_streets.append((norm.encode("utf-8"), pc.encode("utf-8"), norm, pc, st))
        prepared_streets.sort(key=lambda item: (item[0], item[1], item[4]["display"]))

        place_addr_count = 0
        for _, _, norm, pc, st in prepared_streets:
            norm_off, norm_len = pool.intern(norm)
            disp_off, disp_len = pool.intern(st["display"])
            pc_off, pc_len = pool.intern(pc, max_len=255)
            clat = st["centroid_lat"]
            clon = st["centroid_lon"]
            houses = st.get("houses") or []
            blob = encode_house_blob(clat, clon, houses)
            if blob:
                hn_off = len(houses_buf)
                hn_len = len(blob)
                houses_buf.extend(blob)
                # Count deduplicated houses encoded in blob
                cnt, _ = decode_varint(blob, 0)
                place_addr_count += cnt
                total_addresses += cnt
            else:
                hn_off = 0
                hn_len = 0
            streets_buf.extend(struct.pack(
                STREET_FMT,
                norm_off, norm_len, disp_len, disp_off,
                pc_off, pc_len, 0, 0,
                round(clat * 1e6), round(clon * 1e6),
                hn_off, hn_len,
            ))
            total_streets += 1

        street_count = total_streets - street_start
        places_buf.extend(struct.pack(
            PLACE_FMT,
            name_off, name_len, p.get("admin_level", 8) & 0xFF, 0,
            min(p.get("population", 0), 0xFFFFFFFF),
            min(place_addr_count, 0xFFFFFFFF),
            round(p["centroid_lat"] * 1e6),
            round(p["centroid_lon"] * 1e6),
            street_start, street_count,
        ))

        aliases = p.get("aliases")
        if aliases is None:
            aliases = [(p["name"], normalize(p["name"]))]
        for disp, norm in aliases:
            if not norm or not ("a" <= norm[0] <= "z"):
                continue
            norm_off, norm_len = pool.intern(norm)
            disp_off, disp_len = pool.intern(disp)
            alias_entries.append((norm.encode("utf-8"), place_idx, norm_off, norm_len, disp_len, disp_off))

    alias_entries.sort(key=lambda e: (e[0], e[1]))
    aliases_buf = bytearray()
    for _, place_idx, norm_off, norm_len, disp_len, disp_off in alias_entries:
        aliases_buf.extend(struct.pack(ALIAS_FMT, norm_off, norm_len, disp_len, disp_off, place_idx))

    strings_bytes = pool.data
    # Pad sections to 4-byte boundaries for clean aligned mmap access on ARMv7
    def pad4(buf: bytes) -> bytes:
        rem = len(buf) % 4
        return buf if rem == 0 else buf + b"\x00" * (4 - rem)

    strings_padded = pad4(strings_bytes)
    strings_off = HEADER_SIZE
    places_off = strings_off + len(strings_padded)
    aliases_off = places_off + len(places_buf)
    streets_off = aliases_off + len(aliases_buf)
    houses_off = streets_off + len(streets_buf)

    payload = b"".join([strings_padded, places_buf, aliases_buf, streets_buf, houses_buf])
    crc = zlib.crc32(payload) & 0xFFFFFFFF

    header = struct.pack(
        HEADER_FMT,
        MAGIC, VERSION, 0, crc,
        len(ordered_places), len(alias_entries), total_streets, total_addresses,
        strings_off, len(strings_bytes),
        places_off, aliases_off, streets_off,
        houses_off, len(houses_buf), 0,
    )
    return header + payload


def verify_geocoder_bytes(data: bytes) -> dict:
    """Reference reader/verifier for SMGC v1 bytes; returns header summary dict."""
    if len(data) < HEADER_SIZE:
        raise ValueError("geocoder file truncated before header")
    fields = struct.unpack_from(HEADER_FMT, data, 0)
    (magic, version, flags, crc,
     place_cnt, alias_cnt, street_cnt, addr_cnt,
     str_off, str_len, places_off, aliases_off, streets_off,
     houses_off, houses_len, _res) = fields
    if magic != MAGIC:
        raise ValueError(f"bad geocoder magic: {magic!r}")
    if version != VERSION:
        raise ValueError(f"unsupported geocoder version: {version}")
    actual_crc = zlib.crc32(memoryview(data)[HEADER_SIZE:]) & 0xFFFFFFFF
    if actual_crc != crc:
        raise ValueError(f"geocoder CRC mismatch: expected {crc:#x}, got {actual_crc:#x}")
    expected_end = houses_off + houses_len
    if expected_end > len(data):
        raise ValueError("geocoder sections exceed file size")
    if places_off + place_cnt * PLACE_SIZE > aliases_off:
        raise ValueError("places section overlaps aliases")
    if aliases_off + alias_cnt * ALIAS_SIZE > streets_off:
        raise ValueError("aliases section overlaps streets")
    if streets_off + street_cnt * STREET_SIZE > houses_off:
        raise ValueError("streets section overlaps houses")

    # Verify alias sort order
    prev_key = b""
    for i in range(alias_cnt):
        n_off, n_len, _d_len, _d_off, p_idx = struct.unpack_from(ALIAS_FMT, data, aliases_off + i * ALIAS_SIZE)
        if p_idx >= place_cnt:
            raise ValueError(f"alias {i} references out-of-range place {p_idx}")
        key = data[str_off + n_off : str_off + n_off + n_len]
        if key < prev_key:
            raise ValueError(f"aliases not sorted at index {i}: {key!r} < {prev_key!r}")
        prev_key = key

    return {
        "version": version,
        "flags": flags,
        "places": place_cnt,
        "aliases": alias_cnt,
        "streets": street_cnt,
        "addresses": addr_cnt,
        "size_bytes": len(data),
    }


def decode_street_houses(data: bytes, street_idx: int) -> list:
    """Decode all (housenumber, lat, lon) entries for a street index."""
    fields = struct.unpack_from(HEADER_FMT, data, 0)
    streets_off = fields[12]
    houses_off = fields[13]
    _, _, _, _, _, _, _, _, lat_e6, lon_e6, hn_off, hn_len = struct.unpack_from(
        STREET_FMT, data, streets_off + street_idx * STREET_SIZE
    )
    if hn_len == 0:
        return []
    blob = data[houses_off + hn_off : houses_off + hn_off + hn_len]
    count, pos = decode_varint(blob, 0)
    c_lat_e5 = round((lat_e6 / 1e6) * 1e5)
    c_lon_e5 = round((lon_e6 / 1e6) * 1e5)
    out = []
    for _ in range(count):
        hdr = blob[pos]
        pos += 1
        is_abs = bool(hdr & 0x80)
        hlen = hdr & 0x7F
        hn = blob[pos : pos + hlen].decode("utf-8")
        pos += hlen
        if is_abs:
            la, lo = struct.unpack_from("<ii", blob, pos)
            pos += 8
            out.append((hn, la / 1e6, lo / 1e6))
        else:
            dla, dlo = struct.unpack_from("<hh", blob, pos)
            pos += 4
            out.append((hn, (c_lat_e5 + dla) / 1e5, (c_lon_e5 + dlo) / 1e5))
    return out


def build_from_pbf(pbf_path: Path, out_path: Path, threads: int = 0):
    """Extract admin boundaries and address points directly from an OSM PBF."""
    import osmium
    import shapely
    import shapely.wkb
    from shapely import points as shapely_points
    from shapely.geometry import MultiPolygon, Polygon
    from shapely.strtree import STRtree

    t0 = time.monotonic()
    if threads <= 0:
        threads = min(8, os.cpu_count() or 1)

    wkbfab = osmium.geom.WKBFactory()
    places = []
    pts = []  # (lon, lat, street, housenumber, postcode)

    def _capture_address(tags, lon, lat):
        street = tags.get("addr:street") or ""
        if not street:
            return
        hn = tags.get("addr:housenumber") or ""
        pc = tags.get("addr:postcode") or ""
        pts.append((lon, lat, street, hn, pc))

    print(f"Extracting admin boundaries and addresses from {pbf_path}...", flush=True)
    fp = (
        osmium.FileProcessor(str(pbf_path))
        .with_locations("flex_mem")
        .with_areas()
        .with_filter(osmium.filter.EntityFilter(osmium.osm.NODE | osmium.osm.AREA))
        .with_filter(osmium.filter.KeyFilter("addr:street", "boundary"))
    )

    for obj in fp:
        if obj.is_node():
            if "addr:street" in obj.tags and obj.location.valid():
                _capture_address(obj.tags, obj.location.lon, obj.location.lat)
            continue

        if not obj.is_area():
            continue

        tags = obj.tags
        if "addr:street" in tags:
            # Compute fast bbox-center from outer rings without full WKB build.
            # `ring` yields NodeRef items whose coordinates live on `nd.location`.
            min_lon = min_lat = 1e9
            max_lon = max_lat = -1e9
            found = False
            for ring in obj.outer_rings():
                for nd in ring:
                    loc = nd.location
                    if loc.valid():
                        found = True
                        if loc.lon < min_lon: min_lon = loc.lon
                        if loc.lon > max_lon: max_lon = loc.lon
                        if loc.lat < min_lat: min_lat = loc.lat
                        if loc.lat > max_lat: max_lat = loc.lat
            if found:
                _capture_address(
                    tags, (min_lon + max_lon) * 0.5, (min_lat + max_lat) * 0.5
                )

        if tags.get("boundary") != "administrative":
            continue
        level = tags.get("admin_level")
        if level not in ADMIN_LEVELS:
            continue
        city_admin = (tags.get("de:place") == "city" or
                      tags.get("name:prefix:at") == "Statutarstadt")
        if level in ("4", "6") and not city_admin:
            continue
        name = tags.get("name", "")
        if not name or STREET_NAME_SUFFIX_RE.search(name) or re.match(r"^[\d.]+$", name):
            continue
        tag_dict = {k: v for k, v in tags}
        aliases = gen_aliases(tag_dict, name)
        if not aliases:
            continue
        display_name = _clean_place_alias(name) or aliases[0][0]
        try:
            geom = shapely.wkb.loads(bytes.fromhex(wkbfab.create_multipolygon(obj)))
        except Exception:
            continue
        if not geom.is_valid:
            geom = geom.buffer(0)
        if geom.is_empty:
            continue
        simple = geom.simplify(SIMPLIFY_TOLERANCE_DEG, preserve_topology=True)
        if simple.is_empty or not simple.is_valid:
            simple = geom
        if isinstance(simple, Polygon):
            simple = MultiPolygon([simple])
        pop_str = tags.get("population", "") or ""
        pop = int(pop_str) if pop_str.isdigit() else 0
        centroid = simple.representative_point()
        places.append({
            "admin_level": int(level),
            "name": display_name,
            "population": pop,
            "centroid_lat": centroid.y,
            "centroid_lon": centroid.x,
            "aliases": aliases,
            "_geom": simple,
        })

    print(
        f"  collected {len(places):,} place polygons and {len(pts):,} address records "
        f"in {time.monotonic()-t0:.1f}s",
        flush=True,
    )

    if not places:
        raise RuntimeError(f"No administrative place boundaries found in {pbf_path}")

    t2 = time.monotonic()
    geoms = [p["_geom"] for p in places]
    # Eagerly prepare all polygons and warm up the STRtree on the main thread
    # so concurrent GEOS queries in the thread pool are strictly read-only.
    shapely.prepare(geoms)
    tree = STRtree(geoms)
    tree.query(shapely_points([(0.0, 0.0)]), predicate="within")

    # Batch PIP assignment in chunks to keep RAM bounded
    # place_idx -> (street_norm, pc) -> {"display": str, "lat_sum": f, "lon_sum": f, "cnt": i, "houses": []}
    place_streets = [collections.defaultdict(lambda: {
        "display": "", "lat_sum": 0.0, "lon_sum": 0.0, "cnt": 0, "houses": []
    }) for _ in range(len(places))]

    chunk = 50_000
    starts = list(range(0, len(pts), chunk))

    def _query_batch(start: int):
        batch = pts[start : start + chunk]
        coords = [(b[0], b[1]) for b in batch]
        sh_pts = shapely_points(coords)
        pt_idxs, poly_idxs = tree.query(sh_pts, predicate="within")
        return start, pt_idxs.tolist(), poly_idxs.tolist()

    def _accumulate(start: int, pt_idxs, poly_idxs):
        batch = pts[start : start + chunk]
        for pi_local, poly_i in zip(pt_idxs, poly_idxs):
            lon, lat, street, hn, pc_val = batch[pi_local]
            snorm = normalize(street)
            if not snorm:
                continue
            bucket = place_streets[poly_i][(snorm, pc_val)]
            if not bucket["display"]:
                bucket["display"] = street
            bucket["lat_sum"] += lat
            bucket["lon_sum"] += lon
            bucket["cnt"] += 1
            if hn:
                bucket["houses"].append((hn, lat, lon))

    workers = min(threads, max(1, len(starts)))
    if workers > 1:
        # Keep at most `workers * 2` futures in flight to bound RAM while preserving chunk order.
        with ThreadPoolExecutor(max_workers=workers) as pool:
            inflight = collections.deque()
            it = iter(starts)
            for _ in range(min(workers * 2, len(starts))):
                inflight.append(pool.submit(_query_batch, next(it)))
            while inflight:
                start, pt_idxs, poly_idxs = inflight.popleft().result()
                try:
                    inflight.append(pool.submit(_query_batch, next(it)))
                except StopIteration:
                    pass
                _accumulate(start, pt_idxs, poly_idxs)
    else:
        for start in starts:
            _accumulate(*_query_batch(start))

    print(f"  assigned PIP ({workers} threads) in {time.monotonic()-t2:.1f}s", flush=True)

    places_payload = []
    for i, p in enumerate(places):
        streets_list = []
        for (_snorm, pc_val), b in place_streets[i].items():
            cnt = b["cnt"]
            streets_list.append({
                "display": b["display"],
                "postcode": pc_val,
                "centroid_lat": b["lat_sum"] / cnt,
                "centroid_lon": b["lon_sum"] / cnt,
                "houses": b["houses"],
            })
        if not streets_list:
            continue
        places_payload.append({
            "name": p["name"],
            "admin_level": p["admin_level"],
            "population": p["population"],
            "centroid_lat": p["centroid_lat"],
            "centroid_lon": p["centroid_lon"],
            "aliases": p["aliases"],
            "streets": streets_list,
        })

    blob = encode_geocoder(places_payload)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(blob)
    summary = verify_geocoder_bytes(blob)
    print(
        f"Wrote {out_path} ({summary['size_bytes']/1e6:.2f} MB): "
        f"{summary['places']:,} places, {summary['aliases']:,} aliases, "
        f"{summary['streets']:,} streets, {summary['addresses']:,} addresses "
        f"in {time.monotonic()-t0:.1f}s",
        flush=True,
    )
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pbf", type=Path, help="Input regional .osm.pbf")
    parser.add_argument("output", type=Path, help="Output geocoder.bin")
    parser.add_argument(
        "--threads", type=int, default=0,
        help="Worker threads for spatial PIP assignment (default: min(8, nproc))",
    )
    args = parser.parse_args(argv)
    build_from_pbf(args.pbf, args.output, threads=args.threads)
    return 0


if __name__ == "__main__":
    sys.exit(main())
