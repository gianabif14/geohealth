from app.db import close_pools, get_backend_mode, query_faskes_list, query_meta_summary
from etl.fetch_firms import load_hotspots
from etl.import_csv import import_custom_csvs
from etl.import_hotosm import DEFAULT_ZIP_PATH, import_hotosm_zip
from etl.load_admin import load_admin_boundaries
from etl.simulate_status import generate_simulated_statuses


def run_all_etl() -> dict:
    try:
        mode = get_backend_mode()
        n_kab = load_admin_boundaries()
        hotosm_stats = import_hotosm_zip(replace_existing=True) if DEFAULT_ZIP_PATH.exists() else {"total": 0}
        n_csv = import_custom_csvs()
        n_sim = generate_simulated_statuses()
        n_hs, hs_src = load_hotspots()
        meta = query_meta_summary()

        print(f"[ETL] Engine aktif          : {mode}")
        print(f"[ETL] Kabupaten/Kota dimuat : {n_kab}")
        print(f"[ETL] Faskes HOTOSM         : {hotosm_stats.get('total', 0)} (CSV kustom: {n_csv})")
        print(f"[ETL] Status disimulasikan  : {n_sim}")
        print(f"[ETL] Hotspot dimuat        : {n_hs} (sumber: {hs_src})")

        samples = query_faskes_list()[:10]
        print("\n[Verifikasi Sampel 10 Koordinat Faskes Indonesia]")
        for idx, s in enumerate(samples, 1):
            print(
                f"  {idx:2d}. {s['nama']} ({s['jenis']}) -> "
                f"({s['lat']:.5f}, {s['lon']:.5f}) | {s['kabupaten']} | sumber={s['sumber']}"
            )
        return meta
    finally:
        close_pools()


if __name__ == "__main__":
    run_all_etl()
