"""FastAPI sunucusu: RAG çekirdeğini HTTP + SSE üzerinden web arayüzüne açar.

`src/rag_core.py` bilinçli olarak arayüzden bağımsız yazıldığı için bu katman
ince kalır. Buradaki sorumluluklar:

  1. HTTP taşıması ve statik dosya sunumu,
  2. token akışını Server-Sent Events'e çevirmek,
  3. oturum başına `previous_chunks` durumunu tutmak (takip soruları için),
  4. **model çalışma zamanının sahipliği** — ısınma, durum raporu ve her isteğin
     aşama zamanlaması.

Retrieval ve üretim mantığı burada **tekrarlanmaz**; hepsi rag_core'da kalır.

**Bu süreç modelin tek sahibidir.** `cli_app.py` varsayılan olarak bu sunucuya
HTTP ile bağlanır; ikinci bir model kopyası yüklemez. Ölçüm: iki süreç aynı anda
üretim yaptığında cevap süresi 31 sn'den 78 sn'ye çıkıyor
(bkz. `docs/performance-investigation.md`).

Uç noktalar blocking (`def`, `async def` değil) tanımlanır: Foundry Local SDK
çağrıları senkron ve uzun sürer, bu yüzden FastAPI'nin bunları thread havuzunda
çalıştırmasını istiyoruz. `async def` içinde çalışsalardı event loop'u kilitler,
tek bir soru tüm sunucuyu dondururdu.
"""

import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from src.chunking import PdfExtractionError
from src.foundry_runtime import PUBLIC_LOAD_ERROR, LoadAttribution
from src.rag_core import (
    DB_PATH,
    EMBED_MODEL,
    MIN_SCORE,
    MODEL_NAME,
    TOP_K,
    GenerationFailedError,
    ModelNotReadyError,
    get_available_severities,
    get_available_sources,
    get_top_chunks,
    ingest_single_pdf,
    prepare_query,
    runtime,
    stream_completion,
    warm_retrieval_cache,
)

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
REPORTS_DIR = os.path.join("data", "reports")

# ── Yükleme sınırları ────────────────────────────────────────────
# Sınır `scripts/download_public_reports.py` ile aynı: iki yol da aynı klasöre
# (`data/reports/`) yazıyor, dolayısıyla aynı kuralla korunmaları gerekiyor.
# Eskiden yükleme uç noktası dosyayı `file.file.read()` ile **tamamen belleğe**
# alıyordu: 2 GB'lık bir dosya 2 GB RAM demekti ve modeller zaten 4.3 GB
# tutuyor. Artık parça parça okunup diske yazılıyor ve sınır aşılınca kesiliyor.
MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_MB", 30)) * 1024 * 1024
UPLOAD_BLOCK_BYTES = 1 << 20

# Uzantı bir iddiadır, kanıt değil: `.pdf` adı taşıyan bir ZIP ya da HTML hata
# sayfası kolayca yüklenebilir. İlk baytlar gerçek biçimi söyler.
PDF_MAGIC = b"%PDF-"

# Model hiç içerik üretmediğinde kullanıcıya gösterilen metin. Sebebi yerel
# ve teknik (kapanmayan düşünme bloğu) olduğu için mesaj kullanıcının
# yapabileceği şeyi söylüyor.
EMPTY_ANSWER_MESSAGE = (
    "Model bu soru için boş cevap üretti (düşünme bloğunu kapatmadan token "
    "bütçesini doldurdu). Soruyu daha dar ifade etmeyi deneyin."
)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("ragapp.server")

PROCESS_ID = os.getpid()


def preload_enabled() -> bool:
    """Sunucu açılışında modeller arka planda yüklensin mi?

    Ortam değişkeni *çalışma anında* okunur, import anında değil: testler
    `PRELOAD_MODELS=false` ayarlayıp `server` modülünü import edebilmeli, yoksa
    test toplama sırasında 2.7 GB'lık model yüklenirdi.
    """
    return os.getenv("PRELOAD_MODELS", "true").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _warm_retrieval_cache() -> None:
    """Retrieval önbelleklerini kurar; hata sunucuyu düşürmez, log'a yazılır.

    Model yüklemesinden **ayrı** bir iş: yalnızca SQLite okuyor, dolayısıyla
    modeller inmemiş ya da yüklenemiyor olsa bile çalışır ve model yüklemesini
    beklemez.
    """
    started = time.perf_counter()
    try:
        count = warm_retrieval_cache()
    except Exception as e:  # noqa: BLE001 - önbellek ısınması isteğe bağlı bir hız kazancı
        logger.warning("retrieval_warmup_failed error=%s", type(e).__name__)
        return
    logger.info(
        "retrieval_cache_ready chunks=%d duration_ms=%.0f",
        count,
        (time.perf_counter() - started) * 1000,
    )


def _start_retrieval_warm_up() -> threading.Thread:
    """Önbellek ısınmasını arka planda başlatır ve hemen döner."""
    thread = threading.Thread(
        target=_warm_retrieval_cache, name="retrieval-warmup", daemon=True
    )
    thread.start()
    return thread


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Açılışta modelleri arka planda ısıtır.

    Neden arka plan: yükleme bu donanımda 18-90 saniye sürüyor. Açılışta
    *senkron* yüklenirse sayfa o kadar süre hiç açılmaz. Arka planda yüklenirse
    sayfa anında açılır, kullanıcı okur/yazarken model ısınır ve ilk soru
    yükleme maliyetini ödemez.

    Isınma zaten sürerken gelen bir soru ikinci bir yükleme başlatmaz: ikisi de
    `FoundryRuntime.ensure_loaded()` içindeki aynı kilitte buluşur.
    """
    if preload_enabled():
        logger.info(
            "preload_started pid=%d chat=%s embed=%s",
            PROCESS_ID,
            MODEL_NAME,
            EMBED_MODEL,
        )
        runtime.start_background_warm_up()
        _start_retrieval_warm_up()
    else:
        logger.info("preload_disabled pid=%d", PROCESS_ID)
    yield


app = FastAPI(title="Siber Güvenlik RAG Asistanı", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


# ── Oturum durumu ────────────────────────────────────────────────
# Takip sorularında ("bunları detaylandır") önceki turun chunk'larına dönmek
# gerekiyor. Chunk'lar metin içerdiği için istemciye gönderip geri almak hem
# pahalı hem gereksiz; sunucuda oturum kimliğine göre tutuyoruz. Uygulama tek
# kullanıcılık ve yerel olduğu için basit bir sözlük yeterli — ama birden fazla
# iş parçacığından erişilebildiği için kilitle korunuyor.
_last_chunks = {}
_last_chunks_lock = threading.Lock()
_MAX_SESSIONS = 32


def _remember_chunks(session_id, chunks):
    if not session_id:
        return
    with _last_chunks_lock:
        # Sınırsız büyümeyi engelle: en eski kayıtları at (Python 3.7+ dict sıralı).
        while len(_last_chunks) >= _MAX_SESSIONS and session_id not in _last_chunks:
            _last_chunks.pop(next(iter(_last_chunks)))
        _last_chunks[session_id] = chunks


def _recall_chunks(session_id):
    if not session_id:
        return None
    with _last_chunks_lock:
        return _last_chunks.get(session_id)


# ── Yardımcılar ──────────────────────────────────────────────────
def _sse(payload):
    """Bir sözlüğü Server-Sent Events satırına çevirir."""
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _ms(seconds: float) -> float:
    return round(seconds * 1000, 1)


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

    Model **yüklemez** ve disk kontrolü de yapmaz: sayfa açılışının hızlı
    kalması gerekiyor. Ayrıntılı çalışma zamanı bilgisi `/api/runtime` içinde.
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
        "process_id": PROCESS_ID,
        "model_state": runtime.state,
        "preload_enabled": preload_enabled(),
    }


@app.get("/api/runtime")
def runtime_status():
    """Çalışma zamanının tam durumu. Model **yüklemez**.

    Arayüz bunu yoklayarak "modeller yükleniyor" / "hazır" durumunu gerçek
    veriyle gösterir; benchmark ve `scripts/doctor.py` de bunu okur.

    Yerel dosya yolları bilinçli olarak dışarı verilmiyor.
    """
    status = runtime.get_status(include_disk_check=True)
    status["process_id"] = PROCESS_ID
    status["preload_enabled"] = preload_enabled()
    return status


@app.post("/api/warmup")
def warmup():
    """Model yüklemesini arka planda başlatır ve mevcut durumu döndürür.

    `PRELOAD_MODELS=false` ile çalışan bir sunucuyu demo öncesi elle ısıtmak
    için. Zaten yüklüyse veya yükleme sürüyorsa yeni bir yükleme başlatmaz.
    """
    runtime.start_background_warm_up()
    status = runtime.get_status()
    status["process_id"] = PROCESS_ID
    return status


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


def _store_upload(upload_file, save_path):
    """Yüklenen dosyayı parça parça diske yazar; boyutu ve PDF başlığını doğrular.

    Önce geçici bir `.part` dosyasına yazılıp sonra taşınıyor (indiricinin
    yaptığı gibi): doğrulamayı geçemeyen ya da yarım kalan bir dosya
    `data/reports/` altında PDF gibi durmamalı — o klasör bilgi tabanının
    kaynağı ve `scripts/ingest_data.py` orada bulduğu her `.pdf`'i okumaya
    çalışıyor.

    Yazılan bayt sayısını döndürür.
    """
    tmp_path = f"{save_path}.part-{os.getpid()}"
    total = 0
    header_checked = False

    try:
        with open(tmp_path, "wb") as out:
            while True:
                block = upload_file.read(UPLOAD_BLOCK_BYTES)
                if not block:
                    break
                if not header_checked:
                    if not block.startswith(PDF_MAGIC):
                        raise HTTPException(
                            400,
                            "Dosya bir PDF değil: içerik `%PDF-` başlığıyla başlamıyor.",
                        )
                    header_checked = True
                total += len(block)
                # Sınır **yazarken** uygulanıyor: `Content-Length` istemcinin
                # beyanı ve yanlış olabilir.
                if total > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        413,
                        f"Dosya çok büyük: en fazla "
                        f"{MAX_UPLOAD_BYTES // (1024 * 1024)} MB yüklenebilir.",
                    )
                out.write(block)

        if not header_checked:
            raise HTTPException(400, "Dosya boş.")
        os.replace(tmp_path, save_path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise

    return total


@app.post("/api/upload")
def upload(file: UploadFile = File(...)):
    """PDF yükler, parçalar, vektörleyip veritabanına ekler.

    Aynı belge (aynı SHA-256) ikinci kez yüklenirse chunk'lar tekrarlanmaz;
    yanıt bunu `duplicate` alanıyla açıkça bildirir. Sessizce "0 chunk eklendi"
    demek kullanıcıya yüklemenin başarısız olduğunu düşündürürdü.

    Doğrulama sırası bilinçli: ad → içerik → *sonra* ingest. Ingest ilk adımda
    embedding istemcisini istiyor, yani modelleri yüklüyor; geçersiz bir dosya
    için 2.7 GB'lık modeli belleğe almanın anlamı yok.
    """
    name = _safe_pdf_name(file.filename or "")
    os.makedirs(REPORTS_DIR, exist_ok=True)
    save_path = os.path.join(REPORTS_DIR, name)

    _store_upload(file.file, save_path)

    try:
        result = ingest_single_pdf(save_path)
    except PdfExtractionError as e:
        # `%PDF-` başlığı doğru ama dosya yine okunamıyor (kesik, şifreli,
        # bozuk). Bu bir sunucu hatası değil, geçersiz girdi. Dosya da
        # bırakılmıyor: kalırsa bir sonraki `ingest_data.py` koşumunda yeniden
        # ayrıştırılmaya çalışılırdı.
        logger.warning("upload_unreadable name=%s error=%s", name, e)
        if os.path.exists(save_path):
            os.remove(save_path)
        raise HTTPException(
            400, "PDF okunamadı: dosya bozuk, şifreli ya da metin katmanı yok."
        ) from e
    except ModelNotReadyError as e:
        raise HTTPException(503, str(e)) from e

    duplicate = result["duplicate_document"] or (
        result["added"] == 0 and result["duplicates"] > 0
    )
    return {
        "name": name,
        "added": result["added"],
        "duplicates": result["duplicates"],
        "total": result["total"],
        "duplicate": duplicate,
        "sha256": result["sha256"],
        "chunks": _chunk_count(),
    }


def _finalize_metrics(metrics: dict, t0: float, attribution: LoadAttribution) -> dict:
    """Yalnızca istek bittiğinde bilinebilen alanları doldurur.

    Model yükleme alanları çalışma zamanının tuttuğu **kesin** kayıttan
    okunuyor (`runtime.attribute_loads()`), zaman damgası karşılaştırmasından
    değil:

    * `triggered_model_load` — `_load_lock`'u alıp yüklemeyi fiilen çalıştıran
      istek. Tanım gereği yükleme başına **tek** istek.
    * `waited_for_model_load` — bir yüklemenin bitmesini bekleyen istek. Hem
      başlatan hem de kilitte bekleyenler için doğrudur.

    Önceki sürüm "yükleme penceresi isteğin başlangıcından sonra mı başladı"
    diye bakıyordu. Aynı anda gelen iki soğuk istek yükleme başlamadan önce
    başladığı için **ikisi de** başlattığını raporluyordu; oysa yalnızca biri
    başlatmıştı. Modele hiç dokunmayan istek (ör. içerik kapısında reddedilen
    "cevap ver") `ensure_loaded()`'a hiç girmediği için kayıt boş kalır ve
    alanların hepsi sıfır/`false` olur — ayrıca bir bayrak taşımaya gerek yok.
    """
    metrics["triggered_model_load"] = attribution.initiated
    metrics["waited_for_model_load"] = attribution.waited
    # Bu isteğin yükleme için *beklediği* süre. Başlatan istek için yükleme
    # süresine eşittir; sonradan gelip kilitte bekleyen istek için kendi payıdır.
    metrics["model_load_ms"] = round(attribution.wait_ms, 1)
    # Geriye dönük uyumluluk için korunuyor. Anlamı artık kesin: "bu istek bir
    # model yüklemesini bekledi mi" — "yüklemeyi bu istek başlattı mı" değil.
    metrics["model_was_loaded_for_request"] = attribution.waited
    metrics["total_ms"] = _ms(time.perf_counter() - t0)
    return metrics


def _log_request(metrics: dict, session_id, phase: str) -> None:
    """Tek satırlık yapılandırılmış istek kaydı.

    Soru metni, prompt, kaynak içeriği ve embedding **kaydedilmez** — yalnızca
    sayılar ve kimlikler. Oturum kimliği istemcinin ürettiği rastgele bir
    UUID'dir, kişisel veri taşımaz.
    """
    logger.info(
        "request_%s pid=%d thread=%d request_id=%s session_id=%s model_state=%s "
        "waited_for_model_load=%s triggered_model_load=%s model_load_ms=%s retrieval_ms=%s "
        "queue_wait_ms=%s first_token_ms=%s request_to_first_token_ms=%s "
        "generation_ms=%s total_ms=%s generated=%s generation_failed=%s "
        "empty_answer=%s source_count=%d",
        phase,
        PROCESS_ID,
        threading.get_ident(),
        metrics["request_id"],
        session_id or "-",
        runtime.state,
        metrics["waited_for_model_load"],
        metrics["triggered_model_load"],
        metrics["model_load_ms"],
        metrics["retrieval_ms"],
        metrics["queue_wait_ms"],
        metrics["first_token_ms"],
        metrics["request_to_first_token_ms"],
        metrics["generation_ms"],
        metrics["total_ms"],
        metrics["generated"],
        metrics["generation_failed"],
        metrics["empty_answer"],
        metrics["source_count"],
    )


def _answer_stream(question, history, severities, sources, session_id):
    """Bir soruyu yanıtlar ve süreci SSE olayları olarak yayınlar.

    Olay sırası:
      start   → request_id / process_id (istemci bunu metriklerle eşleştirir)
      status  → loading_models | retrieving | queued | generating
      sources → retrieval bitti, kullanılan kayıtlar
      token   → üretilen metin parçaları
      done    → tam cevap (istemci geçmişe bunu yazar)
      metrics → sunucuda ölçülmüş süreler; **en sonda**, çünkü `total_ms` ancak
                burada kesinleşir
      error   → model hazır değil / üretim başarısız / beklenmeyen hata

    Tüm süreler `time.perf_counter()` ile ölçülür; duvar saati sistem saati
    değişiminden etkilenirdi.
    """
    request_id = uuid.uuid4().hex[:12]
    t0 = time.perf_counter()

    # Bu isteğin model yüklemesiyle ilişkisini çalışma zamanı **kesin olarak**
    # buraya yazar: yüklemeyi başlatan mı, yalnızca bekleyen mi, yoksa hazır bir
    # çalışma zamanı mı kullandı. Nesne isteğe ait, iş parçacığına değil — SSE
    # jeneratörü iki `yield` arasında iş parçacığı değiştirebiliyor.
    attribution = LoadAttribution()

    metrics = {
        "type": "metrics",
        "request_id": request_id,
        "process_id": PROCESS_ID,
        "triggered_model_load": False,
        "waited_for_model_load": False,
        "model_was_loaded_for_request": False,
        "model_load_ms": 0.0,
        "retrieval_ms": 0.0,
        "queue_wait_ms": 0.0,
        "first_token_ms": None,
        "request_to_first_token_ms": None,
        "generation_ms": 0.0,
        "total_ms": 0.0,
        "generated": False,
        "generation_failed": False,
        "empty_answer": False,
        "source_count": 0,
    }
    completed = False

    try:
        yield _sse(
            {
                "type": "start",
                "request_id": request_id,
                "process_id": PROCESS_ID,
                "model_state": runtime.state,
            }
        )

        # Yalnızca *o anki durumu* bildiren bir arayüz ipucu. Metrik değil:
        # sorgunun modele hiç ihtiyaç duymayacağı henüz bilinmiyor, o yüzden
        # yükleme muhasebesi istek sonunda yapılıyor (bkz. `_finalize_metrics`).
        if not runtime.is_ready():
            yield _sse({"type": "status", "phase": "loading_models"})

        yield _sse({"type": "status", "phase": "retrieving"})

        retrieval_started = time.perf_counter()
        try:
            # `attribute_loads` bloğu **eşzamanlı** tutuluyor (içinde `yield`
            # yok): embedding istemcisi `prepare_query` içinde ne kadar derinde
            # alınırsa alınsın yükleme bu isteğe yazılır.
            with runtime.attribute_loads(attribution):
                prepared = prepare_query(
                    question,
                    chat_history=history,
                    severities=severities,
                    sources=sources,
                    previous_chunks=_recall_chunks(session_id),
                )
        except ModelNotReadyError as e:
            # Ayrıntı log'a; istemciye sabit metin. SDK hatası yerel yol içerebilir.
            logger.error(
                "model_not_ready request_id=%s error=%s", request_id, e, exc_info=True
            )
            _finalize_metrics(metrics, t0, attribution)
            _log_request(metrics, session_id, "model_not_ready")
            yield _sse({"type": "error", "message": PUBLIC_LOAD_ERROR, "kind": "model"})
            yield _sse(metrics)
            completed = True
            return
        except Exception as e:  # noqa: BLE001 - arayüze ham stack trace düşmesin
            logger.exception("retrieval_failed request_id=%s", request_id)
            _finalize_metrics(metrics, t0, attribution)
            _log_request(metrics, session_id, "retrieval_failed")
            yield _sse(
                {
                    "type": "error",
                    "kind": "retrieval",
                    "message": f"Arama sırasında beklenmeyen bir hata oluştu "
                    f"({type(e).__name__}). Ayrıntı sunucu loglarında.",
                }
            )
            yield _sse(metrics)
            completed = True
            return

        metrics["retrieval_ms"] = _ms(time.perf_counter() - retrieval_started)
        metrics["source_count"] = len(prepared["sources"])

        yield _sse({"type": "sources", "sources": prepared["sources"]})

        # Eşiği geçen kayıt yoksa (veya soru boşsa) LLM hiç çağrılmaz; rag_core
        # hazır bir cevap döndürür. Bu yolda da metrik yayınlanır — reddedilen
        # sorular ölçümün dışında kalmamalı.
        if not prepared["ready"]:
            yield _sse(
                {
                    "type": "done",
                    "answer": prepared["answer"],
                    "below_threshold": prepared["below_threshold"],
                    "generated": False,
                    "request_id": request_id,
                }
            )
            _finalize_metrics(metrics, t0, attribution)
            _log_request(metrics, session_id, "refused")
            yield _sse(metrics)
            completed = True
            return

        _remember_chunks(session_id, prepared["chunks"])

        yield _sse({"type": "status", "phase": "queued"})

        parts = []
        first_token_at = None

        # Üretim kapısı burada açıkça alınır (rag_core içinde değil): aşama
        # olaylarını ve sıra süresini ancak burada yayınlayabiliriz. `with`
        # bloğu bir jeneratörün içinde olduğu için istemci bağlantıyı keserse
        # GeneratorExit ile kilit yine bırakılır.
        with runtime.generation_slot() as slot:
            metrics["queue_wait_ms"] = round(slot.queue_wait_ms, 1)
            yield _sse({"type": "status", "phase": "generating"})

            # Normalde model retrieval sırasında zaten yüklendi; burada yükleme
            # yalnızca ısınma kapalıysa ve bu ilk soruysa mümkün. Bu yol da
            # kayda bağlanıyor, yoksa o yükleme hiçbir isteğe yazılmazdı.
            with runtime.attribute_loads(attribution):
                chat_client = runtime.get_chat_client()

            try:
                for delta in stream_completion(
                    prepared["messages"], chat_client=chat_client, model_name=MODEL_NAME
                ):
                    if first_token_at is None:
                        first_token_at = time.perf_counter()
                        # İlk token tanımı: **kilit alındıktan sonra** geçen
                        # süre. Sıra beklemesi ve retrieval buna dahil değil;
                        # onlar ayrı alanlarda raporlanır. Uçtan uca bekleme
                        # için `request_to_first_token_ms` kullanılmalı.
                        metrics["first_token_ms"] = _ms(
                            first_token_at - slot.acquired_at
                        )
                        metrics["request_to_first_token_ms"] = _ms(first_token_at - t0)
                    parts.append(delta)
                    yield _sse({"type": "token", "text": delta})
            except GenerationFailedError as e:
                # Ayrıntı yalnızca log'a: SDK hata metni yerel dosya yolu
                # içerebiliyor. `try` bloğu `with` içinde olduğu için kilit
                # buradan çıkarken de bırakılır.
                logger.error(
                    "generation_failed request_id=%s error=%s",
                    request_id,
                    e,
                    exc_info=e.original,
                )
                metrics["generation_failed"] = True

            metrics["generation_ms"] = _ms(time.perf_counter() - slot.acquired_at)

        answer = "".join(parts).strip()

        # Sıfır karakterlik "başarılı" üretim diye bir şey yok. Ölçülen vaka:
        # `qwen3-4b`, `/no_think` verilmiş olmasına rağmen `<think>` bloğunu
        # açtı ve 400 token'lık bütçe içinde hiç kapatmadı; filtre bloğu attığı
        # için akışa tek karakter bile girmedi (271 saniyede boş cevap).
        # Eskiden bu durum `done` + boş metin + `generated: true` olarak
        # raporlanıyordu: arayüzde sessizce boş bir balon, ölçümde başarılı bir
        # istek. Hata olduğunu söylemek, boş balon göstermekten dürüst.
        if not metrics["generation_failed"] and not answer:
            logger.warning(
                "empty_generation request_id=%s duration_ms=%.0f",
                request_id,
                metrics["generation_ms"],
            )
            metrics["empty_answer"] = True
            yield _sse(
                {
                    "type": "error",
                    "kind": "empty",
                    "message": EMPTY_ANSWER_MESSAGE,
                    "request_id": request_id,
                }
            )
            _finalize_metrics(metrics, t0, attribution)
            _log_request(metrics, session_id, "empty_answer")
            yield _sse(metrics)
            completed = True
            return

        if metrics["generation_failed"]:
            # Başarısız üretim `done` yayınlamaz ve `generated` False kalır;
            # eskiden hata metne çevrilip token gibi akıtıldığı için başarılı
            # görünüyordu. Kaynaklar da bu cevaba iliştirilmemeli — ortada o
            # kaynaklara dayanan bir cevap yok.
            yield _sse(
                {
                    "type": "error",
                    "kind": "generation",
                    "message": GenerationFailedError.PUBLIC_MESSAGE,
                    "request_id": request_id,
                }
            )
            _finalize_metrics(metrics, t0, attribution)
            _log_request(metrics, session_id, "generation_failed")
            yield _sse(metrics)
            completed = True
            return

        metrics["generated"] = True
        yield _sse(
            {
                "type": "done",
                "answer": answer,
                "below_threshold": False,
                "generated": True,
                "request_id": request_id,
            }
        )
        _finalize_metrics(metrics, t0, attribution)
        _log_request(metrics, session_id, "completed")
        yield _sse(metrics)
        completed = True
    finally:
        # İstemci bağlantıyı keserse buraya GeneratorExit ile gelinir ve artık
        # SSE yayınlanamaz. Ölçüm yine de kaybolmasın diye log'a yazılır.
        if not completed:
            _finalize_metrics(metrics, t0, attribution)
            _log_request(metrics, session_id, "cancelled")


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
