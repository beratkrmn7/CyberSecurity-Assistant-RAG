"""NVD API'sinden CVE kayıtlarını çeker ve data/cve_sample.json'a yazar.

Severity artık sabit değil: birden fazla seviye çekebilirsin. Bu, arayüzdeki
severity filtresini anlamlı kılar — tek seviye çekilirse filtrelenecek bir şey
kalmaz.
"""

import argparse
import json
import os
import sys

import requests
from dotenv import load_dotenv

load_dotenv()

NVD_URL = "https://services.nvd.nist.gov/rest/json/cves/2.0"
OUTPUT_PATH = "data/cve_sample.json"
VALID_SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW")


def fetch_page(severity, results_per_page, start_index, api_key=None):
    params = {
        "resultsPerPage": results_per_page,
        "startIndex": start_index,
        "cvssV3Severity": severity,
    }
    headers = {"apiKey": api_key} if api_key else {}
    response = requests.get(NVD_URL, params=params, headers=headers, timeout=30)
    response.raise_for_status()
    return response.json()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--severity",
        nargs="+",
        default=["CRITICAL"],
        choices=VALID_SEVERITIES,
        help="Çekilecek severity seviyeleri (birden fazla verilebilir).",
    )
    parser.add_argument(
        "--per-severity",
        type=int,
        default=50,
        help="Her severity için çekilecek kayıt sayısı (varsayılan: 50).",
    )
    args = parser.parse_args()

    api_key = os.getenv("NVD_API_KEY") or None
    if not api_key:
        print("Not: NVD_API_KEY tanımlı değil, düşük rate limit ile devam ediliyor.")

    os.makedirs("data", exist_ok=True)

    all_vulns = []
    for severity in args.severity:
        print(f"{severity} seviyesinden {args.per_severity} kayıt çekiliyor...")
        try:
            data = fetch_page(severity, args.per_severity, 0, api_key)
        except requests.RequestException as e:
            print(f"  HATA ({severity}): {e}", file=sys.stderr)
            continue

        vulns = data.get("vulnerabilities", [])
        all_vulns.extend(vulns)
        print(f"  çekilen: {len(vulns)} / NVD'deki toplam: {data.get('totalResults', 0)}")

    if not all_vulns:
        print("Hiç kayıt çekilemedi, dosya yazılmadı.", file=sys.stderr)
        return 1

    # ingest_data.py hem {"vulnerabilities": [...]} hem düz liste okuyabiliyor;
    # NVD'nin kendi formatına uyumlu kalmak için sarmalayarak yazıyoruz.
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump({"vulnerabilities": all_vulns}, f, ensure_ascii=False, indent=2)

    print(f"\nTamamlandı. Toplam {len(all_vulns)} kayıt -> {OUTPUT_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
