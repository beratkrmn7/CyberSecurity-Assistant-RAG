"""Bilgi tabanının retrieval kalitesini ölçer. Sohbet modelini **kullanmaz**.

Her soru için beklenen bir *kaynak kategorisi* var: "fidye yazılımı
kampanyalarında hangi CVE'ler kullanıldı" sorusunun rastgele bir NVD
açıklamasına değil, CISA KEV kaydına düşmesi gerekiyor. Ölçüm tam olarak bunu
kontrol ediyor.

Değerlendirme uygulamanın **gerçek** ayarlarıyla yapılıyor: `TOP_K` ve
`MIN_SCORE` `src/rag_core.py`'den okunuyor, burada yeniden tanımlanmıyor.
Testi geçirmek için eşiği düşürmek ölçümü anlamsızlaştırırdı — eşik, uydurma
cevapları engellemek için orada.

Teşhis kolaylığı olsun diye ilk `--inspect-k` (varsayılan 5) sonuç yazdırılıyor;
ama **geçme koşulu** yalnızca uygulamanın gerçekten kullanacağı ilk `TOP_K`
sonuç ve `MIN_SCORE` üzerinden değerlendiriliyor.
"""

import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.http_fetch import log, write_json_atomic
from src.knowledge_base import (
    SOURCE_TYPE_ATTACK,
    SOURCE_TYPE_KEV,
    SOURCE_TYPE_NVD,
    SOURCE_TYPE_REPORT,
)

# Sorular Türkçe: uygulamanın gerçek kullanıcıları Türkçe soruyor ve retrieval'ın
# asıl zorluğu Türkçe soru / İngilizce doküman çifti.
EVAL_SET = (
    {
        "id": "apache-critical",
        "question": "Apache'yi etkileyen kritik güvenlik zafiyetleri neler?",
        "expected_source_types": (SOURCE_TYPE_NVD, SOURCE_TYPE_KEV, SOURCE_TYPE_REPORT),
        "expect_text": ("apache", "log4j", "log4shell", "http server", "tomcat", "struts"),
    },
    {
        "id": "windows-known-exploited",
        "question": "Bilinen şekilde istismar edilen Windows zafiyetleri hangileri?",
        "expected_source_types": (SOURCE_TYPE_KEV, SOURCE_TYPE_REPORT, SOURCE_TYPE_NVD),
        "expect_text": ("windows", "microsoft"),
    },
    {
        "id": "ransomware-cves",
        "question": "Fidye yazılımı (ransomware) kampanyalarında hangi CVE'ler kullanıldı?",
        # Bu soru KEV'e düşmeli: fidye yazılımı işareti yalnızca orada var.
        "expected_source_types": (SOURCE_TYPE_KEV,),
        "expect_metadata": ("known_ransomware", True),
    },
    {
        "id": "lazarus-attack-techniques",
        "question": "Lazarus Group hangi ATT&CK tekniklerini kullanıyor?",
        "expected_source_types": (SOURCE_TYPE_ATTACK, SOURCE_TYPE_REPORT),
        "expect_source_id": ("G0032",),
    },
    {
        "id": "zero-day-exploitation",
        "question": "Belgelenmiş zero-day istismarı örnekleri neler?",
        "expected_source_types": (SOURCE_TYPE_REPORT, SOURCE_TYPE_KEV, SOURCE_TYPE_NVD),
        "expect_text": ("zero-day", "zero day", "0-day", "exploited"),
    },
    {
        "id": "phishing-techniques",
        "question": "Tehdit aktörleri hangi phishing tekniklerini kullanıyor?",
        "expected_source_types": (SOURCE_TYPE_ATTACK, SOURCE_TYPE_REPORT),
        "expect_text": ("phishing", "spearphishing", "social engineering"),
    },
)


def load_metadata_index(db_path):
    """(kaynak, kayıt kimliği) -> (source_type, metadata) eşlemesi.

    `get_top_chunks` metadata döndürmüyor (arayüzün ihtiyacı yok). Ölçüm için
    ayrı bir okuma yapıyoruz; retrieval yolunu değiştirmemek bilinçli.
    """
    index = {}
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute("SELECT source, source_id, source_type, metadata FROM chunks")
        for source, source_id, source_type, metadata in rows:
            parsed = {}
            if metadata:
                try:
                    parsed = json.loads(metadata)
                except ValueError:
                    parsed = {}
            index[(source, source_id)] = (source_type, parsed)
    finally:
        conn.close()
    return index


def judge(case, results):
    """Sonuç listesi soruyu geçiriyor mu? (geçti mi, sebep) döndürür.

    `results`: [{source_type, source_id, text, metadata, score}] — yalnızca
    eşiği geçen ve uygulamanın gerçekten kullanacağı sonuçlar.
    """
    if not results:
        return False, "eşiği geçen sonuç yok"

    matching = [r for r in results if r["source_type"] in case["expected_source_types"]]
    if not matching:
        found = ", ".join(sorted({r["source_type"] or "?" for r in results}))
        return False, f"beklenen kategori yok (dönen: {found})"

    if "expect_source_id" in case:
        wanted = case["expect_source_id"]
        if not any(any(w in (r["source_id"] or "") for w in wanted) for r in matching):
            return False, f"beklenen kayıt kimliği yok ({', '.join(wanted)})"

    if "expect_metadata" in case:
        key, value = case["expect_metadata"]
        if not any(r["metadata"].get(key) == value for r in matching):
            return False, f"beklenen metadata yok ({key}={value})"

    if "expect_text" in case:
        needles = case["expect_text"]
        if not any(any(n in r["text"].lower() for n in needles) for r in matching):
            return False, f"beklenen terimlerden hiçbiri geçmiyor ({', '.join(needles)})"

    return True, "tamam"


def evaluate(case, metadata_index, top_k, min_score, inspect_k, get_top_chunks):
    """Tek bir soruyu değerlendirir ve rapor sözlüğü döndürür."""
    ranked = get_top_chunks(case["question"], top_k=inspect_k)

    rows = []
    for score, source, source_id, severity, text in ranked:
        source_type, metadata = metadata_index.get((source, source_id), (None, {}))
        rows.append(
            {
                "score": round(float(score), 3),
                "source": source,
                "source_id": source_id,
                "source_type": source_type,
                "severity": severity,
                "metadata": metadata,
                "text": text,
                "passes_threshold": float(score) >= min_score,
            }
        )

    # Uygulamanın gerçekte kullanacağı küme: ilk TOP_K, eşiği geçenler.
    effective = [r for r in rows[:top_k] if r["passes_threshold"]]
    passed, reason = judge(case, effective)

    return {
        "id": case["id"],
        "question": case["question"],
        "expected_source_types": list(case["expected_source_types"]),
        "passed": passed,
        "reason": reason,
        "effective_results": len(effective),
        "results": [
            {
                "score": row["score"],
                "source": row["source"],
                "source_id": row["source_id"],
                "source_type": row["source_type"],
                "severity": row["severity"],
                "passes_threshold": row["passes_threshold"],
                "preview": row["text"][:160].replace("\n", " ").strip(),
            }
            for row in rows
        ],
    }


def build_parser():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--inspect-k", type=int, default=5,
        help="Teşhis için yazdırılacak sonuç sayısı (geçme koşulunu etkilemez).",
    )
    parser.add_argument("--json", dest="json_path", help="Sonuçları bu dosyaya JSON olarak yaz.")
    parser.add_argument("--only", nargs="+", help="Yalnızca bu soru kimliklerini çalıştır.")
    return parser


def _print_case(result, min_score, top_k):
    log("=" * 78)
    log(f"[{result['id']}] {result['question']}")
    log(f"beklenen kategori: {', '.join(result['expected_source_types'])}")
    log(f"{'skor':>6}  {'eşik':>5}  {'kaynak türü':<14} {'kaynak':<26} {'kayıt':<22} önizleme")

    for index, row in enumerate(result["results"]):
        marker = "*" if index < top_k and row["passes_threshold"] else " "
        log(
            f"{marker}{row['score']:>5.3f}  "
            f"{'evet' if row['passes_threshold'] else 'hayır':>5}  "
            f"{(row['source_type'] or '-'):<14} {(row['source'] or '')[:25]:<26} "
            f"{(row['source_id'] or '')[:21]:<22} {row['preview'][:70]}"
        )

    verdict = "GEÇTİ" if result["passed"] else "KALDI"
    log(f"-> {verdict}: {result['reason']}  "
        f"(uygulamanın kullanacağı sonuç: {result['effective_results']}, "
        f"TOP_K={top_k}, MIN_SCORE={min_score})\n")


def main(argv=None):
    args = build_parser().parse_args(argv)

    # İçeride import: modül seviyesinde import etmek `--help` için bile
    # veritabanı yolunu ve model ayarlarını çözmeye çalışırdı.
    from src.rag_core import DB_PATH, MIN_SCORE, TOP_K, get_top_chunks

    if not os.path.exists(DB_PATH):
        log(f"HATA: veritabanı yok ({DB_PATH}). Önce bilgi tabanını kur.", sys.stderr)
        return 2

    cases = EVAL_SET
    if args.only:
        wanted = set(args.only)
        cases = [c for c in EVAL_SET if c["id"] in wanted]
        if not cases:
            log(f"HATA: eşleşen soru yok: {', '.join(sorted(wanted))}", sys.stderr)
            return 2

    metadata_index = load_metadata_index(DB_PATH)
    log(f"Veritabanı: {DB_PATH} ({len(metadata_index)} chunk)")
    log(f"Ayarlar: TOP_K={TOP_K}, MIN_SCORE={MIN_SCORE} (rag_core'dan okundu, değiştirilmedi)\n")

    started = time.monotonic()
    results = []
    for case in cases:
        result = evaluate(case, metadata_index, TOP_K, MIN_SCORE, args.inspect_k, get_top_chunks)
        results.append(result)
        _print_case(result, MIN_SCORE, TOP_K)

    passed = sum(1 for r in results if r["passed"])
    elapsed = time.monotonic() - started

    log("=" * 78)
    log(f"SONUÇ: {passed}/{len(results)} soru beklenen kaynak kategorisini getirdi "
        f"({elapsed:.1f} sn)")
    for result in results:
        mark = "GEÇTİ " if result["passed"] else "KALDI "
        log(f"  {mark} {result['id']:<28} {result['reason']}")

    if args.json_path:
        write_json_atomic(
            args.json_path,
            {
                "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                "db_path": DB_PATH,
                "min_score": MIN_SCORE,
                "top_k": TOP_K,
                "passed": passed,
                "total": len(results),
                "elapsed_seconds": round(elapsed, 2),
                "results": results,
            },
        )
        log(f"\nJSON: {args.json_path}")

    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
