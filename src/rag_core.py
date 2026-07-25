"""RAG çekirdeği: retrieval + LLM üretimi.

Bu modül bilinçli olarak arayüzden (Streamlit) bağımsızdır. Böylece aynı
mantık hem `app.py` (web) hem `cli_app.py` (terminal) tarafından, hiçbir UI
kütüphanesi yüklemeye gerek kalmadan kullanılabilir. Önbellekleme modül
seviyesindeki basit singleton'larla yapılır; Python modülleri `sys.modules`
içinde tutulduğu için bu önbellek Streamlit'in her rerun'ında da korunur.
"""

import json
import os
import re
import sqlite3
from collections import Counter

import numpy as np
from dotenv import load_dotenv
from foundry_local_sdk import Configuration, FoundryLocalManager

from src.chunking import chunk_pdf

load_dotenv()

DB_PATH = os.getenv("DB_PATH", "knowledge_base.db")
MODEL_NAME = os.getenv("MODEL_NAME", "qwen2.5-1.5b")
EMBED_MODEL = os.getenv("EMBED_MODEL", "qwen3-embedding-0.6b")
APP_NAME = os.getenv("APP_NAME", "cybersec-rag-assistant")
TOP_K = int(os.getenv("TOP_K", 3))

# Ölçümle seçildi (bkz. README "Değerlendirme"): 600 token + TOP_K=2 ile 3
# soruda 3'ünde model kendini tekrar eden bir döngüye girdi; 400 token + TOP_K=3
# ile bu 3'te 1'e indi. Daha fazla bağlam + daha az üretim payı = daha az döngü.
MAX_TOKENS = int(os.getenv("MAX_TOKENS", 400))
TEMPERATURE = float(os.getenv("TEMPERATURE", 0.3))

def _optional_float(name):
    """Boş bırakılan ortam değişkenini None olarak döndürür (modele gönderilmez)."""
    raw = os.getenv(name, "").strip()
    return float(raw) if raw else None


# Tekrar cezaları ölçümlerde tutarlı bir kazanç vermedi (0.6/0.3 bir örnekte
# durumu belirgin şekilde kötüleştirdi), bu yüzden varsayılan olarak kapalı.
FREQUENCY_PENALTY = _optional_float("FREQUENCY_PENALTY")
PRESENCE_PENALTY = _optional_float("PRESENCE_PENALTY")

# Bir chunk'ın "ilgili" sayılması için gereken en düşük kosinüs benzerliği.
# 14 soruluk bir probe setiyle ölçüldü (bkz. README "Değerlendirme"):
#   alakalı sorular   -> 0.406 .. 0.604
#   alakasız sorular  -> 0.209 .. 0.414
# Dağılımlar hafifçe çakıştığı için kusursuz ayrım yok. 0.40 recall'ı
# önceliyor: gerçek soruyu reddetmemeyi, zayıf bağlamla cevap vermeye tercih
# ediyoruz; system prompt'taki "bilgi yoksa söyle" talimatı ikinci savunma hattı.
MIN_SCORE = float(os.getenv("MIN_SCORE", 0.40))


class ModelNotReadyError(RuntimeError):
    """Foundry Local modeli diskte yok veya yüklenemedi.

    Ayrı bir tip olarak tanımlanmıştır ki arayüz katmanı bunu ham bir
    stack trace yerine anlaşılır bir mesaja çevirebilsin.
    """


# ── Model istemcileri (modül seviyesinde önbellek) ───────────────
_clients = None


def get_manager_and_clients():
    """Foundry Local yöneticisini ve chat/embedding istemcilerini döndürür.

    İlk çağrıda modeller yüklenir (yavaş), sonraki çağrılar önbellekten gelir.
    """
    global _clients
    if _clients is not None:
        return _clients

    config = Configuration(app_name=APP_NAME)
    try:
        FoundryLocalManager.initialize(config)
    except Exception:
        # Zaten initialize edilmişse SDK hata atar; bu durum sorun değil.
        pass
    manager = FoundryLocalManager.instance

    embed_client = _load_client(manager, EMBED_MODEL, "embedding")
    chat_client = _load_client(manager, MODEL_NAME, "chat")

    _clients = (manager, chat_client, embed_client)
    return _clients


def _load_client(manager, alias, kind):
    """Tek bir modeli yükleyip ilgili istemciyi döndürür."""
    try:
        model = manager.catalog.get_model(alias)
        model.load()
    except Exception as e:
        raise ModelNotReadyError(
            f"'{alias}' modeli yüklenemedi. Model diske indirilmemiş olabilir. "
            f"Şu komutla indirebilirsin: python scripts/download_models.py\n"
            f"Orijinal hata: {e}"
        ) from e

    if kind == "embedding":
        return model.get_embedding_client()

    if hasattr(model, "get_chat_client"):
        return model.get_chat_client()
    return model.create_chat_client()


def models_ready():
    """Her iki modelin de diskte olup olmadığını yükleme yapmadan kontrol eder."""
    config = Configuration(app_name=APP_NAME)
    try:
        FoundryLocalManager.initialize(config)
    except Exception:
        pass
    manager = FoundryLocalManager.instance
    missing = []
    for alias in (EMBED_MODEL, MODEL_NAME):
        try:
            if not manager.catalog.get_model(alias).is_cached:
                missing.append(alias)
        except Exception:
            missing.append(alias)
    return (len(missing) == 0), missing


# ── Vektör önbelleği ─────────────────────────────────────────────
_embeddings_cache = None


def load_all_embeddings():
    """Tüm chunk'ları RAM'e yükler ve vektörleri normalize eder.

    Vektörler bir kez normalize edildiği için arama sırasında kosinüs
    benzerliği yalnızca bir iç çarpıma (dot product) indirgenir.
    """
    global _embeddings_cache
    if _embeddings_cache is not None:
        return _embeddings_cache

    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute(
            "SELECT source, source_id, severity, chunk_text, embedding FROM chunks"
        ).fetchall()
    finally:
        conn.close()

    results = []
    for source, source_id, severity, chunk_text, embedding_json in rows:
        emb = np.asarray(json.loads(embedding_json), dtype=np.float32)
        norm = np.linalg.norm(emb)
        if norm > 0:
            emb = emb / norm
        results.append((source, source_id, severity, chunk_text, emb))

    _embeddings_cache = results
    return _embeddings_cache


def invalidate_embeddings_cache():
    """Veritabanına yeni chunk eklendikten sonra çağrılmalıdır."""
    global _embeddings_cache
    _embeddings_cache = None


def get_available_severities():
    """Veritabanında bulunan severity değerlerini döndürür (NULL'lar hariç)."""
    return sorted({r[2] for r in load_all_embeddings() if r[2]})


def get_available_sources():
    """Veritabanında bulunan kaynak adlarını döndürür."""
    return sorted({r[0] for r in load_all_embeddings()})


# ── Retrieval ────────────────────────────────────────────────────
def embed_text(text):
    """Tek bir metni normalize edilmiş vektöre çevirir."""
    _, _, embed_client = get_manager_and_clients()
    vector = np.asarray(
        embed_client.generate_embedding(text).data[0].embedding, dtype=np.float32
    )
    norm = np.linalg.norm(vector)
    return vector / norm if norm > 0 else vector


def get_top_chunks(query, top_k=TOP_K, severities=None, sources=None, min_score=None):
    """Sorguya en benzer `top_k` chunk'ı (skor, kaynak, id, severity, metin) döndürür.

    `severities` / `sources` verilirse arama önce bu metadata'ya göre daraltılır.
    Saf semantik arama "severity'si CRITICAL olanlar" gibi kategorik kısıtları
    kendi başına uygulayamadığı için bu filtreler gerekli.

    `min_score` verilirse bu benzerliğin altındaki chunk'lar atılır. Varsayılan
    None: fonksiyon saf bir sıralayıcı olarak kalır, eşiği çağıran uygular.
    """
    rows = load_all_embeddings()
    if severities:
        rows = [r for r in rows if r[2] in severities]
    if sources:
        rows = [r for r in rows if r[0] in sources]
    if not rows:
        return []

    query_emb = embed_text(query)
    chunk_matrix = np.stack([r[4] for r in rows])
    scores = chunk_matrix @ query_emb

    top_idx = np.argsort(scores)[::-1][:top_k]

    results = []
    for i in top_idx:
        score = float(scores[i])
        if min_score is not None and score < min_score:
            continue
        source, source_id, severity, chunk_text, _ = rows[i]
        results.append((score, source, source_id, severity, chunk_text))
    return results


# ── Ingestion (arayüzden PDF yükleme) ────────────────────────────
def ingest_single_pdf(pdf_path):
    """Tek bir PDF'i parçalayıp vektörleyerek veritabanına ekler.

    Eklenen chunk sayısını döndürür.
    """
    _, _, embed_client = get_manager_and_clients()
    chunks = chunk_pdf(pdf_path)
    pdf_file = os.path.basename(pdf_path)

    conn = sqlite3.connect(DB_PATH)
    try:
        for i, chunk in enumerate(chunks):
            embedding = embed_client.generate_embedding(chunk).data[0].embedding
            conn.execute(
                "INSERT INTO chunks (source, source_id, severity, chunk_text, embedding) "
                "VALUES (?,?,?,?,?)",
                (pdf_file, f"chunk_{i}", None, chunk, json.dumps(embedding)),
            )
        conn.commit()
    finally:
        conn.close()

    # Yeni vektörlerin aramaya dahil olması için önbelleği düşür
    invalidate_embeddings_cache()
    return len(chunks)


# ── Generation ───────────────────────────────────────────────────
SYSTEM_PROMPT = """Sen siber güvenlik asistanısın. Görevin, verilen bağlam belgelerine dayanarak soruları TÜRKÇE yanıtlamaktır.

Önemli Kurallar:
- Sadece verilen bağlam bilgisini kullan.
- İngilizce teknik terimleri (Zero-Day, Payload, Compromised, Vulnerability, Exploit, Phishing, Malware vb.) ASLA kelime kelime Türkçeye çevirmeye çalışma, teknik terimleri orijinal İngilizce haliyle bırak.
- Cümleleri kurarken sürekli aynı kelimeleri tekrar etmekten kaçın.
- Anlamsız çeviriler yapma ('malicious' için 'zararlı', 'compromised' için 'ele geçirilmiş' kullan).
- Eğer aranan bilgi bağlamda yoksa uydurma, bilgi bulunmadığını söyle."""


TRUNCATION_NOTE = "\n\n_(Cevap, model kendini tekrar etmeye başladığı için kısaltıldı.)_"


class RepetitionGuard:
    """Akan metni cümle cümle izler ve model kendini tekrar edince haber verir.

    1.5B model, İngilizce bağlamdan Türkçe cevap üretirken zaman zaman aynı
    cümleyi token limiti dolana kadar tekrarlıyor. MAX_TOKENS ve TOP_K ayarları
    bunun sıklığını azalttı ama bitirmedi (bkz. README). Her cümlenin ilk
    `signature_words` kelimesi imza olarak alınır; aynı imza ikinci kez
    görüldüğünde `feed()` True döner ve üretim orada kesilir.

    Streaming sırasında çalıştığı için döngüye giren cevaplarda kalan token'lar
    hiç beklenmez — hem çıktı temizlenir hem süre kısalır.
    """

    def __init__(self, signature_words=6):
        self.signature_words = signature_words
        self._seen = Counter()
        self._pending = ""

    def feed(self, text):
        """Yeni metin parçasını yutar. Tekrar başladıysa True döner."""
        self._pending += text
        parts = re.split(r"(?<=[.!?])\s+", self._pending)
        self._pending = parts.pop() if parts else ""

        for sentence in parts:
            words = re.findall(r"\w+", sentence.lower())
            signature = " ".join(words[: self.signature_words])
            if not signature:
                continue
            self._seen[signature] += 1
            if self._seen[signature] > 1:
                return True
        return False


def _build_context(top_chunks):
    """Chunk listesinden prompt bağlamı ve kaynak listesi üretir."""
    context_parts = []
    sources = []
    for score, source, source_id, severity, chunk_text in top_chunks:
        context_parts.append(f"[Kaynak: {source} | {source_id}]\n{chunk_text}")
        sources.append(
            {
                "source": source,
                "id": source_id,
                "severity": severity,
                "score": round(score, 3),
            }
        )
    return "\n\n---\n\n".join(context_parts), sources


def build_search_query(question, chat_history=None, max_context_words=40):
    """Takip sorularında ("bu teknikleri açıkla") konuyu taşıyan genişletilmiş sorgu üretir.

    Önceki *asistan cevabını* eklemek cazip görünür ama cevap yüzlerce token
    uzunlukta olabildiği için sorgu vektörünü sorunun kendisinden uzaklaştırır.
    Bunun yerine son *kullanıcı sorusunun* kısa bir kısmını ekliyoruz.

    Bu fonksiyon genişletmenin *iyi fikir olup olmadığına* karar vermez; o karar
    `retrieve_for_question()` içinde ölçümle veriliyor.
    """
    if not chat_history:
        return question

    prev_user = next(
        (m["content"] for m in reversed(chat_history) if m.get("role") == "user"), None
    )
    if not prev_user:
        return question

    prev_short = " ".join(prev_user.split()[:max_context_words])
    return f"{prev_short} {question}"


# Türkçe karakterleri ASCII karşılıklarına indirger. Kullanıcılar "bunları"
# yerine "bunlari" da yazıyor; eşleştirmeyi iki yazımda da çalıştırmak için
# hem sözlük hem gelen soru aynı biçime normalize edilir.
_TR_MAP = str.maketrans("ıİşŞğĞüÜöÖçÇâÂî", "iissgguuooccaai")


def _normalize(text):
    return text.translate(_TR_MAP).lower()


# Kendi başına ayakta duramayan, önceki soruya işaret eden sorularda geçen
# zamir ve işaret sözcükleri: "bu teknikleri açıkla", "bunları detaylandır".
_ANAPHORA = {
    _normalize(w)
    for w in (
        "bu", "bunu", "buna", "bunlar", "bunları", "bunların",
        "şu", "şunu", "şunlar", "şunları",
        "o", "onu", "ona", "onlar", "onları", "onların",
        "aynı", "peki", "devamı",
    )
}


def needs_context(question):
    """Sorunun önceki bağlam olmadan anlamsız olup olmadığını söyler.

    Yalnızca zamir/işaret sözcüğü aranır. Soru uzunluğuna bakmak kırılgan:
    "Apache zafiyetleri neler?" kısadır ama konusunu kendi belirtir.
    """
    words = re.findall(r"\w+", _normalize(question))
    return any(w in _ANAPHORA for w in words)


def retrieve_for_question(question, chat_history=None, severities=None, sources=None):
    """Arama sorgusunu seçip retrieval yapar.

    Sorgu genişletme yalnızca soru zamirle önceki bağlama yaslanıyorsa yapılır
    ("bu teknikleri detaylandır"). Konusunu kendi belirten sorular olduğu gibi
    aranır — yoksa konu değişimlerinde önceki konu araya karışır.

    Önce "iki sorguyu da dene, yüksek skoru seç" yaklaşımı denendi ve ölçümle
    **yanlış** olduğu görüldü: farklı sorguların skorları kıyaslanabilir değil.
    "Apache zafiyetleri neler?" tek başına 0.368 alıyor; önceki Lazarus
    sorusuyla birleştirilmiş hali 0.560 alıyor ama dönen chunk'lar Lazarus
    raporundan. Yüksek skoru seçmek, Apache sorusunu Lazarus içeriğiyle
    cevaplamak olurdu.
    """
    if chat_history and needs_context(question):
        search_query = build_search_query(question, chat_history)
    else:
        search_query = question

    return get_top_chunks(search_query, severities=severities, sources=sources)


def prepare_query(
    question, chat_history=None, severities=None, sources=None, previous_chunks=None
):
    """Retrieval yapar ve LLM'e gönderilecek mesajları hazırlar.

    Dönen sözlükte `ready` False ise LLM hiç çağrılmamalıdır; `answer` alanı
    kullanıcıya gösterilecek hazır cevabı içerir (boş soru, filtre eşleşmemesi
    veya eşiğin altında kalan benzerlik).
    """
    if not question or not question.strip():
        return {
            "ready": False,
            "answer": "Lütfen bir soru yaz.",
            "sources": [],
            "below_threshold": False,
        }

    ranked = retrieve_for_question(question, chat_history, severities, sources)

    if not ranked:
        return {
            "ready": False,
            "answer": "Seçilen filtrelere uyan kayıt bulunamadı. Filtreleri "
            "genişletmeyi ya da `python scripts/ingest_data.py` ile veritabanını "
            "oluşturmayı dene.",
            "sources": [],
            "below_threshold": False,
        }

    # Eşiğin altındaki sonuçlarla LLM'i hiç çağırmıyoruz: hem uydurma riskini
    # kaynağında kesiyor hem de 15-20 saniyelik üretimi boşa harcamıyor.
    top_chunks = [c for c in ranked if c[0] >= MIN_SCORE]

    # "bunları detaylandır" gibi bir soru zaten önceki turda gösterilen
    # kayıtları kastediyor. Genişletilmiş sorgu seyreltildiği için skoru eşiğin
    # altına düşebiliyor (ölçülen vaka: 0.441 olan Apache sorusu "bunlari
    # detaylandir" eklenince 0.382'ye iniyordu ve meşru bir takip sorusu
    # reddediliyordu). Bu durumda önceki turun chunk'larına dönüyoruz.
    if not top_chunks and previous_chunks and needs_context(question):
        top_chunks = previous_chunks

    if not top_chunks:
        return {
            "ready": False,
            "answer": (
                "Bu soruyla ilgili bilgi veritabanında bulunamadı, bu yüzden cevap "
                f"üretmiyorum. En yakın kaydın benzerlik skoru {ranked[0][0]:.3f}, "
                f"eşik {MIN_SCORE:.2f}. Soruyu farklı ifade edebilir veya ilgili "
                "raporu yükleyebilirsin."
            ),
            "sources": [],
            "below_threshold": True,
        }

    context, source_list = _build_context(top_chunks)

    user_prompt = f"""Bağlam belgeler:
{context}

Soru: {question}

Lütfen bağlamdaki bilgilere dayanarak detaylı bir Türkçe yanıt ver."""

    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    if chat_history:
        # Bağlam sınırını zorlamamak için yalnızca son 3 turu taşı
        messages.extend(
            {"role": m["role"], "content": m["content"]} for m in chat_history[-6:]
        )
    messages.append({"role": "user", "content": user_prompt})

    return {
        "ready": True,
        "messages": messages,
        "sources": source_list,
        # Takip sorularında geri dönebilmek için seçilen chunk'ları da veriyoruz;
        # çağıran bunu bir sonraki turda `previous_chunks` olarak geçirir.
        "chunks": top_chunks,
        "below_threshold": False,
    }


def _apply_settings(chat_client):
    settings = chat_client.settings
    settings.max_tokens = MAX_TOKENS
    settings.temperature = TEMPERATURE
    if hasattr(settings, "top_p"):
        settings.top_p = 0.95
    if hasattr(settings, "frequency_penalty"):
        settings.frequency_penalty = FREQUENCY_PENALTY
    if hasattr(settings, "presence_penalty"):
        settings.presence_penalty = PRESENCE_PENALTY


def _describe_error(e):
    """Hata mesajını uydurmadan, gerçek tipiyle birlikte raporlar."""
    return (
        f"Model yanıt üretemedi.\n\n"
        f"Hata türü: `{type(e).__name__}`\n\n"
        f"Ayrıntı: {e}\n\n"
        "Aynı modeli kullanan başka bir işlem (ör. `scripts/ingest_data.py` veya "
        "ikinci bir uygulama penceresi) çalışıyorsa kapatıp tekrar dene."
    )


def stream_completion(messages):
    """Cevabı parça parça üretir; model kendini tekrar etmeye başlarsa erken durur.

    Streaming'in iki faydası var: kullanıcı ilk kelimeleri ~7 saniyede görür
    (tamamını beklemek ~20 saniye), ve döngüye giren cevaplarda üretimi
    tüketmeyi bırakarak beklemeyi kısaltırız.
    """
    _, chat_client, _ = get_manager_and_clients()
    _apply_settings(chat_client)

    guard = RepetitionGuard()
    try:
        for chunk in chat_client.complete_streaming_chat(messages):
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta.content
            if not delta:
                continue

            yield delta
            if guard.feed(delta):
                yield TRUNCATION_NOTE
                return
    except Exception as e:
        yield f"\n\n{_describe_error(e)}"


def answer_query(
    question, chat_history=None, severities=None, sources=None, previous_chunks=None
):
    """Soruyu yanıtlar. Streaming'i içeride tüketip tam cevabı döndürür."""
    prepared = prepare_query(question, chat_history, severities, sources, previous_chunks)
    if not prepared["ready"]:
        return {
            "answer": prepared["answer"],
            "sources": prepared["sources"],
            "below_threshold": prepared["below_threshold"],
        }

    answer = "".join(stream_completion(prepared["messages"])).strip()
    return {
        "answer": answer or "Cevap üretilemedi.",
        "sources": prepared["sources"],
        "below_threshold": False,
    }
