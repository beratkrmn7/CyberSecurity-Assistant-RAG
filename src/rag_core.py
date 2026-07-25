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


def trim_repetition(text, signature_words=6):
    """Model kendini tekrar etmeye başladığı noktadan itibaren cevabı kırpar.

    1.5B model, İngilizce bağlamdan Türkçe cevap üretirken zaman zaman aynı
    cümleyi token limiti dolana kadar tekrarlıyor. MAX_TOKENS ve TOP_K ayarları
    bunun sıklığını azalttı ama tamamen bitirmedi (bkz. README). Burada
    kullanıcıya ulaşan semptomu kesiyoruz: her cümlenin ilk `signature_words`
    kelimesi imza olarak alınır, aynı imza ikinci kez görüldüğünde cevap o
    noktada bitirilir.
    """
    if not text:
        return text

    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    if len(sentences) < 3:
        return text

    seen = Counter()
    kept = []
    truncated = False
    for sentence in sentences:
        words = re.findall(r"\w+", sentence.lower())
        signature = " ".join(words[:signature_words])
        if signature:
            seen[signature] += 1
            if seen[signature] > 1:
                truncated = True
                break
        kept.append(sentence)

    if not truncated or not kept:
        return text

    return " ".join(kept).rstrip() + "\n\n_(Cevap, model kendini tekrar etmeye başladığı için kısaltıldı.)_"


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
    """Takip sorularında ("bu teknikleri açıkla") konuyu koruyacak arama sorgusu üretir.

    Önceki *asistan cevabını* eklemek cazip görünür ama cevap 600 token'a kadar
    uzayabildiği için sorgu vektörünü sorunun kendisinden uzaklaştırır ve
    retrieval'i bozar. Bunun yerine son *kullanıcı sorusunun* kısa bir kısmını
    ekliyoruz: konu bilgisini taşır, vektörü seyreltmez.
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


def answer_query(question, chat_history=None, severities=None, sources=None):
    """Soruyu yanıtlar: ilgili chunk'ları bulur, bağlamla birlikte LLM'e sorar."""
    if not question or not question.strip():
        return {"answer": "Lütfen bir soru yaz.", "sources": [], "below_threshold": False}

    _, chat_client, _ = get_manager_and_clients()

    search_query = build_search_query(question, chat_history)
    ranked = get_top_chunks(search_query, severities=severities, sources=sources)

    if not ranked:
        return {
            "answer": "Seçilen filtrelere uyan kayıt bulunamadı. Filtreleri "
            "genişletmeyi ya da `python scripts/ingest_data.py` ile veritabanını "
            "oluşturmayı dene.",
            "sources": [],
            "below_threshold": False,
        }

    # Eşiğin altındaki sonuçlarla LLM'i hiç çağırmıyoruz: hem uydurma riskini
    # kaynağında kesiyor hem de 30-50 saniyelik üretimi boşa harcamıyor.
    top_chunks = [c for c in ranked if c[0] >= MIN_SCORE]
    if not top_chunks:
        return {
            "answer": (
                "Bu soruyla ilgili bilgi veritabanında bulunamadı, bu yüzden cevap "
                f"üretmiyorum. En yakın kaydın benzerlik skoru {ranked[0][0]:.3f}, "
                f"eşik {MIN_SCORE:.2f}. Soruyu farklı ifade edebilir veya ilgili "
                "raporu yükleyebilirsin."
            ),
            "sources": [],
            "below_threshold": True,
        }

    context, sources = _build_context(top_chunks)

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

    chat_client.settings.max_tokens = MAX_TOKENS
    chat_client.settings.temperature = TEMPERATURE
    if hasattr(chat_client.settings, "top_p"):
        chat_client.settings.top_p = 0.95
    if hasattr(chat_client.settings, "frequency_penalty"):
        chat_client.settings.frequency_penalty = FREQUENCY_PENALTY
    if hasattr(chat_client.settings, "presence_penalty"):
        chat_client.settings.presence_penalty = PRESENCE_PENALTY

    try:
        response = chat_client.complete_chat(messages)
        if getattr(response, "choices", None):
            answer = trim_repetition(response.choices[0].message.content or "") or "Cevap üretilemedi."
        else:
            answer = "Cevap üretilemedi."
    except Exception as e:
        if "cancel" in str(e).lower():
            answer = (
                "Model yanıt üretirken işlem iptal edildi veya zaman aşımına uğradı. "
                "Lütfen soruyu tekrar sor."
            )
        else:
            answer = f"Model yanıt verirken bir hata oluştu: {e}"

    return {"answer": answer, "sources": sources, "below_threshold": False}
