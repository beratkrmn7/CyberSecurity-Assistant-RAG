import json, sqlite3, os, numpy as np, re
from dotenv import load_dotenv
from foundry_local_sdk import Configuration, FoundryLocalManager
import PyPDF2

load_dotenv()

DB_PATH     = os.getenv("DB_PATH", "knowledge_base.db")
EMBED_MODEL = os.getenv("EMBED_MODEL", "qwen3-embedding-0.6b")
REPORTS_DIR = "data/reports"
CVE_PATH    = "data/cve_sample.json"

# ── Veritabanı kurulumu ──────────────────────────────────────────
def init_db(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS chunks (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            source    TEXT,        -- 'nvd' veya pdf dosya adı
            source_id TEXT,        -- CVE-ID veya pdf_sayfa_no
            severity  TEXT,        -- CRITICAL/HIGH/MEDIUM/LOW veya NULL
            chunk_text TEXT,
            embedding  TEXT        -- JSON string olarak saklanır
        )
    """)
    conn.commit()

# ── Embedding üretimi ────────────────────────────────────────────
def get_embedding(embed_client, text):
    vector_result = embed_client.generate_embedding(text)
    return vector_result.data[0].embedding

# ── CVE işleme ───────────────────────────────────────────────────
def ingest_cves(conn, embed_client):
    if not os.path.exists(CVE_PATH):
        print(f"UYARI: {CVE_PATH} bulunamadı. Önce 00_fetch_nvd_data.py çalıştır.")
        return

    with open(CVE_PATH, encoding="utf-8") as f:
        data = json.load(f)

    vulns = []
    if isinstance(data, dict):
        vulns = data.get("vulnerabilities", [])
    elif isinstance(data, list):
        vulns = data
        
    print(f"{len(vulns)} CVE işleniyor...")

    for item in vulns:
        # NVD formatı: item.get("cve", {})
        # Eski formatımız: item (doğrudan cve bilgileri)
        cve = item.get("cve", item)
        cve_id = cve.get("id", cve.get("cve_id", "UNKNOWN"))

        # Description
        descriptions = cve.get("descriptions", [])
        if descriptions:
            desc = next((d["value"] for d in descriptions if d.get("lang") == "en"), "")
        else:
            desc = cve.get("description", "")
            
        if not desc:
            continue

        # CVSS severity
        metrics = cve.get("metrics", {})
        severity = cve.get("severity", None) # Eski json'dan geliyorsa
        
        for key in ["cvssMetricV31", "cvssMetricV30", "cvssMetricV2"]:
            if key in metrics and metrics[key]:
                severity = metrics[key][0].get("cvssData", {}).get("baseSeverity", severity)
                break

        chunk_text = f"CVE ID: {cve_id}\nSeverity: {severity}\n\n{desc}"
        embedding  = get_embedding(embed_client, chunk_text)

        conn.execute(
            "INSERT INTO chunks (source, source_id, severity, chunk_text, embedding) VALUES (?,?,?,?,?)",
            ("nvd", cve_id, severity, chunk_text, json.dumps(embedding))
        )

    conn.commit()
    print(f"CVE ingestion tamamlandı.")

# ── PDF işleme ───────────────────────────────────────────────────
def smart_chunk_text(text, max_words=150, overlap_words=30):
    """
    Metni cümle bazında gruplayarak böler. Cümleleri ortadan kesmemeye çalışır.
    Eğer bir cümle çok uzun değilse bütünlüğünü korur.
    """
    sentences = re.split(r'(?<=[.!?])\s+', text.replace('\n', ' '))
    
    chunks = []
    current_chunk_sentences = []
    current_word_count = 0
    
    for sentence in sentences:
        sentence = sentence.strip()
        if not sentence:
            continue
            
        words = sentence.split()
        word_count = len(words)
        
        if current_word_count + word_count <= max_words:
            current_chunk_sentences.append(sentence)
            current_word_count += word_count
        else:
            if current_chunk_sentences:
                chunks.append(" ".join(current_chunk_sentences))
            
            # overlap mantığı: son birkaç cümleyi sakla
            overlap_sentences = []
            overlap_count = 0
            for s in reversed(current_chunk_sentences):
                s_words = len(s.split())
                if overlap_count + s_words <= overlap_words:
                    overlap_sentences.insert(0, s)
                    overlap_count += s_words
                else:
                    break
                    
            current_chunk_sentences = overlap_sentences + [sentence]
            current_word_count = sum(len(s.split()) for s in current_chunk_sentences)

    if current_chunk_sentences:
        chunks.append(" ".join(current_chunk_sentences))
        
    return chunks

def ingest_pdfs(conn, embed_client):
    if not os.path.exists(REPORTS_DIR):
        os.makedirs(REPORTS_DIR, exist_ok=True)
        print(f"'{REPORTS_DIR}' klasörü oluşturuldu. PDF'leri buraya ekle.")
        return

    pdf_files = [f for f in os.listdir(REPORTS_DIR) if f.lower().endswith(".pdf")]
    if not pdf_files:
        print(f"'{REPORTS_DIR}' klasöründe PDF bulunamadı.")
        return

    for pdf_file in pdf_files:
        pdf_path = os.path.join(REPORTS_DIR, pdf_file)
        print(f"PDF işleniyor: {pdf_file}")

        with open(pdf_path, "rb") as f:
            reader = PyPDF2.PdfReader(f)
            full_text = ""
            for page in reader.pages:
                full_text += page.extract_text() + "\n"

        chunks = smart_chunk_text(full_text, max_words=150, overlap_words=30)
        print(f"  {len(chunks)} chunk oluşturuldu.")

        for i, chunk in enumerate(chunks):
            if len(chunk.strip()) < 50:   # Boş/çok kısa chunk'ları atla
                continue
            embedding = get_embedding(embed_client, chunk)
            conn.execute(
                "INSERT INTO chunks (source, source_id, severity, chunk_text, embedding) VALUES (?,?,?,?,?)",
                (pdf_file, f"chunk_{i}", None, chunk, json.dumps(embedding))
            )

        conn.commit()
        print(f"  '{pdf_file}' tamamlandı.")

# ── Ana akış ─────────────────────────────────────────────────────
def main():
    print("Model yükleniyor...")
    config = Configuration(app_name="cybersec-rag-assistant")
    try:
        FoundryLocalManager.initialize(config)
    except Exception:
        pass
    manager = FoundryLocalManager.instance
    
    # Doğru API çağrısı
    embed_model = manager.catalog.get_model(EMBED_MODEL)
    embed_model.load()
    embed_client = embed_model.get_embedding_client()

    conn = sqlite3.connect(DB_PATH)
    init_db(conn)

    # Eski verileri temizle (yeniden çalıştırma için)
    conn.execute("DELETE FROM chunks")
    conn.commit()
    print("Veritabanı temizlendi.")

    ingest_cves(conn, embed_client)
    ingest_pdfs(conn, embed_client)

    total = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    print(f"\nTamamlandı. Toplam chunk: {total}")
    conn.close()

if __name__ == "__main__":
    main()
