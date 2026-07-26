"""Retrieval kapısı (gate) için aday stratejileri etiketli bir probe setinde ölçer.

Sorun: ham kosinüs eşiği kısa ve içeriksiz sorgularda başarısız. "cevap ver"
gibi bir sorgu hiçbir konu belirtmediği için spesifik olmayan bir vektöre
dönüşüyor ve *her şeye* orta derecede benziyor; en iyi skoru 0.409 çıkıp 0.40
eşiğini sıyırıyor ve model alakasız CVE'lerle cevap uyduruyor.

Bu betik tek bir eşik yerine birkaç aday istatistiği aynı probe seti üzerinde
hesaplar ve hangisinin "cevaplanmalı" / "reddedilmeli" gruplarını daha temiz
ayırdığını raporlar:

  top1    : en yüksek kosinüs benzerliği (mevcut yöntem)
  z       : (top1 - ortalama) / standart sapma — sorgunun *kendi* skor
            dağılımına göre normalize edilmiş tepe. Vektör spesifikse tepe
            dağılımdan belirgin şekilde ayrışır; belirsizse dağılım düzdür.
  margin  : top1 - top2, tepe ne kadar keskin
  content : durak sözcükler atıldıktan sonra kalan kelime sayısı

Kullanım:
    python scripts/eval_retrieval.py
    python scripts/eval_retrieval.py --json   # makine okunur çıktı
"""

import argparse
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.rag_core import (  # noqa: E402
    MIN_SCORE,
    content_words,
    embed_text,
    load_all_embeddings,
)

# ── Probe seti ───────────────────────────────────────────────────
# (sorgu, cevaplanmalı mı, grup)
PROBES = [
    # Alakalı — veritabanında karşılığı var, cevaplanmalı
    ("Lazarus grubu hangi teknikleri kullanıyor?", True, "alakali"),
    ("Lazarus hangi ülkeyle ilişkilendiriliyor?", True, "alakali"),
    ("Apache'yi etkileyen kritik zafiyetler neler?", True, "alakali"),
    ("Apache'yi etkileyen güvenlik açıkları", True, "alakali"),
    ("Apache zafiyetleri neler?", True, "alakali"),
    ("Kritik seviyeli Windows zafiyetleri neler?", True, "alakali"),
    ("Fidye yazılımı saldırılarında kullanılan CVE'ler?", True, "alakali"),
    ("kimlik doğrulamayı atlatan güvenlik açıkları", True, "alakali"),
    ("buffer overflow zafiyetleri neler?", True, "alakali"),
    ("SOC nedir ve ne işe yarar?", True, "alakali"),
    ("phishing saldırıları hakkında ne biliyorsun?", True, "alakali"),
    ("uzaktan kod çalıştırmaya izin veren açıklar", True, "alakali"),

    # Alakasız ama anlamlı — konu var, veritabanında yok, reddedilmeli
    ("mercimek çorbası nasıl yapılır", False, "alakasiz"),
    ("mercimek çorbası tarifi", False, "alakasiz"),
    ("yarın hava nasıl olacak", False, "alakasiz"),
    ("en iyi futbol takımı hangisi", False, "alakasiz"),
    ("İstanbul'da gezilecek yerler", False, "alakasiz"),
    ("kedi maması önerisi", False, "alakasiz"),
    ("gitar çalmayı nasıl öğrenirim", False, "alakasiz"),

    # İçeriksiz / dejenere — hiçbir konu belirtmiyor, reddedilmeli
    ("cevap ver", False, "iceriksiz"),
    ("nasılsın", False, "iceriksiz"),
    ("anlat", False, "iceriksiz"),
    ("açıkla", False, "iceriksiz"),
    ("bilgi ver", False, "iceriksiz"),
    ("devam et", False, "iceriksiz"),
    ("ne var ne yok", False, "iceriksiz"),
    ("test", False, "iceriksiz"),
    ("selam", False, "iceriksiz"),
    ("tamam", False, "iceriksiz"),
]

def stats_for(query, matrix):
    """Bir sorgu için tüm aday istatistikleri hesaplar."""
    q = embed_text(query)
    scores = matrix @ q
    order = np.sort(scores)[::-1]

    mean = float(scores.mean())
    std = float(scores.std())
    top1 = float(order[0])
    top2 = float(order[1]) if len(order) > 1 else top1

    return {
        "query": query,
        "top1": top1,
        "top2": top2,
        "mean": mean,
        "std": std,
        "z": (top1 - mean) / std if std > 0 else 0.0,
        "margin": top1 - top2,
        "content": len(content_words(query)),
    }


def evaluate(rule, rows):
    """Bir kural fonksiyonunu probe setinde uygular; karışıklık matrisi döndürür."""
    tp = fp = tn = fn = 0
    misses = []
    for r in rows:
        predicted = rule(r)
        if r["expected"] and predicted:
            tp += 1
        elif r["expected"] and not predicted:
            fn += 1
            misses.append(("KACAN", r["query"]))
        elif not r["expected"] and predicted:
            fp += 1
            misses.append(("YANLIS-GECEN", r["query"]))
        else:
            tn += 1
    return {"tp": tp, "fp": fp, "tn": tn, "fn": fn, "misses": misses}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true", help="Makine okunur çıktı")
    args = ap.parse_args()

    rows_db = load_all_embeddings()
    if not rows_db:
        print("Veritabanı boş. Önce: python scripts/ingest_data.py", file=sys.stderr)
        return 1
    matrix = np.stack([r[4] for r in rows_db])

    rows = []
    for query, expected, group in PROBES:
        s = stats_for(query, matrix)
        s["expected"] = expected
        s["group"] = group
        rows.append(s)

    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0

    # ── Ham istatistik tablosu ───────────────────────────────────
    print(f"Veritabanı: {len(rows_db)} chunk | mevcut eşik: {MIN_SCORE:.2f}\n")
    print(f"{'sorgu':<44} {'grup':<10} {'top1':>6} {'z':>6} {'marj':>6} {'icerik':>7}")
    print("-" * 84)
    for r in rows:
        print(
            f"{r['query'][:43]:<44} {r['group']:<10} "
            f"{r['top1']:>6.3f} {r['z']:>6.2f} {r['margin']:>6.3f} {r['content']:>7}"
        )

    # ── Grup özetleri ────────────────────────────────────────────
    print("\n\nGRUP ÖZETİ")
    print(f"{'grup':<12} {'n':>3} {'top1 min':>9} {'top1 max':>9} {'z min':>7} {'z max':>7}")
    print("-" * 52)
    for group in ("alakali", "alakasiz", "iceriksiz"):
        g = [r for r in rows if r["group"] == group]
        print(
            f"{group:<12} {len(g):>3} "
            f"{min(r['top1'] for r in g):>9.3f} {max(r['top1'] for r in g):>9.3f} "
            f"{min(r['z'] for r in g):>7.2f} {max(r['z'] for r in g):>7.2f}"
        )

    # ── Aday kurallar ────────────────────────────────────────────
    candidates = {
        "A. top1 >= 0.40 (mevcut)": lambda r: r["top1"] >= 0.40,
        "B. top1 >= 0.42": lambda r: r["top1"] >= 0.42,
        "C. top1 >= 0.45": lambda r: r["top1"] >= 0.45,
        "D. z >= 2.0": lambda r: r["z"] >= 2.0,
        "E. z >= 2.5": lambda r: r["z"] >= 2.5,
        "F. z >= 3.0": lambda r: r["z"] >= 3.0,
        "G. icerik >= 1": lambda r: r["content"] >= 1,
        "H. top1>=0.40 ve icerik>=1": lambda r: r["top1"] >= 0.40 and r["content"] >= 1,
        "I. top1>=0.40 ve z>=2.0": lambda r: r["top1"] >= 0.40 and r["z"] >= 2.0,
        "J. top1>=0.40 ve z>=2.5": lambda r: r["top1"] >= 0.40 and r["z"] >= 2.5,
        "K. top1>=0.40 ve icerik>=1 ve z>=2.0":
            lambda r: r["top1"] >= 0.40 and r["content"] >= 1 and r["z"] >= 2.0,
    }

    n_pos = sum(1 for r in rows if r["expected"])
    n_neg = len(rows) - n_pos

    print("\n\nADAY KURALLAR  (hedef: kacan=0, yanlis-gecen=0)")
    print(f"{'kural':<38} {'gecen':>8} {'reddedilen':>12} {'kacan':>6} {'y.gecen':>8}")
    print("-" * 76)
    results = {}
    for name, rule in candidates.items():
        m = evaluate(rule, rows)
        results[name] = m
        print(
            f"{name:<38} {m['tp']:>5}/{n_pos:<2} {m['tn']:>9}/{n_neg:<2} "
            f"{m['fn']:>6} {m['fp']:>8}"
        )

    # ── En iyi kuralların hataları ───────────────────────────────
    print("\n\nHATA DÖKÜMÜ")
    for name, m in results.items():
        if not m["misses"]:
            print(f"\n{name}: HATASIZ")
            continue
        if m["fn"] + m["fp"] > 4:
            continue  # çok kötü kuralların dökümünü yazma
        print(f"\n{name}:")
        for kind, q in m["misses"]:
            print(f"   {kind:<14} {q}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
