"""Farklı sohbet modellerini aynı RAG bağlamı üzerinde karşılaştırır.

Neden gerekli: `qwen2.5-1.5b` doğru kayıtları buluyor ama İngilizce bağlamdan
Türkçe cevap üretirken bozuluyor ("manipülasyon via sosyal engeller",
"kompomiş siteleri"). Bu bir *retrieval* değil *üretim* sorunu. README daha
büyük bir model öneriyordu ama bu test edilmemiş bir tahmindi.

Yöntem — adil karşılaştırma için iki önlem:

  1. **Retrieval bir kez yapılır.** Prompt'lar (system + bağlam + soru) bir kez
     üretilip bütün modellere birebir aynı gönderilir. Böylece ölçülen tek
     değişken üretim kalitesi olur, retrieval rastgeleliği değil.
  2. **Her model ayrı alt süreçte çalışır.** 4 modeli aynı anda bellekte tutmak
     ~8.5 GB eder; alt süreç çıkınca bellek kesin olarak geri verilir.

Kalite yargısı otomatikleştirilmiyor. Elde edilebilen nesnel ölçütler (süre,
tekrar, uzunluk) tabloya yazılır; cevapların kendisi yan yana rapora basılır ve
Türkçe kalitesine insan karar verir. Buradaki tek LLM zaten ölçülen modelin
kendisi olduğu için "LLM-as-judge" güvenilir olmazdı.

Kullanım:
    python scripts/eval_models.py --models qwen2.5-1.5b qwen3-1.7b phi-3.5-mini
    python scripts/eval_models.py --out docs/model-comparison.md
"""

import argparse
import json
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.rag_core import (  # noqa: E402
    MAX_TOKENS,
    MODEL_NAME,
    TEMPERATURE,
    TOP_K,
    TRUNCATION_NOTE,
    GenerationFailedError,
    get_manager,
    load_chat_client,
    prepare_query,
    stream_completion,
    uses_thinking,
)

DEFAULT_MODELS = ["qwen2.5-1.5b", "qwen3-1.7b", "phi-3.5-mini", "qwen3-4b"]

# Hepsi eşiği geçen, cevaplanabilir sorular. Amaç kapıyı değil üretimi ölçmek.
QUESTIONS = [
    "Lazarus grubu hangi teknikleri kullanıyor?",
    "Apache'yi etkileyen kritik zafiyetler neler?",
    "buffer overflow zafiyetleri neler?",
    "kimlik doğrulamayı atlatan güvenlik açıkları",
    "Apache zafiyetleri neler?",
]


# Düşünme (reasoning) modu yönetimi `rag_core` içinde: `/no_think` işareti ve
# <think> bloğunun akıştan ayıklanması `stream_completion()` tarafından
# `model_name`'e bakılarak yapılıyor. Burada ayrıca uygulanmıyor ki ölçtüğümüz
# şey gerçekten üretimde çalışan davranış olsun.


# ── Metinsel ölçütler ────────────────────────────────────────────
def ngram_stats(text, n=3):
    """Kelime düzeyinde n-gram çeşitliliği ve en çok tekrarlanan n-gram sayısı.

    distinct-3 düşükse model kendini tekrar ediyor demektir; README'deki tekrar
    ölçümlerinde de aynı ölçüt kullanıldı.
    """
    words = text.lower().split()
    if len(words) < n:
        return {"distinct_3": 1.0, "max_repeat": 0, "words": len(words)}

    grams = Counter(tuple(words[i:i + n]) for i in range(len(words) - n + 1))
    return {
        "distinct_3": len(grams) / sum(grams.values()),
        "max_repeat": max(grams.values()),
        "words": len(words),
    }


# ── Worker: tek bir modeli ölçer ─────────────────────────────────
def run_worker(alias, prompts_path, out_path):
    """Verilen prompt'ları tek bir modelle çalıştırıp ölçümleri JSON'a yazar."""
    prompts = json.loads(Path(prompts_path).read_text(encoding="utf-8"))

    load_started = time.time()
    try:
        client = load_chat_client(alias)
    except Exception as e:
        Path(out_path).write_text(
            json.dumps({"alias": alias, "error": f"{type(e).__name__}: {e}"},
                       ensure_ascii=False),
            encoding="utf-8",
        )
        return 1
    load_seconds = time.time() - load_started
    thinking = uses_thinking(alias)

    runs = []
    for item in prompts:
        started = time.time()
        first_token_at = None
        parts = []

        # model_name geçiliyor: /no_think ve <think> ayıklaması rag_core içinde,
        # üretimdekiyle aynı kod yolunda yapılıyor.
        # Üretim hatası artık tipli geliyor (eskiden metne çevrilip cevabın
        # içine yazılıyordu ve bozuk bir model "cevap vermiş" gibi ölçülüyordu).
        # Karşılaştırma koşumu tek bir modelin hatası yüzünden düşmemeli:
        # başarısızlık satır olarak kaydedilir.
        failed = None
        try:
            for delta in stream_completion(
                item["messages"], chat_client=client, model_name=alias
            ):
                if first_token_at is None:
                    first_token_at = time.time() - started
                parts.append(delta)
        except GenerationFailedError as e:
            failed = f"{type(e.original).__name__}"

        answer = "".join(parts).strip()
        raw = answer
        elapsed = time.time() - started
        truncated = TRUNCATION_NOTE.strip() in raw

        runs.append(
            {
                "question": item["question"],
                "answer": answer,
                # Düşünme bloğu kırpıldıysa fark buradan görünür.
                "raw_chars": len(raw),
                "ttft": first_token_at,
                "seconds": elapsed,
                "deltas": len(parts),
                "chars": len(answer),
                "truncated": truncated,
                "empty": not answer,
                "failed": failed,
                **ngram_stats(answer),
            }
        )
        print(f"  [{alias}] {item['question'][:40]:<42} {elapsed:5.1f}s "
              f"{len(answer):>5} kr" + (f"  HATA: {failed}" if failed else ""),
              flush=True)

    Path(out_path).write_text(
        json.dumps(
            {
                "alias": alias,
                "load_seconds": load_seconds,
                "no_think": thinking,
                "runs": runs,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return 0


# ── Driver ───────────────────────────────────────────────────────
def build_prompts():
    """Her soru için RAG prompt'unu bir kez üretir (tüm modeller aynısını alır)."""
    prompts = []
    for question in QUESTIONS:
        prepared = prepare_query(question)
        if not prepared["ready"]:
            print(f"  ATLANDI (eşiği geçemedi): {question}", file=sys.stderr)
            continue
        prompts.append(
            {
                "question": question,
                "messages": prepared["messages"],
                "sources": prepared["sources"],
                # Prefill maliyeti prompt uzunluğuyla ölçekleniyor; TOP_K
                # değiştirildiğinde farkın nereden geldiğini görebilmek için.
                "prompt_chars": sum(len(m["content"]) for m in prepared["messages"]),
            }
        )
    return prompts


def model_available(manager, alias):
    try:
        return manager.catalog.get_model(alias).is_cached
    except Exception:
        return False


def write_report(prompts, results, out_path, elapsed_total):
    lines = []
    add = lines.append

    add("# Model karşılaştırması\n")
    add("Aynı RAG bağlamı üzerinde farklı sohbet modellerinin üretim kalitesi ve hızı.\n")
    add(f"- Üretilen: `scripts/eval_models.py`  ")
    add(f"- Ayarlar: `MAX_TOKENS={MAX_TOKENS}`, `TEMPERATURE={TEMPERATURE}`, "
        f"`TOP_K={TOP_K}`  ")
    add(f"- Soru sayısı: {len(prompts)}  ")
    add(f"- Ortalama prompt uzunluğu: "
        f"{sum(p['prompt_chars'] for p in prompts) / len(prompts):.0f} karakter  ")
    add(f"- Toplam süre: {elapsed_total / 60:.1f} dk\n")
    add("Prompt'lar tüm modellere **birebir aynı** gönderildi; retrieval bir kez "
        "yapıldı. Ölçülen tek değişken üretim.\n")

    if any(r.get("no_think") for r in results):
        add("> **Not:** Qwen3 ailesi hibrit reasoning modeli ve varsayılan olarak "
            "`<think>` bloğu üretiyor. Ölçüldü — varsayılan modda `qwen3-1.7b` "
            "400 token'lık bütçenin tamamını düşünmeye harcayıp `</think>`'i hiç "
            "kapatmadı, yani 35 saniyede **sıfır karakter** cevap verdi. Adil "
            "karşılaştırma için bu modellerde `/no_think` işareti kullanıldı ve "
            "artakalan `<think>` blokları temizlendi. Üretime alınırsa aynı "
            "düzenlemenin `rag_core` içinde de yapılması gerekir.\n")

    # ── Özet tablo ───────────────────────────────────────────────
    add("## Özet\n")
    add("| Model | Yükleme | Ort. süre | Ort. ilk token | Ort. uzunluk | "
        "distinct-3 | En kötü tekrar | Kırpılan |")
    add("|---|---|---|---|---|---|---|---|")

    for r in results:
        if "error" in r:
            add(f"| `{r['alias']}` | HATA | {r['error'][:60]} | | | | | |")
            continue
        runs = r["runs"]
        n = len(runs)
        etiket = " (mevcut)" if r["alias"] == MODEL_NAME else ""
        if r.get("no_think"):
            etiket += " `/no_think`"
        add(
            f"| `{r['alias']}`{etiket} "
            f"| {r['load_seconds']:.0f} sn "
            f"| {sum(x['seconds'] for x in runs) / n:.1f} sn "
            f"| {sum(x['ttft'] or 0 for x in runs) / n:.1f} sn "
            f"| {sum(x['chars'] for x in runs) / n:.0f} kr "
            f"| {sum(x['distinct_3'] for x in runs) / n:.3f} "
            f"| {max(x['max_repeat'] for x in runs)} "
            f"| {sum(1 for x in runs if x['truncated'])}/{n} |"
        )

    add("\n`distinct-3` = benzersiz 3-gram / toplam 3-gram. 1.0'a yakın = tekrar yok.")
    add("`Kırpılan` = `RepetitionGuard`'ın döngü tespit edip üretimi kestiği cevap sayısı.\n")

    # ── Soru soru cevaplar ───────────────────────────────────────
    add("## Cevaplar\n")
    add("> Türkçe kalitesine insan karar vermeli — otomatik ölçüt yok. "
        "Bozuk terim çevirisi, uydurma kelime ve anlam kaymasına bakın.\n")

    for i, prompt in enumerate(prompts):
        add(f"### {i + 1}. {prompt['question']}\n")
        kaynaklar = ", ".join(
            f"`{s['source']}/{s['id']}` ({s['score']})" for s in prompt["sources"]
        )
        add(f"*Kaynaklar: {kaynaklar}*\n")

        for r in results:
            if "error" in r:
                continue
            run = r["runs"][i]
            add(f"**`{r['alias']}`** — {run['seconds']:.1f} sn, {run['chars']} karakter"
                + (" · **kırpıldı**" if run["truncated"] else ""))
            add(f"\n> {run['answer'].replace(chr(10), chr(10) + '> ')}\n")

    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text("\n".join(lines), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", nargs="+", default=DEFAULT_MODELS)
    ap.add_argument("--out", default="docs/model-comparison.md")
    # İç kullanım: alt süreç modu
    ap.add_argument("--worker")
    ap.add_argument("--prompts")
    ap.add_argument("--worker-out")
    args = ap.parse_args()

    if args.worker:
        return run_worker(args.worker, args.prompts, args.worker_out)

    manager = get_manager()
    available, missing = [], []
    for alias in args.models:
        (available if model_available(manager, alias) else missing).append(alias)

    if missing:
        print(f"Diskte olmayan modeller atlanıyor: {', '.join(missing)}")
        print(f"İndirmek için: python scripts/download_models.py {' '.join(missing)}\n")
    if not available:
        print("Ölçülecek model yok.", file=sys.stderr)
        return 1

    print("Retrieval yapılıyor (bir kez, tüm modeller için ortak)...")
    prompts = build_prompts()
    if not prompts:
        print("Hiçbir soru eşiği geçemedi.", file=sys.stderr)
        return 1
    print(f"{len(prompts)} soru hazır.\n")

    work_dir = ROOT / ".eval-tmp"
    work_dir.mkdir(exist_ok=True)
    prompts_path = work_dir / "prompts.json"
    prompts_path.write_text(json.dumps(prompts, ensure_ascii=False), encoding="utf-8")

    started = time.time()
    results = []
    for alias in available:
        print(f"=== {alias} ===", flush=True)
        out_path = work_dir / f"{alias}.json"
        # Ayrı süreç: model belleği çıkışta kesin olarak geri verilir.
        subprocess.run(
            [sys.executable, __file__, "--worker", alias,
             "--prompts", str(prompts_path), "--worker-out", str(out_path)],
            check=False,
        )
        if out_path.exists():
            results.append(json.loads(out_path.read_text(encoding="utf-8")))
        else:
            results.append({"alias": alias, "error": "alt süreç çıktı üretmedi"})

    write_report(prompts, results, args.out, time.time() - started)
    print(f"\nRapor: {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
