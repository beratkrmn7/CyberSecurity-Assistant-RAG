"""Bilgi tabanını tek komutla, yeniden üretilebilir biçimde kurar.

    python scripts/build_knowledge_base.py \
        --fetch-nvd --fetch-kev --fetch-attack --download-reports --reset

Hiçbir `--fetch-*` verilmezse yalnızca ingest çalışır: diskteki veri
dosyalarıyla veritabanını günceller, ağa hiç çıkmaz.

Bir kaynak başarısız olursa diğerleri denenmeye devam eder ve başarısızlık
sonuç raporunda **açıkça** listelenir. Bu bilinçli: kısmi bir bilgi tabanı,
sessizce eksik bir bilgi tabanından iyidir — yeter ki neyin eksik olduğu
bilinsin.
"""

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts import (
    download_public_reports,
    fetch_cisa_kev,
    fetch_mitre_attack,
    fetch_nvd,
    ingest_data,
)
from src.http_fetch import log


def _count_json(path, *keys):
    """Veri dosyasındaki kayıt sayısını okur. Dosya yoksa/bozuksa None."""
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None

    total = 0
    for key in keys:
        value = data.get(key)
        if isinstance(value, list):
            total += len(value)
    return total


def _run_step(name, function, argv, failures):
    """Bir indirme adımını çalıştırır; hatayı yutmadan raporlar."""
    log("\n" + "-" * 62)
    log(f"ADIM: {name}")
    log("-" * 62)
    try:
        code = function(argv)
    except Exception as e:  # noqa: BLE001 - tek adımın hatası akışı durdurmamalı
        log(f"{name} beklenmedik hatayla durdu: {type(e).__name__}: {e}", sys.stderr)
        failures.append(f"{name}: {type(e).__name__}: {e}")
        return False

    if code != 0:
        failures.append(f"{name}: çıkış kodu {code}")
        return False
    return True


def build_parser():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--fetch-nvd", action="store_true", help="NVD'den CVE kayıtlarını çek.")
    parser.add_argument("--fetch-kev", action="store_true", help="CISA KEV kataloğunu çek.")
    parser.add_argument("--fetch-attack", action="store_true", help="MITRE ATT&CK verisini çek.")
    parser.add_argument(
        "--download-reports", action="store_true", help="Kamuya açık PDF raporlarını indir."
    )
    parser.add_argument(
        "--fetch-all", action="store_true", help="Dört indirme adımını da çalıştır."
    )
    parser.add_argument(
        "--reset", action="store_true", help="Veritabanını yedekleyip sıfırdan kur."
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Model yüklemeden yalnızca sayımları göster (indirme adımları yine çalışır).",
    )
    parser.add_argument("--db", default=ingest_data.DB_PATH, help="Veritabanı yolu.")
    parser.add_argument("--reports-dir", default=ingest_data.REPORTS_DIR, help="PDF klasörü.")
    parser.add_argument(
        "--max-chunks-per-pdf", type=int, default=ingest_data.DEFAULT_MAX_CHUNKS_PER_PDF,
        help="PDF başına chunk üst sınırı; 0 = sınırsız.",
    )
    parser.add_argument(
        "--batch-size", type=int, default=ingest_data.DEFAULT_BATCH_SIZE,
        help="Embedding parti boyutu.",
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    started = time.monotonic()
    failures = []

    if args.fetch_nvd or args.fetch_all:
        _run_step("NVD indirme", fetch_nvd.main, [], failures)
    if args.fetch_kev or args.fetch_all:
        _run_step("CISA KEV indirme", fetch_cisa_kev.main, [], failures)
    if args.fetch_attack or args.fetch_all:
        _run_step("MITRE ATT&CK indirme", fetch_mitre_attack.main, [], failures)
    if args.download_reports or args.fetch_all:
        _run_step(
            "PDF rapor indirme",
            download_public_reports.main,
            ["--reports-dir", args.reports_dir],
            failures,
        )

    # İndirilen kayıt sayıları ingest'ten bağımsız olarak dosyalardan okunuyor:
    # "kaç kayıt indi" ile "kaç chunk eklendi" farklı sorular.
    downloaded = {
        "nvd": _count_json(ingest_data.CVE_PATH, "cves", "vulnerabilities"),
        "cisa-kev": _count_json(ingest_data.KEV_PATH, "vulnerabilities"),
        "mitre-attack": _count_json(
            ingest_data.ATTACK_PATH,
            "groups",
            "techniques",
            "software",
            "campaigns",
            "relationships",
        ),
        "reports-pdf": _count_json(os.path.join(args.reports_dir, "manifest.json"), "reports"),
    }

    log("\n" + "-" * 62)
    log("ADIM: ingest")
    log("-" * 62)

    ingest_args = ingest_data.build_parser().parse_args(
        [
            "--db", args.db,
            "--reports-dir", args.reports_dir,
            "--max-chunks-per-pdf", str(args.max_chunks_per_pdf),
            "--batch-size", str(args.batch_size),
        ]
        + (["--reset"] if args.reset else [])
        + (["--dry-run"] if args.dry_run else [])
    )

    try:
        summary = ingest_data.execute(ingest_args)
    except Exception as e:  # noqa: BLE001 - rapor yine de basılmalı
        log(f"\nIngest başarısız: {type(e).__name__}: {e}", sys.stderr)
        failures.append(f"ingest: {type(e).__name__}: {e}")
        summary = None
    else:
        # Vektörlenemeyen chunk'lar kurulumu durdurmuyor ama bilgi tabanı eksik
        # kalıyor; "başarısız kaynaklar" listesinde görünmesi gerek.
        skipped = summary.get("embedding_failures") or []
        if skipped:
            failures.append(f"embedding: {len(skipped)} chunk vektörlenemedi")

    _print_report(downloaded, summary, failures, time.monotonic() - started)
    return 1 if failures else 0


def _print_report(downloaded, summary, failures, elapsed):
    log("\n" + "=" * 62)
    log("BİLGİ TABANI KURULUM RAPORU")
    log("=" * 62)

    log("\nKaynak başına indirilen kayıt:")
    for source, count in downloaded.items():
        log(f"  {source:<20} {'—' if count is None else count}")

    if summary:
        log("\nEklenen / tekrar nedeniyle atlanan:")
        inserted = duplicates = generated = 0
        for label, stats in summary["sources"].items():
            log(f"  {label:<20} üretilen {stats['total']:>5}  eklenen {stats['inserted']:>5}  "
                f"tekrar {stats['duplicates']:>5}")
            generated += stats["total"]
            inserted += stats["inserted"]
            duplicates += stats["duplicates"]

        if summary.get("pdfs"):
            pdfs = summary["pdfs"]
            log(f"  {'PDF raporları':<20} üretilen {pdfs['total']:>5}  "
                f"eklenen {pdfs['inserted']:>5}  tekrar {pdfs['duplicates']:>5}")
            generated += pdfs["total"]
            inserted += pdfs["inserted"]
            duplicates += pdfs["duplicates"]

        log(f"  {'TOPLAM':<20} üretilen {generated:>5}  eklenen {inserted:>5}  "
            f"tekrar {duplicates:>5}")

        counts = summary.get("counts") or {}
        log(f"\nToplam chunk: {counts.get('total', '?')}")

        log("\nKaynak sayıları:")
        for source, count in (counts.get("by_source") or {}).items():
            log(f"  {source:<48} {count:>5}")

        log("\nKaynak türü sayıları:")
        for source_type, count in (counts.get("by_source_type") or {}).items():
            log(f"  {source_type:<48} {count:>5}")

        log("\nSeverity sayıları:")
        for severity, count in (counts.get("by_severity") or {}).items():
            log(f"  {severity:<48} {count:>5}")

        if summary.get("backup"):
            log(f"\nYedek: {summary['backup']}")
    else:
        log("\nIngest çalışmadı; sayımlar yok.")

    log(f"\nBaşarısız kaynaklar: {len(failures)}")
    for failure in failures:
        log(f"  - {failure}")

    log(f"\nToplam süre: {elapsed:.1f} sn")


if __name__ == "__main__":
    sys.exit(main())
