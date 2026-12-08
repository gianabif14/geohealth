import json
from typing import Any
from shapely.geometry import Point, shape
from shapely.strtree import STRtree
from app.db import get_backend_mode, get_pg_conn, get_sqlite_conn

_KAB_INDEX_CACHE: dict[int, tuple[STRtree, list[tuple[int, str, str]], list[tuple[int, str, Any]]]] = {}


def classify_jenis(nama: str, amenity: str, healthcare: str) -> str:
    low = nama.lower()
    if "puskesmas" in low or "puskes" in low or "pustu" in low:
        return "puskesmas"
    if "rs " in low or "rs." in low or "rsud" in low or "rsup" in low or "rumah sakit" in low or "hospital" in low:
        return "rumah_sakit"
    if amenity == "hospital" or healthcare == "hospital":
        return "rumah_sakit"
    if amenity in ("clinic", "doctors") or healthcare in ("clinic", "centre", "doctor"):
        return "klinik"
    return "lainnya"


def _load_kabupaten_polygons() -> list[tuple[int, str, Any]]:
    mode = get_backend_mode()
    out = []
    if mode == "postgis":
        with get_pg_conn() as conn:
            rows = conn.execute("SELECT id, nama, ST_AsGeoJSON(geom) AS gj FROM kabupaten").fetchall()
        for r in rows:
            out.append((int(r["id"]), r["nama"], shape(json.loads(r["gj"]))))
    else:
        with get_sqlite_conn() as conn:
            rows = [dict(r) for r in conn.execute("SELECT id, nama, geojson FROM kabupaten").fetchall()]
        for r in rows:
            out.append((int(r["id"]), r["nama"], shape(json.loads(r["geojson"]))))
    return out


def _get_kabupaten_spatial_index(
    kabs: list[tuple[int, str, Any]]
) -> tuple[STRtree, list[tuple[int, str, str]], list[tuple[int, str, Any]]]:
    cache_key = id(kabs)
    if cache_key in _KAB_INDEX_CACHE:
        return _KAB_INDEX_CACHE[cache_key]
    polys = [poly for _, _, poly in kabs]
    tree = STRtree(polys)
    sorted_names = [
        (kid, knama, knama.lower().strip())
        for kid, knama, _ in sorted(kabs, key=lambda x: len(x[1]), reverse=True)
    ] + [
        (kid, knama, knama.lower().replace("kabupaten ", "").replace("kota ", "").strip())
        for kid, knama, _ in sorted(kabs, key=lambda x: len(x[1]), reverse=True)
    ]
    _KAB_INDEX_CACHE.clear()
    _KAB_INDEX_CACHE[cache_key] = (tree, sorted_names, kabs)
    return tree, sorted_names, kabs


def match_kabupaten_id(
    lat: float,
    lon: float,
    kabs: list[tuple[int, str, Any]],
    text_hint: str | None = None,
) -> int | None:
    if not kabs:
        return None

    tree, sorted_names, _ = _get_kabupaten_spatial_index(kabs)

    if text_hint:
        low_hint = text_hint.lower()
        for kid, _, clean_name in sorted_names:
            if clean_name and clean_name in low_hint:
                return kid

    pt = Point(lon, lat)
    cand_idxs = tree.query(pt)
    for idx in cand_idxs:
        kid, _, poly = kabs[int(idx)]
        if poly.contains(pt) or poly.touches(pt):
            return kid

    # Gunakan STRtree buffer 0.25 derajat (~28 km) untuk mencari poligon terdekat secara cepat
    near_idxs = tree.query(pt.buffer(0.25))
    best_id = None
    best_dist = 0.25
    for idx in near_idxs:
        kid, _, poly = kabs[int(idx)]
        d = poly.distance(pt)
        if d < best_dist:
            best_dist = d
            best_id = kid
    return best_id
