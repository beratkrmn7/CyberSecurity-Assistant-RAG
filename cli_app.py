"""Terminal arayüzü.

**Varsayılan mod çalışan FastAPI sunucusuna bağlanır** ve kendi model kopyasını
yüklemez. Sebep ölçümle bulundu: `cli_app.py` ile `uvicorn server:app` ayrı
süreçlerdir ve her biri qwen3-4b'nin kendi kopyasını yüklüyordu. İkisi aynı anda
üretim yaparken cevap süresi 31 saniyeden 78 saniyeye çıkıyordu — iki süreç aynı
CPU, bellek bant genişliği ve 15.7 GB RAM için yarışıyor
(bkz. `docs/performance-investigation.md`).

    python cli_app.py              # sunucuyu kullanır (önerilen)
    python cli_app.py --direct     # kendi modelini yükler (yalnızca hata ayıklama)

Doğrudan mod silinmedi çünkü sunucusuz hata ayıklamak için gerçekten gerekli;
ama artık açıkça istenmesi ve uyarı basması gerekiyor.
"""

from __future__ import annotations

import argparse
import codecs
import json
import os
import sys
import uuid
from typing import Iterable, Iterator, Optional

import requests

DEFAULT_SERVER_URL = os.getenv("RAG_SERVER_URL", "http://127.0.0.1:8000")

DIRECT_MODE_WARNING = (
    "UYARI: Doğrudan mod ayrı bir yerel model kopyası yükler.\n"
    "       Performans ölçümü sırasında web sunucusuyla birlikte çalıştırma."
)


# ── SSE çözümleme ────────────────────────────────────────────────
class SSEDecoder:
    """Server-Sent Events akışını olay sözlüklerine çevirir.

    Ayrı bir sınıf çünkü ağdan gelen parçalar olay sınırlarıyla hizalı değil:
    tek bir `data:` satırı iki TCP parçasına bölünebilir, ya da tek parçada üç
    olay birden gelebilir. Tampon burada tutulur; böylece çağıran tarafın parça
    boyutunu hiç düşünmesi gerekmez ve davranış testle sabitlenebilir.

    Çok baytlı UTF-8 karakterler de parçalar arasında bölünebildiği için artımlı
    bir UTF-8 çözücü kullanılıyor — `bytes.decode()` yarım karakterde patlardı.
    """

    def __init__(self) -> None:
        self._buffer = ""
        self._utf8 = codecs.getincrementaldecoder("utf-8")()

    def feed(self, chunk: bytes) -> Iterator[dict]:
        """Yeni baytları yutar ve tamamlanan olayları döndürür."""
        self._buffer += self._utf8.decode(chunk)

        while "\n\n" in self._buffer:
            raw, self._buffer = self._buffer.split("\n\n", 1)
            event = self._parse(raw)
            if event is not None:
                yield event

    @staticmethod
    def _parse(raw: str) -> Optional[dict]:
        """Bir SSE bloğundaki `data:` satırını JSON'a çevirir.

        Bozuk bir blok tüm oturumu düşürmemeli: çözülemezse atlanır.
        """
        for line in raw.split("\n"):
            if not line.startswith("data:"):
                continue
            payload = line[len("data:") :].strip()
            if not payload:
                continue
            try:
                return json.loads(payload)
            except json.JSONDecodeError:
                return None
        return None


def build_ask_payload(
    question: str,
    session_id: str,
    history: Optional[list] = None,
    severities: Optional[list] = None,
    sources: Optional[list] = None,
) -> dict:
    """`/api/ask` gövdesini üretir.

    Web arayüzüyle **aynı** alanları gönderir; yoksa aynı soruya iki arayüzde
    farklı cevap gelirdi (takip soruları geçmişe bakıyor).
    """
    return {
        "question": question,
        "session_id": session_id,
        "history": [
            {"role": m["role"], "content": m["content"]} for m in (history or [])
        ],
        "severities": severities or [],
        "sources": sources or [],
    }


# ── Biçimlendirme ────────────────────────────────────────────────
PHASE_LABELS = {
    "loading_models": "Modeller yükleniyor…",
    "retrieving": "Kayıtlar aranıyor…",
    "queued": "Üretim sırası bekleniyor…",
    "generating": "Cevap üretiliyor…",
}


def format_metrics(metrics: dict) -> str:
    """Sunucudan gelen süreleri tek satırlık özete çevirir."""
    parts = []
    if metrics.get("model_was_loaded_for_request"):
        parts.append(f"model yükleme {(metrics.get('model_load_ms') or 0) / 1000:.1f} sn")
    parts.append(f"retrieval {(metrics.get('retrieval_ms') or 0) / 1000:.1f} sn")
    parts.append(f"sıra {(metrics.get('queue_wait_ms') or 0) / 1000:.1f} sn")
    if metrics.get("first_token_ms") is not None:
        parts.append(f"ilk token {metrics['first_token_ms'] / 1000:.1f} sn")
    parts.append(f"toplam {(metrics.get('total_ms') or 0) / 1000:.1f} sn")
    parts.append(f"pid {metrics.get('process_id', '?')}")
    return " · ".join(parts)


def render_sources(sources: Iterable[dict]) -> list:
    """Kaynak listesini yazdırılabilir satırlara çevirir."""
    lines = []
    for src in sources:
        severity = src.get("severity") or "-"
        lines.append(
            f"  - {src['source']} | {src['id']} | {severity} | skor: {src['score']}"
        )
    return lines


# ── API modu ─────────────────────────────────────────────────────
class ApiClient:
    """Çalışan FastAPI sunucusuna konuşan ince istemci."""

    def __init__(self, base_url: str, timeout: float = 600.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def runtime(self) -> dict:
        response = requests.get(f"{self.base_url}/api/runtime", timeout=15)
        response.raise_for_status()
        return response.json()

    def score(self, question: str) -> dict:
        response = requests.post(
            f"{self.base_url}/api/score", json={"question": question}, timeout=120
        )
        if response.status_code >= 400:
            raise RuntimeError(_server_error(response))
        return response.json()

    def ask(self, payload: dict) -> Iterator[dict]:
        """Soruyu gönderir ve SSE olaylarını geldikçe döndürür."""
        with requests.post(
            f"{self.base_url}/api/ask",
            json=payload,
            stream=True,
            timeout=self.timeout,
        ) as response:
            if response.status_code >= 400:
                raise RuntimeError(_server_error(response))

            decoder = SSEDecoder()
            # chunk_size=None: kütüphane tamponlamasın, sunucudan ne geldiyse onu
            # ver. Yoksa token'lar bloklar halinde birikir; hem akış hissi hem
            # ilk token ölçümü bozulur.
            for chunk in response.iter_content(chunk_size=None):
                if not chunk:
                    continue
                yield from decoder.feed(chunk)


def _server_error(response) -> str:
    """Sunucu hatasını okunur bir mesaja çevirir."""
    try:
        detail = response.json().get("detail")
    except ValueError:
        detail = None
    return f"Sunucu {response.status_code} döndürdü" + (f": {detail}" if detail else "")


def _print_unreachable(base_url: str) -> None:
    print(
        f"\nHATA: {base_url} adresine ulaşılamadı.\n\n"
        "Sunucuyu başlat:\n"
        "    python scripts/run_app.py\n"
        "veya:\n"
        "    uvicorn server:app --host 127.0.0.1 --port 8000\n\n"
        "Sunucu olmadan çalışmak istersen (ayrı bir model kopyası yükler):\n"
        "    python cli_app.py --direct\n",
        file=sys.stderr,
    )


def _show_api_scores(client: ApiClient, query: str) -> None:
    """`/skor` komutu — LLM çağrılmadan retrieval skorlarını gösterir."""
    if not query:
        print("  kullanım: /skor <soru>")
        return

    data = client.score(query)
    if not data["results"]:
        print("  (veritabanı boş)")
        return

    print(f"  eşik = {data['min_score']:.2f}")
    for row in data["results"]:
        mark = "GECER" if row["passes"] else "eler "
        severity = row["severity"] or "-"
        print(
            f"  [{mark}] {row['score']:.3f} | {row['source']} | {row['id']} | {severity}"
        )


def _consume_answer(client: ApiClient, payload: dict) -> dict:
    """Bir soruyu akıtır ve ekrana yazar; toplanan sonucu döndürür."""
    answer_parts = []
    sources = []
    metrics = None
    final_answer = None
    streaming = False
    phase_shown = None
    failed = False

    for event in client.ask(payload):
        kind = event.get("type")

        if kind == "status":
            label = PHASE_LABELS.get(event.get("phase"))
            if label and label != phase_shown and not streaming:
                phase_shown = label
                print(f"  [{label}]", flush=True)

        elif kind == "sources":
            sources = event.get("sources") or []

        elif kind == "token":
            if not streaming:
                streaming = True
                print("\nCevap:")
            answer_parts.append(event["text"])
            print(event["text"], end="", flush=True)

        elif kind == "done":
            final_answer = event.get("answer")
            if not streaming:
                print("\nCevap:")
                print(final_answer)
            else:
                print()

        elif kind == "metrics":
            metrics = event

        elif kind == "error":
            failed = True
            print(f"\nHATA: {event.get('message')}", file=sys.stderr)

    return {
        # Başarısız bir istek cevap sayılmaz: geçmişe yazılmamalı ve kaynak
        # gösterilmemeli. Kısmi token akmış olabilir ama o bir cevap değil.
        "answer": (
            ""
            if failed
            else (final_answer if final_answer is not None else "".join(answer_parts))
        ),
        "sources": [] if failed else sources,
        "metrics": metrics,
        "failed": failed,
    }


def run_api_mode(server_url: str) -> int:
    """Sunucuya bağlanan varsayılan mod."""
    client = ApiClient(server_url)

    try:
        status = client.runtime()
    except requests.RequestException:
        _print_unreachable(server_url)
        return 1

    print("Siber Güvenlik RAG Asistanı (CLI — sunucu modu)")
    print(
        f"Sunucu: {server_url}  ·  pid {status.get('process_id')}  ·  "
        f"model {status.get('chat_model')}  ·  durum {status.get('model_state')}"
    )
    if status.get("model_state") == "loading":
        print("Modeller arka planda yükleniyor; ilk soru hazır olana kadar bekler.")
    print("Çıkmak için 'q' yaz. Yalnızca retrieval skorları için: /skor <soru>\n")

    session_id = uuid.uuid4().hex
    history = []

    while True:
        try:
            question = input("Soru: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break

        if question.lower() == "q":
            break
        if not question:
            continue

        try:
            if question.startswith("/skor"):
                _show_api_scores(client, question[len("/skor") :].strip())
                print()
                continue

            result = _consume_answer(
                client, build_ask_payload(question, session_id, history)
            )
        except KeyboardInterrupt:
            # Akışı tüketmeyi bırakıyoruz. Sunucudaki üretim çağrısı Foundry
            # Local SDK'sı gerçek iptali desteklemediği için arka planda
            # tamamlanabilir; kilit tamamlandığında bırakılır
            # (bkz. README "Bilinen sınırlamalar").
            print("\n(Üretim durduruldu.)\n")
            continue
        except requests.RequestException:
            _print_unreachable(server_url)
            return 1
        except RuntimeError as e:
            print(f"\nHATA: {e}\n", file=sys.stderr)
            continue

        if result["sources"]:
            print("\nKaynaklar:")
            for line in render_sources(result["sources"]):
                print(line)

        if result["metrics"]:
            print(f"\n[{format_metrics(result['metrics'])}]")

        if result["answer"]:
            history.append({"role": "user", "content": question})
            history.append({"role": "assistant", "content": result["answer"]})
        print()

    return 0


# ── Doğrudan (direct) mod ────────────────────────────────────────
def _direct_scores(query, get_top_chunks, min_score) -> None:
    if not query:
        print("  kullanım: /skor <soru>")
        return
    chunks = get_top_chunks(query, top_k=5)
    if not chunks:
        print("  (veritabanı boş)")
        return
    print(f"  eşik = {min_score:.2f}")
    for score, source, source_id, severity, _ in chunks:
        mark = "GECER" if score >= min_score else "eler "
        print(f"  [{mark}] {score:.3f} | {source} | {source_id} | {severity or '-'}")


def run_direct_mode() -> int:
    """Kendi model kopyasını yükleyen hata ayıklama modu.

    `rag_core` bilinçli olarak **fonksiyon içinde** import ediliyor: varsayılan
    modda Foundry Local SDK'sının hiç yüklenmemesi gerekiyor, yoksa "CLI ikinci
    bir model kopyası açmıyor" garantisi yalnızca sözde kalırdı.
    """
    import time

    from src.rag_core import (
        MIN_SCORE,
        GenerationFailedError,
        ModelNotReadyError,
        _describe_error,
        get_top_chunks,
        prepare_query,
        stream_completion,
    )

    print(DIRECT_MODE_WARNING)
    print("\nSiber Güvenlik RAG Asistanı (CLI — doğrudan mod)")
    print(f"Süreç: pid {os.getpid()}")
    print("Çıkmak için 'q' yaz. Yalnızca retrieval skorları için: /skor <soru>\n")

    history = []
    last_chunks = None

    while True:
        try:
            query = input("Soru: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break

        if query.lower() == "q":
            break
        if not query:
            continue

        prepared = None
        try:
            if query.startswith("/skor"):
                _direct_scores(query[len("/skor") :].strip(), get_top_chunks, MIN_SCORE)
                print()
                continue

            # Hazırlık (ilk soruda model yükleme + her soruda retrieval) üretimden
            # ayrı ölçülüyor; yoksa "ilk token" süresi model yüklemeyle karışır.
            started = time.perf_counter()
            prepared = prepare_query(
                query, chat_history=history, previous_chunks=last_chunks
            )
            prep_elapsed = time.perf_counter() - started

            print("\nCevap:")
            if prepared["ready"]:
                last_chunks = prepared["chunks"]
                gen_started = time.perf_counter()
                first_token_at = None
                answer_parts = []
                for delta in stream_completion(prepared["messages"]):
                    if first_token_at is None:
                        first_token_at = time.perf_counter() - gen_started
                    answer_parts.append(delta)
                    print(delta, end="", flush=True)
                print()
                history.append({"role": "user", "content": query})
                history.append({"role": "assistant", "content": "".join(answer_parts)})
                parts = [f"hazırlık: {prep_elapsed:.1f}s"]
                if first_token_at is not None:
                    parts.append(f"ilk token: {first_token_at:.1f}s")
                parts.append(f"toplam: {time.perf_counter() - started:.1f}s")
                parts.append(f"pid: {os.getpid()}")
                print(f"\n[{' | '.join(parts)}]")
            else:
                print(prepared["answer"])
        except GenerationFailedError as e:
            # Yerel bir terminaldeyiz: ayrıntılı mesaj burada faydalı ve
            # kullanıcının kendi makinesinde kalıyor. Sunucu aynı hatada
            # istemciye sabit bir metin gönderir (yol sızdırmamak için).
            print(f"\n{_describe_error(e.original)}\n", file=sys.stderr)
            prepared = None
            continue
        except ModelNotReadyError as e:
            print(f"\nHATA: {e}\n", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            print("\n(Üretim durduruldu.)\n")
            continue

        if prepared and prepared["sources"]:
            print("\nKaynaklar:")
            for line in render_sources(prepared["sources"]):
                print(line)
        print()

    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Siber Güvenlik RAG Asistanı — terminal arayüzü."
    )
    parser.add_argument(
        "--direct",
        action="store_true",
        help="Sunucuya bağlanmak yerine bu süreçte ayrı bir model kopyası yükler "
        "(yalnızca hata ayıklama; performans ölçümü sırasında kullanma).",
    )
    parser.add_argument(
        "--server-url",
        default=DEFAULT_SERVER_URL,
        help=f"FastAPI sunucusunun adresi (varsayılan: {DEFAULT_SERVER_URL}, "
        "ortam değişkeni: RAG_SERVER_URL).",
    )
    return parser


def main(argv: Optional[list] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.direct:
        return run_direct_mode()
    return run_api_mode(args.server_url)


if __name__ == "__main__":
    sys.exit(main())
