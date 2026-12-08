import argparse
import sqlite3
from pathlib import Path
import psycopg
from psycopg.rows import dict_row
from app.config import settings
from app.db import SQLITE_PATH


def migrate_sqlite_to_postgis(
    sqlite_path: Path = SQLITE_PATH,
    database_url: str = settings.database_url,
    replace_existing: bool = False,
) -> dict[str, int]:
    if not sqlite_path.exists():
        raise FileNotFoundError(f"Database SQLite tidak ditemukan: {sqlite_path}")

    sconn = sqlite3.connect(sqlite_path)
    sconn.row_factory = sqlite3.Row

    try:
        kabs = [dict(r) for r in sconn.execute("SELECT id, nama, kode, is_pilot, geojson FROM kabupaten ORDER BY id ASC").fetchall()]
        faskes_rows = [
            dict(r)
            for r in sconn.execute(
                "SELECT id, osm_id, nama, jenis, alamat, telepon, kabupaten_id, sumber, lat, lon FROM faskes ORDER BY id ASC"
            ).fetchall()
        ]
        status_rows = [
            dict(r)
            for r in sconn.execute(
                "SELECT faskes_id, buka, igd_24jam, dokter_jaga, oksigen, tempat_tidur_tersedia, tempat_tidur_total, catatan_layanan, sumber, diperbarui_pada FROM faskes_status"
            ).fetchall()
        ]
        hotspot_rows = [
            dict(r)
            for r in sconn.execute(
                "SELECT waktu_akuisisi, confidence, frp, satelit, kabupaten_id, sumber, lat, lon FROM hotspot"
            ).fetchall()
        ]
    finally:
        sconn.close()

    with psycopg.connect(database_url, row_factory=dict_row, connect_timeout=5) as pconn:
        with pconn.cursor() as cur:
            if replace_existing:
                cur.execute("TRUNCATE TABLE hotspot, faskes_status, faskes, kabupaten RESTART IDENTITY CASCADE")

            # 1. Migrasi kabupaten dan simpan peta old_id -> pg_id
            kab_id_map: dict[int, int] = {}
            for k in kabs:
                row = cur.execute(
                    """
                    INSERT INTO kabupaten (nama, kode, is_pilot, geom)
                    VALUES (%s, %s, %s, ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326))
                    ON CONFLICT (kode) DO UPDATE
                    SET nama = EXCLUDED.nama,
                        is_pilot = EXCLUDED.is_pilot,
                        geom = EXCLUDED.geom
                    RETURNING id
                    """,
                    (k["nama"], k["kode"], bool(k["is_pilot"]), k["geojson"]),
                ).fetchone()
                kab_id_map[int(k["id"])] = int(row["id"])

            # 2. Migrasi faskes dan simpan peta old_id -> pg_id
            faskes_id_map: dict[int, int] = {}
            for f in faskes_rows:
                pg_kid = kab_id_map.get(int(f["kabupaten_id"])) if f["kabupaten_id"] is not None else None
                if f["osm_id"] is not None:
                    row = cur.execute(
                        """
                        INSERT INTO faskes (osm_id, nama, jenis, alamat, telepon, kabupaten_id, sumber, geom)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326))
                        ON CONFLICT (osm_id) DO UPDATE
                        SET nama = EXCLUDED.nama,
                            jenis = EXCLUDED.jenis,
                            alamat = COALESCE(EXCLUDED.alamat, faskes.alamat),
                            telepon = COALESCE(EXCLUDED.telepon, faskes.telepon),
                            kabupaten_id = COALESCE(EXCLUDED.kabupaten_id, faskes.kabupaten_id),
                            geom = EXCLUDED.geom
                        RETURNING id
                        """,
                        (
                            f["osm_id"],
                            f["nama"],
                            f["jenis"],
                            f["alamat"],
                            f["telepon"],
                            pg_kid,
                            f["sumber"],
                            f["lon"],
                            f["lat"],
                        ),
                    ).fetchone()
                else:
                    row = cur.execute(
                        """
                        INSERT INTO faskes (osm_id, nama, jenis, alamat, telepon, kabupaten_id, sumber, geom)
                        VALUES (NULL, %s, %s, %s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326))
                        RETURNING id
                        """,
                        (
                            f["nama"],
                            f["jenis"],
                            f["alamat"],
                            f["telepon"],
                            pg_kid,
                            f["sumber"],
                            f["lon"],
                            f["lat"],
                        ),
                    ).fetchone()
                faskes_id_map[int(f["id"])] = int(row["id"])

            # 3. Migrasi faskes_status (batch)
            pg_status = []
            for s in status_rows:
                pg_fid = faskes_id_map.get(int(s["faskes_id"]))
                if pg_fid is None:
                    continue
                pg_status.append(
                    (
                        pg_fid,
                        bool(s["buka"]),
                        bool(s["igd_24jam"]),
                        bool(s["dokter_jaga"]),
                        bool(s["oksigen"]),
                        int(s["tempat_tidur_tersedia"]),
                        int(s["tempat_tidur_total"]),
                        s["catatan_layanan"],
                        s["sumber"],
                        s["diperbarui_pada"],
                    )
                )
            if pg_status:
                cur.executemany(
                    """
                    INSERT INTO faskes_status
                    (faskes_id, buka, igd_24jam, dokter_jaga, oksigen, tempat_tidur_tersedia, tempat_tidur_total, catatan_layanan, sumber, diperbarui_pada)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (faskes_id) DO UPDATE
                    SET buka = EXCLUDED.buka,
                        igd_24jam = EXCLUDED.igd_24jam,
                        dokter_jaga = EXCLUDED.dokter_jaga,
                        oksigen = EXCLUDED.oksigen,
                        tempat_tidur_tersedia = EXCLUDED.tempat_tidur_tersedia,
                        tempat_tidur_total = EXCLUDED.tempat_tidur_total,
                        catatan_layanan = EXCLUDED.catatan_layanan,
                        sumber = EXCLUDED.sumber,
                        diperbarui_pada = EXCLUDED.diperbarui_pada
                    """,
                    pg_status,
                )

            # 4. Migrasi hotspot (batch)
            pg_hotspots = []
            for h in hotspot_rows:
                pg_kid = kab_id_map.get(int(h["kabupaten_id"])) if h["kabupaten_id"] is not None else None
                pg_hotspots.append(
                    (
                        h["waktu_akuisisi"],
                        h["confidence"],
                        float(h["frp"]),
                        h["satelit"],
                        pg_kid,
                        h["sumber"],
                        float(h["lon"]),
                        float(h["lat"]),
                    )
                )
            if pg_hotspots:
                cur.executemany(
                    """
                    INSERT INTO hotspot (waktu_akuisisi, confidence, frp, satelit, kabupaten_id, sumber, geom)
                    VALUES (%s, %s, %s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326))
                    ON CONFLICT (waktu_akuisisi, geom) DO NOTHING
                    """,
                    pg_hotspots,
                )

        pconn.commit()

    return {
        "kabupaten": len(kabs),
        "faskes": len(faskes_rows),
        "faskes_status": len(pg_status),
        "hotspot": len(pg_hotspots),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Migrasi seluruh data dari SQLite lokal ke PostgreSQL/PostGIS")
    parser.add_argument("--sqlite", type=Path, default=SQLITE_PATH, help="Path ke file SQLite sumber")
    parser.add_argument("--replace", action="store_true", help="Kosongkan tabel PostGIS terlebih dahulu sebelum migrasi")
    args = parser.parse_args()
    try:
        stats = migrate_sqlite_to_postgis(sqlite_path=args.sqlite, replace_existing=args.replace)
        print(f"Migrasi SQLite -> PostGIS selesai: {stats}")
    except psycopg.OperationalError as exc:
        print(f"Gagal terhubung ke PostgreSQL/PostGIS ({exc}). Pastikan 'docker compose up -d' sudah berjalan.")
        raise SystemExit(1)
