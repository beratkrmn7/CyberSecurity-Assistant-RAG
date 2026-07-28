"""Kamuya açık, resmî siber güvenlik raporlarını `data/reports/` altına indirir.

Listedeki her adres tek tek doğrulandı (HTTP 200, `application/pdf`, `%PDF-`
başlığı, 30 MB altı). Kaynaklar yalnızca yayıncının kendi sunucusundan
alınıyor: CISA/NSA/FBI ortak danışma belgeleri Savunma Bakanlığı'nın medya
sunucusundan (`media.defense.gov`) ve FBI IC3'ten, zero-day raporu Google'ın
kendi depolama alanından. Blog, haber sitesi ya da toplayıcı kullanılmıyor.

Not: `www.cisa.gov` bazı ağlardan CDN katmanında 403 döndürüyor. Aynı belgeler
CISA'nın ortak yayımcılarının (DoD, FBI IC3) resmî kopyalarından alınıyor —
belgeler birebir aynı, yalnızca barındıran sunucu farklı. Hiçbir kimlik
doğrulama, ödeme duvarı veya erişim kısıtlaması aşılmıyor.

İndirilen PDF'ler `.gitignore` altında; depoya yalnızca `manifest.json` giriyor.
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.http_fetch import FetchError, get, log, write_json_atomic
from src.knowledge_base import file_sha256

REPORTS_DIR = os.path.join("data", "reports")
MANIFEST_PATH = os.path.join(REPORTS_DIR, "manifest.json")

MAX_BYTES = 30 * 1024 * 1024  # görev tanımındaki üst sınır
# HTML hata sayfaları genelde birkaç yüz bayt; gerçek bir rapor asla bu kadar
# küçük olmuyor. `%PDF-` kontrolüne ek ikinci savunma hattı.
MIN_BYTES = 10 * 1024

PDF_MAGIC = b"%PDF-"

REPORTS = (
    {
        "filename": "cisa-fbi-nsa-dprk-cyber-espionage-2024.pdf",
        "title": "North Korea Cyber Group Conducts Global Espionage Campaign to Advance "
                 "Regime's Military and Nuclear Programs (AA24-207A)",
        "publisher": "CISA / FBI / NSA and international partners",
        "url": "https://media.defense.gov/2024/Jul/25/2003510137/-1/-1/0/"
               "Joint-CSA-North-Korea-Cyber-Espionage-Advance-Military-Nuclear-Programs.PDF",
        "topics": ["lazarus", "north-korea", "espionage", "ransomware"],
    },
    {
        "filename": "nsa-fbi-cisa-dprk-ransomware-funding-2023.pdf",
        "title": "Ransomware Attacks on Critical Infrastructure Fund DPRK Malicious "
                 "Cyber Activities (AA23-040A)",
        "publisher": "NSA / FBI / CISA and international partners",
        "url": "https://media.defense.gov/2023/Feb/09/2003159161/-1/-1/0/"
               "CSA_Ransomware_Attacks_on_CI_Fund_DPRK_Activities.PDF",
        "topics": ["lazarus", "north-korea", "ransomware"],
    },
    {
        "filename": "nsa-fbi-dprk-social-engineering-2023.pdf",
        "title": "North Korea Using Social Engineering to Enable Hacking of Think Tanks, "
                 "Academia, and Media",
        "publisher": "NSA / FBI and Republic of Korea partners",
        "url": "https://media.defense.gov/2023/Jun/01/2003234055/-1/-1/0/"
               "JOINT_CSA_DPRK_SOCIAL_ENGINEERING.PDF",
        "topics": ["lazarus", "north-korea", "phishing", "social-engineering"],
    },
    {
        "filename": "cisa-2023-top-routinely-exploited-vulnerabilities.pdf",
        "title": "2023 Top Routinely Exploited Vulnerabilities (AA24-317A)",
        "publisher": "CISA / FBI / NSA and international partners",
        "url": "https://media.defense.gov/2024/Nov/12/2003581596/-1/-1/0/"
               "CSA-2023-TOP-ROUTINELY-EXPLOITED-VULNERABILITIES.PDF",
        "topics": ["exploited-cve", "zero-day", "apache"],
    },
    {
        "filename": "cisa-2022-top-routinely-exploited-vulnerabilities.pdf",
        "title": "2022 Top Routinely Exploited Vulnerabilities (AA23-215A)",
        "publisher": "CISA / NSA / FBI and international partners",
        "url": "https://media.defense.gov/2023/Aug/03/2003273618/-1/-1/0/"
               "CSA_2022_TOP_ROUTINELY_EXPLOITED_VULNERABILITIES.PDF",
        "topics": ["exploited-cve", "apache", "windows"],
    },
    {
        "filename": "cisa-log4shell-log4j-mitigation-2021.pdf",
        "title": "Mitigating Log4Shell and Other Log4j-Related Vulnerabilities (AA21-356A)",
        "publisher": "CISA / FBI / NSA and international partners",
        "url": "https://media.defense.gov/2021/Dec/22/2002914139/-1/-1/0/"
               "JOINT_CSA_MITIGATING_LOG4SHELL_OTHER_LOG4J_VULNERABILITIES_20211222_.PDF",
        "topics": ["apache", "web-server", "exploited-cve", "zero-day"],
    },
    {
        "filename": "cisa-nsa-living-off-the-land-2024.pdf",
        "title": "Identifying and Mitigating Living Off the Land Techniques",
        "publisher": "CISA / NSA / FBI and international partners",
        "url": "https://media.defense.gov/2024/Feb/07/2003389936/-1/-1/0/"
               "JOINT-GUIDANCE-IDENTIFYING-AND-MITIGATING-LOTL.PDF",
        "topics": ["windows", "living-off-the-land", "detection"],
    },
    {
        "filename": "google-tag-year-in-review-of-zero-days.pdf",
        "title": "We're All in this Together: A Year in Review of Zero-Days Exploited In-the-Wild",
        "publisher": "Google Threat Analysis Group and Mandiant",
        "url": "https://storage.googleapis.com/gweb-uniblog-publish-prod/documents/"
               "Year_in_Review_of_ZeroDays.pdf",
        "topics": ["zero-day", "exploited-cve", "windows"],
    },
    {
        "filename": "fbi-cisa-stopransomware-akira-2025.pdf",
        "title": "#StopRansomware: Akira Ransomware",
        "publisher": "FBI IC3 / CISA / Europol EC3 / NCSC-NL",
        "url": "https://www.ic3.gov/CSA/2025/251113.pdf",
        "topics": ["ransomware", "exploited-cve"],
    },
    {
        "filename": "fbi-ic3-internet-crime-report-2024.pdf",
        "title": "2024 Internet Crime Report",
        "publisher": "FBI Internet Crime Complaint Center (IC3)",
        "url": "https://www.ic3.gov/AnnualReport/Reports/2024_IC3Report.pdf",
        "topics": ["phishing", "credential-theft", "ransomware"],
    },
)


def utc_now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def validate_response(response, max_bytes=MAX_BYTES):
    """Yanıt indirilebilir bir PDF mi? Değilse sebebi, uygunsa None döndürür.

    İçerik tipi tek başına yeterli değil: yanlış yapılandırılmış sunucular HTML
    hata sayfasını `application/pdf` olarak etiketleyebiliyor. Gövdenin ilk
    baytları `_stream_to_file` içinde ayrıca kontrol ediliyor — asıl kanıt orada.
    """
    content_type = (response.headers.get("Content-Type") or "").lower()
    if "pdf" not in content_type and "octet-stream" not in content_type:
        return f"içerik tipi PDF değil: {content_type or 'bilinmiyor'}"

    declared = response.headers.get("Content-Length")
    if declared and declared.isdigit():
        size = int(declared)
        if size > max_bytes:
            return f"dosya çok büyük: {size / 1e6:.1f} MB > {max_bytes / 1e6:.0f} MB"
        if size < MIN_BYTES:
            return f"dosya çok küçük: {size} bayt (muhtemelen hata sayfası)"
    return None


def _stream_to_file(response, path, max_bytes):
    """Yanıtı diske yazar. İlk blokta PDF başlığını, yazarken boyutu doğrular."""
    total = 0
    checked_header = False

    with open(path, "wb") as f:
        for block in response.iter_content(chunk_size=1 << 16):
            if not block:
                continue
            if not checked_header:
                if not block.startswith(PDF_MAGIC):
                    raise FetchError(
                        f"gövde PDF değil (ilk baytlar: {block[:16]!r}) — "
                        "muhtemelen HTML hata sayfası"
                    )
                checked_header = True
            total += len(block)
            if total > max_bytes:
                raise FetchError(f"dosya {max_bytes / 1e6:.0f} MB sınırını aştı")
            f.write(block)

    if total < MIN_BYTES:
        raise FetchError(f"dosya çok küçük: {total} bayt")
    return total


def download_report(report, reports_dir=REPORTS_DIR, max_bytes=MAX_BYTES, **kwargs):
    """Tek bir raporu indirir ve manifest kaydını döndürür. Başarısızsa `FetchError`.

    Önce geçici dosyaya yazılıp sonra taşınıyor: yarım inen bir dosya
    `data/reports/` altında PDF gibi durup ingest tarafından okunmaya
    çalışılmamalı.
    """
    os.makedirs(reports_dir, exist_ok=True)
    target = os.path.join(reports_dir, report["filename"])
    tmp_path = f"{target}.part-{os.getpid()}"

    response = get(report["url"], stream=True, **kwargs)
    problem = validate_response(response, max_bytes)
    if problem:
        response.close()
        raise FetchError(problem)

    try:
        size = _stream_to_file(response, tmp_path, max_bytes)
        os.replace(tmp_path, target)
    finally:
        response.close()
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

    return {
        "filename": report["filename"],
        "title": report["title"],
        "publisher": report["publisher"],
        "url": report["url"],
        "topics": list(report["topics"]),
        "retrieved_at": utc_now(),
        "sha256": file_sha256(target),
        "bytes": size,
    }


def load_manifest(path=MANIFEST_PATH):
    """Manifesti dosya adına göre indeksleyip döndürür. Yoksa/bozuksa boş sözlük."""
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        # Bozuk manifest indirmeyi engellemesin; yeniden üretilecek.
        return {}
    return {
        entry["filename"]: entry
        for entry in data.get("reports", [])
        if entry.get("filename")
    }


def build_parser():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--list", action="store_true", help="Rapor listesini yazdır ve çık.")
    parser.add_argument(
        "--only", nargs="+", metavar="DOSYA", help="Yalnızca bu dosya adlarını indir."
    )
    parser.add_argument(
        "--force", action="store_true", help="Diskte olan raporları da yeniden indir."
    )
    parser.add_argument("--retries", type=int, default=3, help="Yeniden deneme sayısı.")
    parser.add_argument("--timeout", type=float, default=120, help="İstek zaman aşımı (sn).")
    parser.add_argument("--reports-dir", default=REPORTS_DIR, help="Hedef klasör.")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)

    if args.list:
        for report in REPORTS:
            log(
                f"{report['filename']}\n    {report['title']}\n"
                f"    {report['publisher']}\n    {report['url']}"
            )
        return 0

    selected = list(REPORTS)
    if args.only:
        wanted = set(args.only)
        selected = [r for r in REPORTS if r["filename"] in wanted]
        missing = wanted - {r["filename"] for r in selected}
        if missing:
            log(f"HATA: bilinmeyen rapor(lar): {', '.join(sorted(missing))}", sys.stderr)
            return 2

    manifest_path = os.path.join(args.reports_dir, os.path.basename(MANIFEST_PATH))
    existing = load_manifest(manifest_path)

    entries = {}
    failures = []
    downloaded = skipped = 0

    for report in selected:
        target = os.path.join(args.reports_dir, report["filename"])
        previous = existing.get(report["filename"])

        # Diskteki dosya manifestteki özetle aynıysa tekrar indirmeye gerek yok.
        if (
            not args.force
            and previous
            and os.path.exists(target)
            and file_sha256(target) == previous.get("sha256")
        ):
            log(f"atlandı (zaten var): {report['filename']}")
            entries[report["filename"]] = previous
            skipped += 1
            continue

        log(f"indiriliyor: {report['filename']}")
        log(f"  {report['url']}")
        try:
            entry = download_report(
                report,
                reports_dir=args.reports_dir,
                retries=args.retries,
                timeout=args.timeout,
            )
        except FetchError as e:
            # Dürüst rapor: başarısızlık gizlenmiyor ama diğerleri denenmeye
            # devam ediyor.
            log(f"  BAŞARISIZ: {e}", sys.stderr)
            failures.append(
                {"filename": report["filename"], "url": report["url"], "error": str(e)}
            )
            if previous and os.path.exists(target):
                entries[report["filename"]] = previous
            continue

        log(f"  tamam: {entry['bytes'] / 1e6:.2f} MB, sha256 {entry['sha256'][:16]}...")
        entries[report["filename"]] = entry
        downloaded += 1

    # Bu çalışmada seçilmeyen ama daha önce indirilmiş raporlar manifestte kalır.
    for filename, entry in existing.items():
        entries.setdefault(filename, entry)

    if entries:
        payload = {
            "generated_at": utc_now(),
            "count": len(entries),
            "reports": [entries[key] for key in sorted(entries)],
        }
        write_json_atomic(manifest_path, payload)

    log(f"\nİndirilen: {downloaded}, atlanan: {skipped}, başarısız: {len(failures)}")
    for failure in failures:
        log(f"  BAŞARISIZ {failure['filename']}: {failure['error']}", sys.stderr)
    log(f"Manifest: {manifest_path} ({len(entries)} kayıt)")

    # Hiçbir rapor inmediyse ve hepsi başarısızsa bunu çıkış koduyla da bildir.
    return 1 if failures and downloaded == 0 and skipped == 0 else 0


if __name__ == "__main__":
    sys.exit(main())
