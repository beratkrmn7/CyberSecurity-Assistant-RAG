"""CVE ve PDF verilerini vektörleyip SQLite'a yazar."""

import json
import os
import sqlite3
import sys

# Betik `python scripts/ingest_data.py` ile çalıştırıldığında sys.path[0]
# scripts/ klasörü olur; `src` paketini bulabilmek için proje kökünü ekliyoruz.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv
from foundry_local_sdk import Configuration, FoundryLocalManager

from src.chunking import chunk_pdf

load_dotenv()

DB_PATH = os.getenv("DB_PATH", "knowledge_base.db")
EMBED_MODEL = os.getenv("EMBED_MODEL", "qwen3-embedding-0.6b")
APP_NAME = os.getenv("APP_NAME", "cybersec-rag-assistant")
REPORTS_DIR = "data/reports"
CVE_PATH = "data/cve_sample.json"


# ── Veritabanı kurulumu ──────────────────────────────────────────
def init_db(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS chunks (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            source     TEXT,   -- 'nvd' veya pdf dosya adı
            source_id  TEXT,   -- CVE-ID veya chunk_<n>
            severity   TEXT,   -- CRITICAL/HIGH/MEDIUM/LOW veya NULL (PDF)
            chunk_text TEXT,
            embedding  TEXT    -- JSON string olarak saklanan vektör
        )
        """
    )
    # Projenin ilk sürümünden kalan, artık kullanılmayan tablo
    conn.execute("DROP TABLE IF EXISTS documents")
    conn.commit()


# ── Embedding üretimi ────────────────────────────────────────────
def get_embedding(embed_client, text):
    return embed_client.generate_embedding(text).data[0].embedding


def insert_chunk(conn, source, source_id, severity, text, embedding):
    conn.execute(
        "INSERT INTO chunks (source, source_id, severity, chunk_text, embedding) "
        "VALUES (?,?,?,?,?)",
        (source, source_id, severity, text, json.dumps(embedding)),
    )


# ── CVE işleme ───────────────────────────────────────────────────
def ingest_cves(conn, embed_client):
    if not os.path.exists(CVE_PATH):
        print(f"UYARI: {CVE_PATH} bulunamadı. Önce `python scripts/fetch_nvd.py` çalıştır.")
        return 0

    with open(CVE_PATH, encoding="utf-8") as f:
        data = json.load(f)

    if isinstance(data, dict):
        vulns = data.get("vulnerabilities", [])
    elif isinstance(data, list):
        vulns = data
    else:
        vulns = []

    print(f"{len(vulns)} CVE işleniyor...")

    count = 0
    for item in vulns:
        # NVD 2.0 formatı kaydı "cve" altına sarar; eski yerel formatta düz gelir.
        cve = item.get("cve", item)
        cve_id = cve.get("id", cve.get("cve_id", "UNKNOWN"))

        descriptions = cve.get("descriptions", [])
        if descriptions:
            desc = next((d["value"] for d in descriptions if d.get("lang") == "en"), "")
        else:
            desc = cve.get("description", "")
        if not desc:
            continue

        severity = cve.get("severity")
        metrics = cve.get("metrics", {})
        for key in ("cvssMetricV31", "cvssMetricV30", "cvssMetricV2"):
            if metrics.get(key):
                severity = metrics[key][0].get("cvssData", {}).get("baseSeverity", severity)
                break

        chunk_text = f"CVE ID: {cve_id}\nSeverity: {severity}\n\n{desc}"
        insert_chunk(conn, "nvd", cve_id, severity, chunk_text, get_embedding(embed_client, chunk_text))
        count += 1

    conn.commit()
    print(f"CVE ingestion tamamlandı ({count} kayıt).")
    return count


# ── PDF işleme ───────────────────────────────────────────────────
def ingest_pdfs(conn, embed_client):
    if not os.path.exists(REPORTS_DIR):
        os.makedirs(REPORTS_DIR, exist_ok=True)
        print(f"'{REPORTS_DIR}' klasörü oluşturuldu. PDF'leri buraya ekle.")
        return 0

    pdf_files = [f for f in os.listdir(REPORTS_DIR) if f.lower().endswith(".pdf")]
    if not pdf_files:
        print(f"'{REPORTS_DIR}' klasöründe PDF bulunamadı.")
        return 0

    total = 0
    for pdf_file in pdf_files:
        print(f"PDF işleniyor: {pdf_file}")
        chunks = chunk_pdf(os.path.join(REPORTS_DIR, pdf_file))
        print(f"  {len(chunks)} chunk oluşturuldu.")

        for i, chunk in enumerate(chunks):
            insert_chunk(
                conn, pdf_file, f"chunk_{i}", None, chunk, get_embedding(embed_client, chunk)
            )
        conn.commit()
        total += len(chunks)
        print(f"  '{pdf_file}' tamamlandı.")
    return total


# ── Ana akış ─────────────────────────────────────────────────────
def main():
    print("Model yükleniyor...")
    config = Configuration(app_name=APP_NAME)
    try:
        FoundryLocalManager.initialize(config)
    except Exception:
        pass
    manager = FoundryLocalManager.instance

    embed_model = manager.catalog.get_model(EMBED_MODEL)
    embed_model.load()
    embed_client = embed_model.get_embedding_client()

    conn = sqlite3.connect(DB_PATH)
    try:
        init_db(conn)

        # Betik idempotent olsun diye her çalıştırmada sıfırdan doldurulur
        conn.execute("DELETE FROM chunks")
        conn.commit()
        print("Veritabanı temizlendi.")

        ingest_cves(conn, embed_client)
        ingest_pdfs(conn, embed_client)

        total = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        print(f"\nTamamlandı. Toplam chunk: {total}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
