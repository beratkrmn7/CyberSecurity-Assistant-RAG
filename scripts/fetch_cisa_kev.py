"""CISA KEV (Known Exploited Vulnerabilities) kataloğunu çeker.

KEV, NVD'den farklı bir soruya cevap veriyor: bir zafiyetin *vahşi doğada
istismar edildiği kanıtlanmış* mı? "Fidye yazılımı kampanyalarında hangi
CVE'ler kullanıldı" sorusunun cevabı NVD açıklamalarında yok — KEV'in
`knownRansomwareCampaignUse` alanında var.

## Kaynak

Birincil adres CISA'nın kendi yayımladığı makine okunabilir feed'i. Bazı
ağlardan bu adres CDN katmanında 403 dönebiliyor; o durumda CISA'nın kendi
GitHub kuruluşundaki (`cisagov`) resmî aynası kullanılıyor. İkisi de CISA
tarafından yayımlanıyor — üçüncü taraf toplayıcı, blog ya da SEO sitesi
kullanılmıyor. Hangi adresin veriyi verdiği çıktıya yazılıyor.
"""

import argparse
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.http_fetch import FetchError, get_json, log, write_json_atomic

OUTPUT_PATH = os.path.join("data", "cisa_kev.json")

# Sıra önemli: birincil adres CISA'nın kendi sunucusu.
KEV_URLS = (
    "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json",
    "https://raw.githubusercontent.com/cisagov/kev-data/main/known_exploited_vulnerabilities.json",
)

# Katalogda 1600'den fazla kayıt var; hepsini almak chunk bütçesini tek başına
# tüketirdi. Varsayılan seçim: fidye yazılımıyla ilişkili kayıtların *tamamı*,
# ardından en yeni eklenenler. Böylece "ransomware" sorusu tam kapsanıyor.
#
# 400 sayısı ölçümle seçildi: katalogda bilinen fidye yazılımı kullanımı olan
# 332 kayıt var, dolayısıyla 400 hepsini alıp üstüne en güncel ~70 kaydı da
# getiriyor. 300'de sınır tam fidye yazılımı kayıtlarının ortasına düşüyor ve
# güncel istismar edilen zafiyetlerden hiçbiri girmiyordu.
DEFAULT_LIMIT = 400

RANSOMWARE_KNOWN = "known"


def normalize_entry(entry):
    """Ham KEV kaydını düz sözlüğe çevirir. CVE ID yoksa None."""
    cve_id = (entry.get("cveID") or "").strip()
    if not cve_id:
        return None

    return {
        "cve_id": cve_id,
        "vendor_project": entry.get("vendorProject"),
        "product": entry.get("product"),
        "vulnerability_name": entry.get("vulnerabilityName"),
        "short_description": entry.get("shortDescription"),
        "date_added": entry.get("dateAdded"),
        "required_action": entry.get("requiredAction"),
        "due_date": entry.get("dueDate"),
        "known_ransomware_campaign_use": entry.get("knownRansomwareCampaignUse") or "Unknown",
        "notes": entry.get("notes"),
        "cwes": entry.get("cwes") or [],
    }


def is_ransomware(record):
    value = record.get("known_ransomware_campaign_use", "")
    return str(value).strip().lower() == RANSOMWARE_KNOWN


def select_entries(records, limit, ransomware_only=False):
    """Kayıtları önceliklendirip `limit` tanesini seçer.

    Öncelik sırası: önce fidye yazılımı kampanyalarında kullanıldığı bilinenler
    (en yeniden eskiye), sonra kalanlar (yine en yeniden eskiye). Sıralama
    tamamen `date_added` + CVE ID üzerinden, yani deterministik.
    """

    def _sort_key(record):
        return (record.get("date_added") or "", record.get("cve_id") or "")

    ransomware = sorted([r for r in records if is_ransomware(r)], key=_sort_key, reverse=True)
    if ransomware_only:
        return ransomware[:limit] if limit else ransomware

    others = sorted([r for r in records if not is_ransomware(r)], key=_sort_key, reverse=True)
    selected = ransomware + others
    return selected[:limit] if limit else selected


def fetch_catalog(urls=KEV_URLS, **kwargs):
    """İlk çalışan adresten kataloğu indirir. (veri, adres) döndürür."""
    errors = []
    for url in urls:
        log(f"KEV kataloğu indiriliyor: {url}")
        try:
            data = get_json(url, **kwargs)
        except FetchError as e:
            log(f"  başarısız: {e}", sys.stderr)
            errors.append(str(e))
            continue
        if not isinstance(data, dict) or "vulnerabilities" not in data:
            message = f"{url}: beklenen 'vulnerabilities' alanı yok"
            log(f"  başarısız: {message}", sys.stderr)
            errors.append(message)
            continue
        return data, url
    raise FetchError("KEV kataloğu hiçbir adresten alınamadı: " + "; ".join(errors))


def build_parser():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--limit", type=int, default=DEFAULT_LIMIT,
        help=f"Kaç kayıt saklanacak; 0 = tamamı (varsayılan: {DEFAULT_LIMIT}).",
    )
    parser.add_argument(
        "--ransomware-only", action="store_true",
        help="Yalnızca fidye yazılımı kampanyalarında kullanıldığı bilinen CVE'ler.",
    )
    parser.add_argument("--retries", type=int, default=4, help="Yeniden deneme sayısı.")
    parser.add_argument("--timeout", type=float, default=60, help="İstek zaman aşımı (sn).")
    parser.add_argument(
        "--output", default=OUTPUT_PATH, help=f"Çıktı dosyası (varsayılan: {OUTPUT_PATH})."
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)

    try:
        catalog, url = fetch_catalog(retries=args.retries, timeout=args.timeout)
    except FetchError as e:
        # Mevcut dosyaya dokunulmuyor: elimizde geçerli bir katalog varsa
        # başarısız bir indirme onu boş bir dosyayla değiştirmemeli.
        log(f"HATA: {e}", sys.stderr)
        log("Mevcut çıktı dosyasına dokunulmadı.", sys.stderr)
        return 1

    raw_entries = catalog.get("vulnerabilities") or []
    records = [r for r in (normalize_entry(e) for e in raw_entries) if r]

    # CVE ID'siyle tekilleştirme — katalogda tekrar beklenmiyor ama garanti değil.
    unique = {}
    for record in records:
        unique.setdefault(record["cve_id"], record)
    records = list(unique.values())

    if not records:
        log("HATA: katalogda kullanılabilir kayıt yok; dosya yazılmadı.", sys.stderr)
        return 1

    selected = select_entries(records, args.limit, args.ransomware_only)
    ransomware_count = sum(1 for r in selected if is_ransomware(r))

    payload = {
        "source": "cisa-kev",
        "source_url": url,
        "catalog_version": catalog.get("catalogVersion"),
        "date_released": catalog.get("dateReleased"),
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "total_in_catalog": len(records),
        "ransomware_count": ransomware_count,
        "count": len(selected),
        "vulnerabilities": selected,
    }
    write_json_atomic(args.output, payload)

    log(
        f"\nTamamlandı. Katalogda {len(records)} kayıt, seçilen {len(selected)} "
        f"({ransomware_count} tanesi bilinen fidye yazılımı kullanımı) -> {args.output}"
    )
    log(f"Katalog sürümü: {catalog.get('catalogVersion')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
