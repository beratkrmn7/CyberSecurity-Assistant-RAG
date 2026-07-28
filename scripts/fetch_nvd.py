"""NVD 2.0 API'sinden CVE kayıtlarını çeker ve `data/cve_sample.json`'a yazar.

NVD'nin resmî kuralları (https://nvd.nist.gov/developers/vulnerabilities ve
/developers/start-here) doğrudan bu betiğin tasarımını belirliyor:

* `resultsPerPage` en fazla **2000**; daha fazlası tek istekle alınamaz, bu
  yüzden `startIndex` ile sayfalama zorunlu. Eski sürüm her zaman
  `startIndex=0` istiyordu ve ilk sayfadan sonrasını hiç görmüyordu.
* Tarih aralığı parametreleri kullanılıyorsa aralık en fazla **120 ardışık
  gün**. 24 aylık pencere bu yüzden tek istek değil, 120 günlük dilimler
  hâlinde taranıyor.
* Hız sınırı anahtarsız 30 saniyede 5, `NVD_API_KEY` ile 30 saniyede 50 istek.
  NVD istekler arasında beklemeyi açıkça öneriyor; varsayılan bekleme buna
  göre seçildi.
* `noRejected` parametresi reddedilmiş (REJECTED) kayıtları dışarıda bırakır.

Çıktı **normalize edilmiş** biçimde yazılır (ham NVD JSON'u değil): kayıt
başına ~40 KB yerine ~1 KB, ve ingest tarafının ham şemayı bilmesi gerekmiyor.
"""

import argparse
import os
import sys
import time
from datetime import datetime, timedelta, timezone

# Betik `python scripts/fetch_nvd.py` ile çalıştırıldığında sys.path[0]
# scripts/ klasörü olur; `src` paketini bulabilmek için proje kökünü ekliyoruz.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv

from src.http_fetch import FetchError, get_json, log, write_json_atomic

load_dotenv()

NVD_URL = "https://services.nvd.nist.gov/rest/json/cves/2.0"
OUTPUT_PATH = os.path.join("data", "cve_sample.json")

VALID_SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW")

# Varsayılan hedefler. LOW bilinçli olarak yok: düşük önemli kayıtlar hem
# sayıca çok hem de "kritik Apache zafiyetleri neler" türü sorulara katkısız.
DEFAULT_TARGETS = {"CRITICAL": 300, "HIGH": 500, "MEDIUM": 300}

# NVD'nin belgelenmiş üst sınırları.
MAX_RESULTS_PER_PAGE = 2000
MAX_WINDOW_DAYS = 120

# Varsayılan sayfa boyutu bilinçli olarak üst sınırın altında: 2000 kayıtlık bir
# sayfa ~70 MB JSON demek ve hedeflerimiz (300-500) tek sayfada zaten doluyor.
DEFAULT_RESULTS_PER_PAGE = 500

# Anahtarsız 30 sn / 5 istek → istek başına 6 sn. Anahtarlı 30 sn / 50 istek →
# istek başına 0.6 sn; güvenli tarafta kalmak için biraz üstünü alıyoruz.
SLEEP_WITHOUT_KEY = 6.0
SLEEP_WITH_KEY = 0.8

# Varsayılan tarama penceresi: son 24 ay.
DEFAULT_MONTHS = 24

REJECTED_STATUSES = {"rejected", "reject"}


# ── Yardımcılar ──────────────────────────────────────────────────
def _nvd_timestamp(dt):
    """NVD'nin beklediği ISO-8601 biçimi (saat dilimi eki olmadan)."""
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000")


def date_windows(start, end, window_days=MAX_WINDOW_DAYS):
    """[start, end] aralığını en fazla `window_days` uzunlukta dilimlere böler.

    En yeniden en eskiye doğru üretilir: hedef sayıya ulaşıldığında taramayı
    bırakabiliyoruz ve elde kalan kayıtlar *en güncel* olanlar oluyor.
    """
    if window_days > MAX_WINDOW_DAYS:
        raise ValueError(
            f"NVD tarih aralığı en fazla {MAX_WINDOW_DAYS} gün olabilir (verilen: {window_days})"
        )
    if window_days < 1:
        raise ValueError("--window-days en az 1 olmalı")

    windows = []
    window_end = end
    while window_end > start:
        window_start = max(start, window_end - timedelta(days=window_days))
        windows.append((window_start, window_end))
        # Bir saniye geri: dilimler uç noktada çakışmasın. (Zaten CVE ID'siyle
        # tekilleştiriliyor, bu ek güvence.)
        window_end = window_start - timedelta(seconds=1)
    return windows


def is_rejected(cve):
    """Kayıt reddedilmiş mi? `noRejected` parametresine ek ikinci savunma hattı."""
    if str(cve.get("vulnStatus", "")).strip().lower() in REJECTED_STATUSES:
        return True
    for description in cve.get("descriptions", []):
        value = (description.get("value") or "").strip().upper()
        if value.startswith("** REJECT") or value.startswith("** DISPUTE"):
            return True
    return False


def _english_description(cve):
    for description in cve.get("descriptions", []):
        if description.get("lang") == "en":
            return (description.get("value") or "").strip()
    return ""


def _best_metric(cve):
    """En güvenilir CVSS ölçümünü seçer.

    Sıra bilinçli: CVSS 3.1 > 3.0 > 4.0 > 2.0. 4.0 daha yeni olsa da kayıtların
    çoğunda yalnızca satıcı (Secondary) tarafından veriliyor; NVD'nin kendi
    (Primary) puanı hâlâ ağırlıklı olarak 3.1. Aynı anahtar içinde Primary
    kaynak varsa o tercih edilir.
    """
    metrics = cve.get("metrics") or {}
    for key in ("cvssMetricV31", "cvssMetricV30", "cvssMetricV40", "cvssMetricV2"):
        entries = metrics.get(key) or []
        if not entries:
            continue
        primary = next((e for e in entries if e.get("type") == "Primary"), entries[0])
        data = primary.get("cvssData") or {}
        return {
            "score": data.get("baseScore"),
            "vector": data.get("vectorString"),
            "version": data.get("version"),
            "severity": data.get("baseSeverity") or primary.get("baseSeverity"),
        }
    return {"score": None, "vector": None, "version": None, "severity": None}


def _cwes(cve):
    out = []
    for weakness in cve.get("weaknesses") or []:
        for description in weakness.get("description") or []:
            value = description.get("value")
            # "NVD-CWE-noinfo" / "NVD-CWE-Other" bilgi taşımıyor, atlanır.
            if value and value.startswith("CWE-"):
                out.append(value)
    return sorted(set(out))


def _dedup_keep_order(values, limit=10):
    """Sıra korunarak tekilleştirme: ilk görülen (en alakalı) önde kalsın."""
    seen, out = set(), []
    for value in values:
        if not value or value == "*":
            continue
        key = value.lower()
        if key not in seen:
            seen.add(key)
            out.append(value)
    return out[:limit]


def _vendors_and_products(cve):
    """CPE eşleşmelerinden ve `affected` bloğundan satıcı/ürün çıkarır.

    CPE dizesi `cpe:2.3:a:<vendor>:<product>:<version>:...` biçiminde; 3. ve 4.
    alanlar satıcı ve ürün. Her CVE'de bulunmuyor, bulunamaması hata değil.
    """
    vendors, products = [], []

    for configuration in cve.get("configurations") or []:
        for node in configuration.get("nodes") or []:
            for match in node.get("cpeMatch") or []:
                parts = (match.get("criteria") or "").split(":")
                if len(parts) > 4:
                    vendors.append(parts[3])
                    products.append(parts[4])

    for affected in cve.get("affected") or []:
        for entry in affected.get("affectedData") or []:
            if entry.get("vendor"):
                vendors.append(entry["vendor"])
            if entry.get("product"):
                products.append(entry["product"])

    return _dedup_keep_order(vendors), _dedup_keep_order(products)


def normalize_cve(item):
    """Ham NVD kaydını ingest'in beklediği düz sözlüğe çevirir. Kullanılamazsa None."""
    cve = item.get("cve", item)
    cve_id = cve.get("id")
    if not cve_id or is_rejected(cve):
        return None

    description = _english_description(cve)
    if not description:
        return None

    metric = _best_metric(cve)
    vendors, products = _vendors_and_products(cve)

    return {
        "cve_id": cve_id,
        "description": description,
        "severity": metric["severity"],
        "cvss_score": metric["score"],
        "cvss_vector": metric["vector"],
        "cvss_version": metric["version"],
        "cwe": _cwes(cve),
        "published": cve.get("published"),
        "last_modified": cve.get("lastModified"),
        "vuln_status": cve.get("vulnStatus"),
        "references": [
            r.get("url") for r in (cve.get("references") or []) if r.get("url")
        ][:10],
        "vendors": vendors,
        "products": products,
    }


# ── Çekme ────────────────────────────────────────────────────────
def fetch_page(severity, start_index, results_per_page, window, api_key=None, **kwargs):
    """Tek bir sayfa çeker. `window` verilirse yayın tarihi aralığı uygulanır."""
    params = {
        "resultsPerPage": min(results_per_page, MAX_RESULTS_PER_PAGE),
        "startIndex": start_index,
        "cvssV3Severity": severity,
        # Değer almayan bayrak parametresi; boş dize `?noRejected` olarak gider.
        "noRejected": "",
    }
    if window:
        params["pubStartDate"] = _nvd_timestamp(window[0])
        params["pubEndDate"] = _nvd_timestamp(window[1])

    headers = {"apiKey": api_key} if api_key else None
    return get_json(NVD_URL, params=params, headers=headers, **kwargs)


def fetch_severity(
    severity,
    target,
    windows,
    api_key=None,
    results_per_page=DEFAULT_RESULTS_PER_PAGE,
    sleep_seconds=None,
    sleep=time.sleep,
    **kwargs,
):
    """Bir severity için hedef sayıya ulaşana kadar dilim dilim, sayfa sayfa çeker.

    (kayıtlar, hata mesajları) döndürür. Bir dilim başarısız olursa diğerleri
    denenmeye devam eder — kısmi başarı hiç veri olmamasından iyi; ama hata
    yutulmuyor, çağırana bildiriliyor.
    """
    if sleep_seconds is None:
        sleep_seconds = SLEEP_WITH_KEY if api_key else SLEEP_WITHOUT_KEY

    records = {}
    errors = []
    requests_made = 0

    for window_start, window_end in windows:
        if len(records) >= target:
            break

        start_index = 0
        total_results = None
        label = f"{window_start:%Y-%m-%d}..{window_end:%Y-%m-%d}"

        while len(records) < target:
            if requests_made:
                sleep(sleep_seconds)
            try:
                page = fetch_page(
                    severity,
                    start_index,
                    results_per_page,
                    (window_start, window_end),
                    api_key,
                    **kwargs,
                )
            except FetchError as e:
                errors.append(f"{severity} {label} startIndex={start_index}: {e}")
                break
            requests_made += 1

            items = page.get("vulnerabilities") or []
            if total_results is None:
                total_results = page.get("totalResults", 0)
                log(f"  {severity} {label}: NVD'de {total_results} kayıt")

            for item in items:
                record = normalize_cve(item)
                if record and record["cve_id"] not in records:
                    records[record["cve_id"]] = record
                    if len(records) >= target:
                        break

            fetched = start_index + len(items)
            log(
                f"    startIndex={start_index} -> {len(items)} kayıt, "
                f"toplam {len(records)}/{target}"
            )

            # Sayfalama burada bitiyor: ya bu dilimin tamamını gördük ya da
            # sunucu boş sayfa döndü (sonsuz döngüye karşı ikinci koşul).
            if not items or fetched >= (total_results or 0):
                break
            start_index = fetched

    return list(records.values()), errors


# ── Ana akış ─────────────────────────────────────────────────────
def parse_targets(pairs, severities):
    targets = {s: DEFAULT_TARGETS.get(s, 100) for s in severities}
    for pair in pairs or []:
        if "=" not in pair:
            raise ValueError(f"--target biçimi SEVERITY=SAYI olmalı (verilen: {pair})")
        name, _, count = pair.partition("=")
        name = name.strip().upper()
        if name not in VALID_SEVERITIES:
            raise ValueError(f"Bilinmeyen severity: {name}")
        targets[name] = int(count)
    return targets


def _parse_date(value):
    return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)


def build_parser():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--severity", nargs="+", default=["CRITICAL", "HIGH", "MEDIUM"],
        choices=VALID_SEVERITIES,
        help="Çekilecek severity seviyeleri (varsayılan: CRITICAL HIGH MEDIUM).",
    )
    parser.add_argument(
        "--target", action="append", metavar="SEVERITY=SAYI",
        help="Severity başına hedef kayıt sayısı. Varsayılan: CRITICAL=300 HIGH=500 MEDIUM=300.",
    )
    parser.add_argument(
        "--months", type=int, default=DEFAULT_MONTHS,
        help=f"Kaç aylık yayın penceresi taranacak (varsayılan: {DEFAULT_MONTHS}).",
    )
    parser.add_argument("--start-date", help="Yayın tarihi başlangıcı (YYYY-AA-GG). --months yerine.")
    parser.add_argument("--end-date", help="Yayın tarihi bitişi (YYYY-AA-GG, varsayılan: bugün).")
    parser.add_argument(
        "--window-days", type=int, default=MAX_WINDOW_DAYS,
        help=f"Tarih dilimi uzunluğu, en fazla {MAX_WINDOW_DAYS} (NVD sınırı).",
    )
    parser.add_argument(
        "--results-per-page", type=int, default=DEFAULT_RESULTS_PER_PAGE,
        help=f"Sayfa boyutu (varsayılan: {DEFAULT_RESULTS_PER_PAGE}), "
             f"en fazla {MAX_RESULTS_PER_PAGE} (NVD sınırı).",
    )
    parser.add_argument(
        "--sleep", type=float, default=None,
        help="İstekler arası bekleme (sn). Varsayılan: anahtarsız 6.0, anahtarlı 0.8.",
    )
    parser.add_argument("--retries", type=int, default=4, help="İstek başına yeniden deneme sayısı.")
    parser.add_argument("--timeout", type=float, default=60, help="İstek zaman aşımı (sn).")
    parser.add_argument(
        "--output", default=OUTPUT_PATH, help=f"Çıktı dosyası (varsayılan: {OUTPUT_PATH})."
    )
    parser.add_argument(
        "--allow-partial", action="store_true",
        help="Bazı istekler başarısız olsa bile mevcut dosyanın üzerine yaz.",
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)

    api_key = os.getenv("NVD_API_KEY") or None
    if api_key:
        log("NVD_API_KEY bulundu: 30 saniyede 50 istek sınırıyla çalışılıyor.")
    else:
        log("Not: NVD_API_KEY tanımlı değil — 30 saniyede 5 istek sınırı, tarama yavaş olacak.")

    end = _parse_date(args.end_date) if args.end_date else datetime.now(timezone.utc)
    start = _parse_date(args.start_date) if args.start_date else end - timedelta(
        days=int(args.months * 30.44)
    )
    if start >= end:
        log("HATA: başlangıç tarihi bitişten sonra olamaz.", sys.stderr)
        return 2

    try:
        targets = parse_targets(args.target, args.severity)
        windows = date_windows(start, end, args.window_days)
    except ValueError as e:
        log(f"HATA: {e}", sys.stderr)
        return 2

    log(f"Yayın penceresi: {start:%Y-%m-%d} .. {end:%Y-%m-%d} ({len(windows)} dilim)")

    all_records = {}
    errors = []
    per_severity = {}

    for severity in args.severity:
        target = targets[severity]
        log(f"\n{severity}: hedef {target} kayıt")
        records, severity_errors = fetch_severity(
            severity,
            target,
            windows,
            api_key=api_key,
            results_per_page=args.results_per_page,
            sleep_seconds=args.sleep,
            retries=args.retries,
            timeout=args.timeout,
        )
        errors.extend(severity_errors)
        per_severity[severity] = len(records)

        # CVE ID'siyle tekilleştirme: aynı kayıt farklı severity sorgularında
        # (ör. CVSS 3.1 HIGH / 4.0 CRITICAL) dönebiliyor.
        for record in records:
            all_records.setdefault(record["cve_id"], record)
        log(f"  {severity} tamam: {len(records)} kayıt (birleşik toplam {len(all_records)})")

    if errors:
        log(f"\n{len(errors)} istek başarısız:", sys.stderr)
        for message in errors[:10]:
            log(f"  - {message}", sys.stderr)

    if not all_records:
        log("\nHiç kayıt çekilemedi — mevcut dosyaya dokunulmadı.", sys.stderr)
        return 1

    if errors and not args.allow_partial and os.path.exists(args.output):
        log(
            f"\nKısmi sonuç ({len(all_records)} kayıt) mevcut {args.output} dosyasının "
            "üzerine YAZILMADI. Yine de yazmak için --allow-partial kullan.",
            sys.stderr,
        )
        return 1

    payload = {
        "source": "nvd",
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "window": {"start": f"{start:%Y-%m-%d}", "end": f"{end:%Y-%m-%d}"},
        "targets": targets,
        "per_severity": per_severity,
        "failed_requests": len(errors),
        "count": len(all_records),
        "cves": sorted(all_records.values(), key=lambda r: r["cve_id"]),
    }
    write_json_atomic(args.output, payload)

    log(f"\nTamamlandı. {len(all_records)} benzersiz CVE -> {args.output}")
    for severity, count in per_severity.items():
        log(f"  {severity}: {count}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
