"""FastAPI sunucusu: RAG çekirdeğini HTTP + SSE üzerinden web arayüzüne açar.

`src/rag_core.py` bilinçli olarak arayüzden bağımsız yazıldığı için bu katman
ince kalır. Buradaki tek sorumluluklar:

  1. HTTP taşıması ve statik dosya sunumu,
  2. token akışını Server-Sent Events'e çevirmek,
  3. oturum başına `previous_chunks` durumunu tutmak (takip soruları için).

Retrieval ve üretim mantığı burada **tekrarlanmaz**; hepsi rag_core'da kalır.
Aynı çekirdeği `cli_app.py` de kullanmaya devam eder.

Uç noktalar blocking (`def`, `async def` değil) tanımlanır: Foundry Local SDK
çağrıları senkron ve uzun sürer, bu yüzden FastAPI'nin bunları thread havuzunda
çalıştırmasını istiyoruz. `async def` içinde çalışsalardı event loop'u kilitler,
tek bir soru tüm sunucuyu dondururdu.
"""

import json
import os
import re
import sqlite3

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from src.rag_core import (
    DB_PATH,
    MIN_SCORE,
    MODEL_NAME,
    EMBED_MODEL,
    TOP_K,
    ModelNotReadyError,
    get_available_severities,
    get_available_sources,
    get_top_chunks,
    ingest_single_pdf,
    prepare_query,
    stream_completion,
)

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
REPORTS_DIR = os.path.join("data", "reports")

app = FastAPI(title="Siber Güvenlik RAG Asistanı")
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


# ── Oturum durumu ────────────────────────────────────────────────
# Takip sorularında ("bunları detaylandır") önceki turun chunk'larına dönmek
# gerekiyor. Chunk'lar metin içerdiği için istemciye gönderip geri almak hem
# pahalı hem gereksiz; sunucuda oturum kimliğine göre tutuyoruz. Uygulama tek
# kullanıcılık ve yerel olduğu için basit bir sözlük yeterli.
_last_chunks = {}
_MAX_SESSIONS = 32


def _remember_chunks(session_id, chunks):
    if not session_id:
        return
    # Sınırsız büyümeyi engelle: en eski kayıtları at (Python 3.7+ dict sıralı).
    while len(_last_chunks) >= _MAX_SESSIONS and session_id not in _last_chunks:
        _last_chunks.pop(next(iter(_last_chunks)))
    _last_chunks[session_id] = chunks


# ── Yardımcılar ──────────────────────────────────────────────────
def _sse(payload):
    """Bir sözlüğü Server-Sent Events satırına çevirir."""
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _chunk_count():
    """Veritabanındaki chunk sayısı. Veritabanı yoksa 0 döner."""
    try:
        conn = sqlite3.connect(DB_PATH)
        try:
            return conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error:
        return 0


def _safe_pdf_name(name):
    """Yüklenen dosya adını dizin geçişine karşı güvenli hale getirir.

    `os.path.basename` tek başına yetmiyor: Windows'ta ters bölü ayırıcıdır ama
    POSIX'te normal bir karakterdir, dolayısıyla "..\\..\\evil.pdf" gibi bir ad
    platforma göre farklı davranır. Bu yüzden ayırıcıları elle temizliyoruz.
    """
    name = os.path.basename(name.replace("\\", "/").split("/")[-1])
    name = re.sub(r"[^\w.\- ()]+", "_", name).strip()
    if not name.lower().endswith(".pdf"):
        raise HTTPException(400, "Yalnızca PDF dosyaları yüklenebilir.")
    if name in (".pdf", ""):
        raise HTTPException(400, "Geçersiz dosya adı.")
    return name


# ── API ──────────────────────────────────────────────────────────
@app.get("/")
def index():
    return FileResponse(os.path.join(WEB_DIR, "index.html"))


@app.get("/api/meta")
def meta():
    """Arayüzün açılışta ihtiyaç duyduğu veritabanı ve model bilgileri.

    Model *yüklemez* — sadece diskte ne olduğunu raporlar. Yükleme ilk soruda
    tembel olarak yapılır, yoksa sayfa açılışı 1-2 dakika bloke olurdu.
    """
    try:
        severities = get_available_severities()
        sources = get_available_sources()
    except sqlite3.Error:
        severities, sources = [], []

    return {
        "chunks": _chunk_count(),
        "severities": severities,
        "sources": sources,
        "min_score": MIN_SCORE,
        "top_k": TOP_K,
        "chat_model": MODEL_NAME,
        "embed_model": EMBED_MODEL,
    }


@app.post("/api/score")
def score(payload: dict):
    """LLM'i hiç çağırmadan retrieval skorlarını döndürür (tanılama / demo).

    CLI'daki `/skor` komutunun web karşılığı. Eşiğin nasıl çalıştığını
    göstermek için arayüzdeki "Retrieval" panelini besler.
    """
    question = (payload.get("question") or "").strip()
    if not question:
        raise HTTPException(400, "Soru boş olamaz.")

    try:
        ranked = get_top_chunks(
            question,
            top_k=5,
            severities=payload.get("severities") or None,
            sources=payload.get("sources") or None,
        )
    except ModelNotReadyError as e:
        raise HTTPException(503, str(e)) from e

    return {
        "min_score": MIN_SCORE,
        "results": [
            {
                "score": round(s, 3),
                "source": src,
                "id": sid,
                "severity": sev,
                "passes": s >= MIN_SCORE,
                "preview": text[:220].strip(),
            }
            for s, src, sid, sev, text in ranked
        ],
    }


@app.post("/api/upload")
def upload(file: UploadFile = File(...)):
    """PDF yükler, parçalar, vektörleyip veritabanına ekler."""
    name = _safe_pdf_name(file.filename or "")
    os.makedirs(REPORTS_DIR, exist_ok=True)
    save_path = os.path.join(REPORTS_DIR, name)

    with open(save_path, "wb") as f:
        f.write(file.file.read())

    try:
        added = ingest_single_pdf(save_path)
    except ModelNotReadyError as e:
        raise HTTPException(503, str(e)) from e

    return {"name": name, "added": added, "chunks": _chunk_count()}


def _answer_stream(question, history, severities, sources, session_id):
    """Bir soruyu yanıtlar ve süreci SSE olayları olarak yayınlar.

    Olay sırası:
      status  → hangi aşamadayız (arayüz ilerlemeyi gösterebilsin)
      sources → retrieval bitti, kullanılan kayıtlar
      token   → üretilen metin parçaları
      done    → tam cevap (istemci geçmişe bunu yazar)
      error   → model hazır değil / beklenmeyen hata
    """
    yield _sse({"type": "status", "phase": "prepare"})

    try:
        prepared = prepare_query(
            question,
            chat_history=history,
            severities=severities,
            sources=sources,
            previous_chunks=_last_chunks.get(session_id),
        )
    except ModelNotReadyError as e:
        yield _sse({"type": "error", "message": str(e), "kind": "model"})
        return
    except Exception as e:  # noqa: BLE001 - arayüze ham stack trace düşmesin
        yield _sse({"type": "error", "message": f"{type(e).__name__}: {e}"})
        return

    yield _sse({"type": "sources", "sources": prepared["sources"]})

    # Eşiği geçen kayıt yoksa (veya soru boşsa) LLM hiç çağrılmaz; rag_core
    # hazır bir cevap döndürür. Bunu tek parça halinde gönderiyoruz.
    if not prepared["ready"]:
        yield _sse(
            {
                "type": "done",
                "answer": prepared["answer"],
                "below_threshold": prepared["below_threshold"],
                "generated": False,
            }
        )
        return

    _remember_chunks(session_id, prepared["chunks"])

    yield _sse({"type": "status", "phase": "generate"})

    parts = []
    for delta in stream_completion(prepared["messages"]):
        parts.append(delta)
        yield _sse({"type": "token", "text": delta})

    yield _sse(
        {
            "type": "done",
            "answer": "".join(parts).strip(),
            "below_threshold": False,
            "generated": True,
        }
    )


@app.post("/api/ask")
def ask(payload: dict):
    """Soruyu yanıtlar; cevabı token token SSE olarak akıtır."""
    question = (payload.get("question") or "").strip()
    if not question:
        raise HTTPException(400, "Soru boş olamaz.")

    history = [
        {"role": m["role"], "content": m["content"]}
        for m in (payload.get("history") or [])
        if m.get("role") in ("user", "assistant") and m.get("content")
    ]

    stream = _answer_stream(
        question,
        history,
        payload.get("severities") or None,
        payload.get("sources") or None,
        payload.get("session_id"),
    )
    return StreamingResponse(
        stream,
        media_type="text/event-stream",
        # Bir ara vekil sunucu (proxy) araya girerse akışı tamponlamasın.
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
