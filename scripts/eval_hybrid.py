"""Hibrit (semantik + sözcüksel) retrieval'i saf semantiğe karşı ölçer.

Neden: sorular Türkçe, CVE metinleri İngilizce. Embedding çapraz-dilli
eşleştirmede zayıf — "Apache zafiyetleri neler?" 0.368 alıp eşiğin altında
kalırken "mercimek çorbası tarifi" 0.407 alıp eşiği geçebiliyor.

Gözlem: dil farkına *rağmen* eşleşen kelimeler var. Özel adlar ve teknik
terimler iki dilde de aynı yazılıyor (Apache, Windows, Lazarus, phishing, SOC,
buffer overflow, CVE); "mercimek" ise hiçbir chunk'ta geçmiyor. Yani sözcüksel
örtüşme, semantik skorun yanıldığı yerde bağımsız bir kanıt.

Bu betik
    birleşik = kosinüs + beta * sözcüksel
formülünü beta ve eşik ızgarasında tarar. Sözcüksel skorun kendisi
`rag_core.lexical_scores()` ile hesaplanır — üretimdeki fonksiyonun aynısı,
yani ölçtüğümüz şey gerçekten çalışan şey.

Kullanım:
    python scripts/eval_hybrid.py
"""

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.eval_retrieval import PROBES  # noqa: E402
from src.rag_core import (  # noqa: E402
    content_words,
    embed_text,
    lexical_scores,
    load_all_embeddings,
)

BETAS = (0.0, 0.1, 0.15, 0.2, 0.3, 0.5)
THRESHOLDS = (0.36, 0.38, 0.40, 0.42, 0.44, 0.46, 0.48, 0.50)


def main():
    rows = load_all_embeddings()
    if not rows:
        print("Veritabanı boş. Önce: python scripts/ingest_data.py", file=sys.stderr)
        return 1

    matrix = np.stack([r[4] for r in rows])

    # Her probe için kosinüs ve sözcüksel skor vektörlerini bir kez hesapla.
    data = []
    for query, expected, group in PROBES:
        data.append(
            {
                "query": query,
                "expected": expected,
                "group": group,
                "cos": matrix @ embed_text(query),
                "lex": lexical_scores(query),
                "content": len(content_words(query)),
            }
        )

    # ── Sözcüksel sinyal tek başına ne diyor? ────────────────────
    print("SÖZCÜKSEL SİNYAL (en yüksek kapsama)\n")
    print(f"{'sorgu':<44} {'grup':<10} {'kosinus':>8} {'sozcuksel':>10}")
    print("-" * 76)
    for d in data:
        print(
            f"{d['query'][:43]:<44} {d['group']:<10} "
            f"{d['cos'].max():>8.3f} {d['lex'].max():>10.3f}"
        )

    print("\n\nGRUP ÖZETİ (sözcüksel en yüksek)")
    print(f"{'grup':<12} {'n':>3} {'min':>7} {'ort':>7} {'max':>7}")
    print("-" * 40)
    for group in ("alakali", "alakasiz", "iceriksiz"):
        g = [d["lex"].max() for d in data if d["group"] == group]
        print(f"{group:<12} {len(g):>3} {min(g):>7.3f} {sum(g)/len(g):>7.3f} {max(g):>7.3f}")

    # ── Izgara taraması ──────────────────────────────────────────
    n_pos = sum(1 for d in data if d["expected"])
    n_neg = len(data) - n_pos

    print("\n\nBİRLEŞİK SKOR TARAMASI")
    print("kural: birlesik >= esik  VE  icerik >= 1\n")
    print(f"{'beta':>5} {'esik':>6} {'gecen':>8} {'reddedilen':>12} {'kacan':>6} {'y.gecen':>8}")
    print("-" * 52)

    results = []
    for beta in BETAS:
        for d in data:
            d["combined"] = float((d["cos"] + beta * d["lex"]).max())
        for thr in THRESHOLDS:
            tp = fp = tn = fn = 0
            for d in data:
                passes = d["combined"] >= thr and d["content"] >= 1
                if d["expected"] and passes:
                    tp += 1
                elif d["expected"]:
                    fn += 1
                elif passes:
                    fp += 1
                else:
                    tn += 1
            results.append((fn + fp, fn, fp, beta, thr, tp, tn))
            print(f"{beta:>5.2f} {thr:>6.2f} {tp:>5}/{n_pos:<2} {tn:>9}/{n_neg:<2} "
                  f"{fn:>6} {fp:>8}")

    # Önce toplam hata, sonra yanlış geçen (uydurma cevap, reddedilmekten kötü).
    results.sort(key=lambda x: (x[0], x[2]))

    print("\n\nEN İYİ 6 KONFİGÜRASYON")
    print(f"{'beta':>5} {'esik':>6} {'gecen':>6} {'reddedilen':>11} {'kacan':>6} {'y.gecen':>8}")
    print("-" * 50)
    for _, fn, fp, beta, thr, tp, tn in results[:6]:
        print(f"{beta:>5.2f} {thr:>6.2f} {tp:>6} {tn:>11} {fn:>6} {fp:>8}")

    # ── Kazananın hata dökümü ────────────────────────────────────
    err, fn, fp, beta, thr, tp, tn = results[0]
    print(f"\n\nKAZANAN (beta={beta}, esik={thr}) HATA DÖKÜMÜ")
    for d in data:
        combined = float((d["cos"] + beta * d["lex"]).max())
        passes = combined >= thr and d["content"] >= 1
        if d["expected"] != passes:
            kind = "KACAN" if d["expected"] else "YANLIS-GECEN"
            print(f"   {kind:<14} {d['query']:<44} "
                  f"kos={d['cos'].max():.3f} soz={d['lex'].max():.3f} bir={combined:.3f}")
    if err == 0:
        print("   (hata yok)")

    return 0


if __name__ == "__main__":
    sys.exit(main())
