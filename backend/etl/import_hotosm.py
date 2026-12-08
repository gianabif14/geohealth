import argparse
import json
import random
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from shapely.geometry import shape
from app.db import get_backend_mode, get_pg_conn, get_sqlite_conn
from etl.fetch_osm import _load_kabupaten_polygons, classify_jenis, match_kabupaten_id
from etl.import_csv import is_within_indonesia_bbox

DEFAULT_ZIP_PATH = Path(__file__).resolve().parents[2] / "data" / "hotosm" / "hotosm_idn_health_facilities_osm_geojson.zip"
ALLOWED_AMENITIES = {"hospital", "clinic", "doctors"}
ALLOWED_HEALTHCARE = {"hospital", "clinic", "centre", "doctor"}
EXCLUDED_TYPES = {"pharmacy", "dentist", "veterinary", "laboratory", "blood_donation", "midwife", "marketplace"}


def _extract_osm_id(raw_id: Any) -> int | None:
    if raw_id is None:
        return None
    s = str(raw_id).strip()
    if "/" in s:
        kind, num = s.split("/", 1)
        if num.isdigit():
            # Offset way/relation IDs so they never collide with node IDs
            offset = 0 if kind == "node" else (10_000_000_000 if kind == "way" else 20_000_000_000)
            return offset + int(num)
    if s.isdigit():
        return int(s)
    return None


def _build_status_tuple(fid: int, nama: str, jenis: str, rng: random.Random, now_iso: str) -> tuple:
    nama_low = nama.lower()
    if jenis == "rumah_sakit":
        buka = True
        igd_24jam = True
        dokter_jaga = True
        oksigen = True if ("rsup" in nama_low or "rsud" in nama_low or "paru" in nama_low or rng.random() < 0.90) else False
        tt_total = rng.randint(90, 320)
        tt_tersedia = rng.randint(6, max(12, tt_total // 6))
        catatan = "IGD 24 jam, nebulizer & terapi oksigen ISPA tersedia (Data simulasi)"
    elif jenis == "puskesmas":
        buka = True
        igd_24jam = rng.random() < 0.55
        dokter_jaga = True if igd_24jam else (rng.random() < 0.75)
        oksigen = rng.random() < 0.70
        tt_total = rng.randint(8, 24) if igd_24jam else rng.randint(0, 6)
        tt_tersedia = rng.randint(1, max(2, tt_total // 2)) if tt_total > 0 else 0
        catatan = (
            "Puskesmas rawat inap & posko oksigen darurat asap (Data simulasi)"
            if igd_24jam
            else "Puskesmas rawat jalan & triase awal ISPA (Data simulasi)"
        )
    else:
        buka = rng.random() < 0.85
        igd_24jam = False
        dokter_jaga = buka
        oksigen = rng.random() < 0.45
        tt_total = rng.randint(0, 8)
        tt_tersedia = rng.randint(0, min(3, tt_total)) if tt_total > 0 else 0
        catatan = "Layanan pemeriksaan pernapasan dasar (Data simulasi)"
    return (fid, buka, igd_24jam, dokter_jaga, oksigen, tt_tersedia, tt_total, catatan, now_iso)


def import_hotosm_zip(zip_path: Path = DEFAULT_ZIP_PATH, replace_existing: bool = True) -> dict[str, int]:
    if not zip_path.exists():
        raise FileNotFoundError(f"File tidak ditemukan: {zip_path}")

    with zipfile.ZipFile(zip_path, "r") as zf:
        gj_names = [n for n in zf.namelist() if n.lower().endswith(".geojson")]
        if not gj_names:
            raise ValueError("Tidak ada file .geojson di dalam arsip ZIP.")
        geojson = json.loads(zf.read(gj_names[0]).decode("utf-8"))

    kabs = _load_kabupaten_polygons()
    records: list[tuple[int, str, str, str | None, str | None, int | None, str, float, float]] = []
    seen_osm_ids: set[int] = set()

    for feat in geojson.get("features", []):
        props = feat.get("properties") or {}
        geom = feat.get("geometry")
        if not geom:
            continue

        nama = (props.get("name") or props.get("name_id") or props.get("name_latin") or props.get("name_en") or "").strip()
        if not nama:
            continue

        amenity = (props.get("amenity") or "").strip().lower()
        healthcare = (props.get("healthcare") or "").strip().lower()
        if amenity in EXCLUDED_TYPES or (not amenity and healthcare in EXCLUDED_TYPES):
            continue
        if amenity not in ALLOWED_AMENITIES and healthcare not in ALLOWED_HEALTHCARE:
            continue

        jenis = classify_jenis(nama, amenity, healthcare)
        if jenis not in ("rumah_sakit", "puskesmas", "klinik"):
            continue

        gtype = geom.get("type")
        coords = geom.get("coordinates")
        if not coords:
            continue
        if gtype == "Point":
            lon, lat = float(coords[0]), float(coords[1])
        else:
            c = shape(geom).centroid
            lon, lat = float(c.x), float(c.y)

        if not is_within_indonesia_bbox(lat, lon):
            continue

        osm_id = _extract_osm_id(props.get("id"))
        if osm_id is None or osm_id in seen_osm_ids:
            continue
        seen_osm_ids.add(osm_id)

        addr_parts = [
            props.get("addr_full"),
            props.get("adm3_name"),
            props.get("adm2_name"),
            props.get("adm1_name"),
        ]
        alamat = ", ".join(str(p).strip() for p in addr_parts if p and str(p).strip()) or None
        hint = f"{props.get('adm2_name') or ''} {alamat or ''} {nama}"
        kid = match_kabupaten_id(lat, lon, kabs, text_hint=hint)
        records.append((osm_id, nama, jenis, alamat, None, kid, "osm", lat, lon))

    mode = get_backend_mode()
    rng = random.Random(20261118)
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    if mode == "postgis":
        with get_pg_conn() as conn:
            if replace_existing:
                conn.execute("TRUNCATE TABLE faskes_status, faskes RESTART IDENTITY CASCADE")
            pg_rows = [
                (osm_id, nama, jenis, alamat, tel, kid, src, lon, lat)
                for (osm_id, nama, jenis, alamat, tel, kid, src, lat, lon) in records
            ]
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO faskes (osm_id, nama, jenis, alamat, telepon, kabupaten_id, sumber, geom)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326))
                    ON CONFLICT (osm_id) DO UPDATE
                    SET nama = EXCLUDED.nama,
                        jenis = EXCLUDED.jenis,
                        alamat = COALESCE(EXCLUDED.alamat, faskes.alamat),
                        kabupaten_id = COALESCE(EXCLUDED.kabupaten_id, faskes.kabupaten_id),
                        geom = EXCLUDED.geom
                    """,
                    pg_rows,
                )
            faskes_rows = conn.execute("SELECT id, nama, jenis FROM faskes ORDER BY id ASC").fetchall()
            status_rows = [_build_status_tuple(int(r["id"]), r["nama"], r["jenis"], rng, now_iso) for r in faskes_rows]
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO faskes_status
                    (faskes_id, buka, igd_24jam, dokter_jaga, oksigen, tempat_tidur_tersedia, tempat_tidur_total, catatan_layanan, sumber, diperbarui_pada)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'simulasi', %s)
                    ON CONFLICT (faskes_id) DO NOTHING
                    """,
                    status_rows,
                )
    else:
        with get_sqlite_conn() as conn:
            if replace_existing:
                conn.execute("DELETE FROM faskes_status")
                conn.execute("DELETE FROM faskes")
            conn.executemany(
                """
                INSERT INTO faskes (osm_id, nama, jenis, alamat, telepon, kabupaten_id, sumber, lat, lon)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (osm_id) DO UPDATE
                SET nama = excluded.nama,
                    jenis = excluded.jenis,
                    alamat = COALESCE(excluded.alamat, faskes.alamat),
                    kabupaten_id = COALESCE(excluded.kabupaten_id, faskes.kabupaten_id),
                    lat = excluded.lat,
                    lon = excluded.lon
                """,
                records,
            )
            faskes_rows = conn.execute("SELECT id, nama, jenis FROM faskes ORDER BY id ASC").fetchall()
            status_rows = []
            for r in faskes_rows:
                fid, buka, igd, dok, oks, tt_avl, tt_tot, cat, dt = _build_status_tuple(
                    int(r["id"]), r["nama"], r["jenis"], rng, now_iso
                )
                status_rows.append(
                    (fid, 1 if buka else 0, 1 if igd else 0, 1 if dok else 0, 1 if oks else 0, tt_avl, tt_tot, cat, dt)
                )
            conn.executemany(
                """
                INSERT INTO faskes_status
                (faskes_id, buka, igd_24jam, dokter_jaga, oksigen, tempat_tidur_tersedia, tempat_tidur_total, catatan_layanan, sumber, diperbarui_pada)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'simulasi', ?)
                ON CONFLICT (faskes_id) DO NOTHING
                """,
                status_rows,
            )

    counts = {"total": len(records), "rumah_sakit": 0, "puskesmas": 0, "klinik": 0}
    for r in records:
        counts[r[2]] = counts.get(r[2], 0) + 1
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Impor fasilitas kesehatan Indonesia dari arsip GeoJSON HOTOSM")
    parser.add_argument("--zip", type=Path, default=DEFAULT_ZIP_PATH, help="Path ke file ZIP GeoJSON HOTOSM")
    parser.add_argument("--append", action="store_true", help="Tambahkan tanpa menghapus data faskes sebelumnya")
    args = parser.parse_args()
    res = import_hotosm_zip(zip_path=args.zip, replace_existing=not args.append)
    print(f"HOTOSM diimpor: {res}")
