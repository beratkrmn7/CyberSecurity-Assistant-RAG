"""Çalışan FastAPI sunucusuna karşı gecikme ölçümü.

Neden doğrudan modeli değil de **API'yi** ölçüyor: kullanıcının şikâyet ettiği
şey tarayıcıda geçen süreydi ve sorunun taşıma katmanında mı yoksa üretimde mi
olduğu ancak uçtan uca ölçülünce ayrışıyor. Betik her istekte iki süreyi birden
kaydeder:

  * sunucunun kendi ölçtüğü `total_ms` (retrieval + sıra + üretim),
  * istemcinin gördüğü duvar süresi.

Aradaki fark **taşıma yükü**dür (HTTP + SSE + JSON). Küçükse gecikme
üretimdendir ve arayüzü kurcalamak zaman kaybı olur.

    python scripts/run_app.py --no-preload       # 1. terminal (soğuk ölçüm için)
    python scripts/benchmark_latency.py --cold   # 2. terminal

Mutlak süreler donanıma bağlı olduğu için betik bir "şu kadar saniyenin altında
kal" testi **değildir**; yapısal özellikleri doğrular (ısınmış istekte model
yeniden yüklenmemeli, eşzamanlı istekler sıraya girmeli, tek pid kullanılmalı).
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import requests  # noqa: E402

# SSE çözümlemesi ve istek gövdesi CLI ile ortak: iki ayrı çözümleyici tutmak,
# ikisinin zamanla sessizce ayrışması demek olurdu.
from cli_app import ApiClient, build_ask_payload  # noqa: E402

OUTPUT_DIR = ROOT / "docs" / "benchmarks"

# Ölçüm senaryoları: (etiket, soru, önceki turun bağlamını kullansın mı).
#
# Reddedilen senaryolar bilinçli olarak **temiz bir oturumda** koşar. "cevap ver"
# gibi içeriksiz bir sorgu, önceki turun kayıtları varken meşru bir takip
# sorusudur ve tasarım gereği cevaplanır (bkz. README > içerik kapısı). Aynı
# oturumda ölçülürse red yolu hiç ölçülmemiş olur — ilk koşumda tam olarak bu
# oldu ve "reddedilen sorular üretim yapmadı" kontrolü haklı olarak kaldı.
SCENARIOS = [
    ("warm-1", "Lazarus grubu hangi teknikleri kullanıyor?", False),
    ("warm-2", "Apache'yi etkileyen kritik zafiyetler neler?", False),
    ("repeat", "Lazarus grubu hangi teknikleri kullanıyor?", False),
    ("follow-up", "bu teknikleri nasıl kullanırlar", True),
    ("rejected-out-of-domain", "mercimek çorbası nasıl yapılır", False),
    ("rejected-contentless", "cevap ver", False),
]

# Bağlam taşımaması gereken senaryolar: kendi oturum kimliklerini alırlar.
CLEAN_SESSION_LABELS = {"rejected-out-of-domain", "rejected-contentless"}

COLD_QUESTION = "Lazarus grubu hangi teknikleri kullanıyor?"


def run_case(client: ApiClient, label: str, question: str, session_id: str, history):
    """Tek bir soruyu ölçer ve (satır, cevap) döndürür."""
    started = time.perf_counter()
    metrics = None
    answer_parts = []
    final_answer = None
    sources = []
    refused = False
    http_status = 200

    try:
        for event in client.ask(build_ask_payload(question, session_id, history)):
            kind = event.get("type")
            if kind == "token":
                answer_parts.append(event["text"])
            elif kind == "sources":
                sources = event.get("sources") or []
            elif kind == "done":
                final_answer = event.get("answer") or ""
                refused = not event.get("generated", False)
            elif kind == "metrics":
                metrics = event
            elif kind == "error":
                refused = True
    except RuntimeError as e:
        # Sunucu 4xx/5xx döndürdü; ölçüm satırı yine yazılsın.
        http_status = 500
        final_answer = str(e)

    client_total_ms = round((time.perf_counter() - started) * 1000, 1)
    metrics = metrics or {}
    answer = final_answer if final_answer is not None else "".join(answer_parts)
    server_total = metrics.get("total_ms")

    row = {
        "label": label,
        "question": question,
        "request_id": metrics.get("request_id"),
        "http_status": http_status,
        "generated": bool(metrics.get("generated")),
        "generation_failed": bool(metrics.get("generation_failed")),
        "refused": refused,
        # `triggered` ile `waited` ayrı: arka plan ısınması sürerken gelen bir
        # istek bekler ama yüklemeyi başlatmaz. Eski alan geriye dönük
        # uyumluluk için kaydediliyor (anlamı `waited` ile aynı).
        "triggered_model_load": metrics.get("triggered_model_load"),
        "waited_for_model_load": metrics.get("waited_for_model_load"),
        "model_was_loaded_for_request": metrics.get("model_was_loaded_for_request"),
        "model_load_ms": metrics.get("model_load_ms"),
        "retrieval_ms": metrics.get("retrieval_ms"),
        "queue_wait_ms": metrics.get("queue_wait_ms"),
        "first_token_ms": metrics.get("first_token_ms"),
        "request_to_first_token_ms": metrics.get("request_to_first_token_ms"),
        "generation_ms": metrics.get("generation_ms"),
        "total_ms": server_total,
        "client_total_ms": client_total_ms,
        # Taşıma yükü: istemcinin gördüğü süre eksi sunucunun ölçtüğü süre.
        "transport_overhead_ms": (
            round(client_total_ms - server_total, 1)
            if server_total is not None
            else None
        ),
        "source_count": metrics.get("source_count", len(sources)),
        "process_id": metrics.get("process_id"),
        # Cevabın kendisi kaydedilmiyor; bu bir ölçüm raporu, veri dökümü değil.
        "answer_chars": len(answer or ""),
    }
    return row, answer


def wait_until_ready(client: ApiClient, timeout: float = 900.0):
    """Sunucu ısınana kadar bekler. Durum sorgusu model yüklemez."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = client.runtime()
        if status["model_state"] in ("ready", "error"):
            return status
        time.sleep(2)
    raise TimeoutError("Modeller zaman aşımı içinde hazır olmadı.")


def run_concurrency_probe(client: ApiClient):
    """İki isteği aynı anda gönderip sıraya girip girmediğine bakar.

    Beklenen: biri hemen üretime başlar, diğeri `queue_wait_ms > 0` raporlar.
    Bu, üretimin gerçekten seri hale getirildiğinin kanıtıdır.
    """
    results = {}

    def worker(name, question):
        row, _ = run_case(client, name, question, f"bench-conc-{name}", [])
        results[name] = row

    threads = [
        threading.Thread(target=worker, args=("concurrent-a", SCENARIOS[0][1])),
        threading.Thread(target=worker, args=("concurrent-b", SCENARIOS[1][1])),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    return [results[k] for k in ("concurrent-a", "concurrent-b") if k in results]


def check_structure(rows, runtime_before, runtime_after):
    """Donanımdan bağımsız yapısal kontroller.

    Mutlak süre eşiği bilinçli olarak yok: aynı kod farklı makinede farklı
    saniyeler üretir, ama "ısınmış istek modeli yeniden yüklememeli" her yerde
    doğru olmalı.
    """
    checks = []

    def check(name, ok, detail=""):
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    warm = [r for r in rows if r["label"].startswith(("warm", "repeat", "follow"))]
    check(
        "ısınmış istekler modeli yeniden yüklemedi",
        all(r.get("waited_for_model_load") is False for r in warm),
        f"{len(warm)} ısınmış istek",
    )
    check(
        "hiçbir istek üretim hatası vermedi",
        not any(r.get("generation_failed") for r in rows),
        ", ".join(r["label"] for r in rows if r.get("generation_failed")) or "-",
    )

    pids = {r["process_id"] for r in rows if r["process_id"]}
    check(
        "tüm istekler tek sunucu sürecinde işlendi",
        len(pids) == 1,
        f"pid: {sorted(pids)}",
    )

    check(
        "model süreç başına yalnızca bir kez yüklendi",
        (runtime_after.get("model_load_count") or 0) <= 1,
        f"model_load_count={runtime_after.get('model_load_count')}",
    )

    generated = [r for r in rows if r["generated"] and r["total_ms"]]
    if generated:
        ratios = [
            (r["transport_overhead_ms"] or 0) / r["total_ms"]
            for r in generated
            if r["total_ms"]
        ]
        worst_ratio = max(ratios)
        worst_ms = max((r["transport_overhead_ms"] or 0) for r in generated)
        check(
            "taşıma yükü üretimin yanında küçük (<%5)",
            worst_ratio < 0.05,
            f"en kötü oran %{worst_ratio * 100:.2f}, en kötü fark {worst_ms:.0f} ms",
        )

    concurrent = [r for r in rows if r["label"].startswith("concurrent")]
    if len(concurrent) == 2:
        waited = max((r["queue_wait_ms"] or 0) for r in concurrent)
        check(
            "eşzamanlı iki istekten biri sıraya girdi (üretim seri)",
            waited > 0,
            f"en uzun sıra beklemesi {waited:.0f} ms",
        )

    refused = [r for r in rows if r["label"].startswith("rejected")]
    check(
        "reddedilen sorular üretim yapmadı",
        all(not r["generated"] for r in refused),
        f"{len(refused)} reddedilen soru",
    )
    check(
        "reddedilen sorular da metrik yayınladı",
        all(r["request_id"] for r in refused),
        "",
    )
    check(
        "başlangıç ve bitiş durumu raporlanabildi",
        bool(runtime_before.get("model_state")) and bool(runtime_after.get("model_state")),
        f"{runtime_before.get('model_state')} -> {runtime_after.get('model_state')}",
    )
    return checks


def to_markdown(report) -> str:
    lines = [
        "# Gecikme ölçümü",
        "",
        f"- Tarih: {report['generated_at']}",
        f"- Sunucu: {report['server_url']} (pid {report['server_pid']})",
        f"- Sohbet modeli: `{report['chat_model']}` · Embedding: `{report['embed_model']}`",
        f"- Ön yükleme: {report['preload_enabled']}",
        f"- Soğuk ölçüm: {'evet' if report['cold_included'] else 'hayır'}",
        "",
        "Tüm süreler milisaniye. `ilk token` **üretim kilidi alındıktan** sonra geçen",
        "süredir; sıra ve retrieval dahil uçtan uca bekleme için `istek→ilk token`",
        "sütununa bakılmalı.",
        "",
        "| Senaryo | Üretildi | model yükleme | retrieval | sıra | ilk token | "
        "istek→ilk token | üretim | toplam (sunucu) | toplam (istemci) | taşıma | kaynak |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]

    def cell(value):
        return "-" if value is None else f"{value:.0f}"

    for row in report["rows"]:
        lines.append(
            "| {label} | {gen} | {load} | {retr} | {queue} | {first} | {rtft} | "
            "{genms} | {total} | {client} | {over} | {src} |".format(
                label=row["label"],
                gen="evet" if row["generated"] else "hayır",
                load=cell(row["model_load_ms"]),
                retr=cell(row["retrieval_ms"]),
                queue=cell(row["queue_wait_ms"]),
                first=cell(row["first_token_ms"]),
                rtft=cell(row["request_to_first_token_ms"]),
                genms=cell(row["generation_ms"]),
                total=cell(row["total_ms"]),
                client=cell(row["client_total_ms"]),
                over=cell(row["transport_overhead_ms"]),
                src=row["source_count"],
            )
        )

    lines += ["", "## Yapısal kontroller", ""]
    for check in report["checks"]:
        mark = "GECTI" if check["ok"] else "KALDI"
        detail = f" — {check['detail']}" if check["detail"] else ""
        lines.append(f"- **{mark}** {check['check']}{detail}")

    if report.get("summary"):
        lines += ["", "## Özet", ""]
        for key, value in report["summary"].items():
            lines.append(f"- {key}: {value}")

    lines += [
        "",
        "Mutlak süreler donanıma bağlıdır ve bir kabul ölçütü değildir; bu rapor",
        "yapısal özellikleri doğrular.",
        "",
    ]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Çalışan FastAPI sunucusuna karşı gecikme ölçümü."
    )
    parser.add_argument("--server-url", default="http://127.0.0.1:8000")
    parser.add_argument(
        "--cold",
        action="store_true",
        help="İlk isteği modeller yüklenmeden gönderir (sunucu --no-preload ile "
        "yeni başlatılmış olmalı).",
    )
    parser.add_argument(
        "--no-concurrency",
        action="store_true",
        help="Eşzamanlılık (sıraya girme) ölçümünü atlar.",
    )
    parser.add_argument(
        "--out-dir",
        default=str(OUTPUT_DIR),
        help="Rapor dizini (varsayılan: docs/benchmarks).",
    )
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    client = ApiClient(args.server_url)

    try:
        runtime_before = client.runtime()
    except requests.RequestException:
        print(
            f"HATA: {args.server_url} adresine ulasilamadi.\n"
            "Sunucuyu baslat: python scripts/run_app.py",
            file=sys.stderr,
        )
        return 1

    print(
        f"Sunucu pid {runtime_before['process_id']} - durum {runtime_before['model_state']}"
    )
    rows = []

    if args.cold:
        if runtime_before["model_state"] == "ready":
            print(
                "UYARI: --cold istendi ama modeller zaten yuklu. Soguk olcum icin "
                "sunucuyu 'python scripts/run_app.py --no-preload' ile yeniden baslat.",
                file=sys.stderr,
            )
        else:
            print("[cold] model yuklemesi bu istekte bekleniyor...")
            row, _ = run_case(client, "cold", COLD_QUESTION, "bench-cold", [])
            rows.append(row)
            print(f"  toplam {row['total_ms'] or 0:.0f} ms")

    print("Modellerin hazir olmasi bekleniyor...")
    ready = wait_until_ready(client)
    if ready["model_state"] == "error":
        print(f"HATA: modeller yuklenemedi: {ready.get('error')}", file=sys.stderr)
        return 1

    history = []
    session_id = "bench-warm"
    for label, question, is_follow_up in SCENARIOS:
        print(f"[{label}]")
        row, answer = run_case(
            client,
            label,
            question,
            f"bench-{label}" if label in CLEAN_SESSION_LABELS else session_id,
            history if is_follow_up else [],
        )
        rows.append(row)
        print(
            f"  ilk token {row['first_token_ms'] or 0:.0f} ms - "
            f"toplam {row['total_ms'] or 0:.0f} ms - "
            f"{'uretildi' if row['generated'] else 'reddedildi'}"
        )
        # Takip sorusunun anlamlı olması için geçmiş bir önceki turdan gelmeli.
        if label == "warm-1" and answer:
            history = [
                {"role": "user", "content": question},
                {"role": "assistant", "content": answer},
            ]

    if not args.no_concurrency:
        print("[concurrent] iki istek ayni anda gonderiliyor...")
        rows.extend(run_concurrency_probe(client))

    runtime_after = client.runtime()
    checks = check_structure(rows, runtime_before, runtime_after)

    generated_rows = [r for r in rows if r["generated"] and r["first_token_ms"]]
    summary = {}
    if generated_rows:
        summary["üretilen istek sayısı"] = len(generated_rows)
        summary["ortanca ilk token"] = (
            f"{statistics.median(r['first_token_ms'] for r in generated_rows) / 1000:.1f} sn"
        )
        summary["ortanca toplam"] = (
            f"{statistics.median(r['total_ms'] for r in generated_rows) / 1000:.1f} sn"
        )
    summary["model yükleme sayısı (süreç)"] = runtime_after.get("model_load_count")

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "server_url": args.server_url,
        "server_pid": runtime_after.get("process_id"),
        "chat_model": runtime_after.get("chat_model"),
        "embed_model": runtime_after.get("embedding_model"),
        "preload_enabled": runtime_after.get("preload_enabled"),
        "cold_included": bool(args.cold),
        "runtime_before": runtime_before,
        "runtime_after": runtime_after,
        "rows": rows,
        "checks": checks,
        "summary": summary,
    }

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    json_path = out_dir / f"latency-{stamp}.json"
    md_path = out_dir / f"latency-{stamp}.md"

    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    md_path.write_text(to_markdown(report), encoding="utf-8")

    print(f"\nRapor: {md_path}")
    print(f"       {json_path}\n")
    for check in checks:
        print(f"  [{'GECTI' if check['ok'] else 'KALDI'}] {check['check']}")

    # Yapısal kontrol başarısızsa çıkış kodu 1 — mutlak süre yüzünden değil.
    return 0 if all(c["ok"] for c in checks) else 1


if __name__ == "__main__":
    sys.exit(main())
