"""Bilgi tabanı şeması, göç (migration) ve tekilleştirme (dedup) katmanı.

Bu modül bilinçli olarak Foundry SDK'sına **bağımlı değil**: şema, kimlik
üretimi ve tekilleştirme kuralları model yüklemeden test edilebilmeli. Embedding
üretimi çağırana bırakılır (`scripts/ingest_data.py`, `src/rag_core.py`).

## Tekilleştirme kimliği (`chunk_uid`)

Her chunk'ın kararlı bir kimliği var ve tablo üzerinde UNIQUE indeks duruyor.
Böylece "aynı girdiyle tekrar ingest" satır sayısını artırmıyor — kontrol
uygulama kodunda değil, veritabanı kısıtında.

* **Yapısal kayıtlar** (NVD, KEV, ATT&CK): `<source>::<source_id>`.
  Kaynak sistemin kendi kimliği zaten kararlı (CVE-2024-1234, G0032, T1566).
* **PDF chunk'ları**: `pdf::<belge sha256>::<chunk sha256>`.
  Dosya adı kararlı bir kimlik **değil** — aynı rapor farklı adla yüklenebilir,
  ya da aynı ad altındaki dosya değişebilir. İçerik özeti ikisini de çözer.

## Belge kaydı (`documents`)

PDF'ler ayrıca sha256'sıyla `documents` tablosuna yazılır. Aynı dosya ikinci kez
yüklendiğinde chunk'ları hiç üretmeden "duplicate" cevabı dönebiliyoruz; yoksa
her yüklemede PDF baştan parçalanır ve boşuna embedding hesaplanırdı.

Var olan sütunlar (`source`, `source_id`, `severity`, `chunk_text`, `embedding`)
olduğu gibi korunur: `src/rag_core.py` tam olarak bu beşini okuyor.
"""

import hashlib
import json
import os
import shutil
import sqlite3
import time
from datetime import datetime, timezone

# Şemanın kaç kez değiştiğini takip eder. Göç idempotent olduğu için bu değer
# yalnızca teşhis amaçlı ("veritabanı hangi sürümden geldi") tutuluyor.
SCHEMA_VERSION = 2

# `chunks` tablosuna sonradan eklenen sütunlar. Var olan veritabanları bu
# sütunlar olmadan oluşturuldu; göç sırasında teker teker eklenir.
_ADDED_COLUMNS = (
    ("source_type", "TEXT"),
    ("metadata", "TEXT"),
    ("chunk_uid", "TEXT"),
    ("doc_sha256", "TEXT"),
    ("created_at", "TEXT"),
)

# Kaynak türleri. `source` alanı serbest metin (PDF'lerde dosya adı) olduğu için
# kategori bazlı filtreleme ve değerlendirme bu alandan yapılır.
SOURCE_TYPE_NVD = "nvd-cve"
SOURCE_TYPE_KEV = "cisa-kev"
SOURCE_TYPE_ATTACK = "mitre-attack"
SOURCE_TYPE_REPORT = "report-pdf"


def utc_now():
    """ISO-8601, saniye çözünürlüğünde UTC zaman damgası."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# ── Kimlik üretimi ───────────────────────────────────────────────
def record_uid(source, source_id):
    """Yapısal kayıtlar için kararlı chunk kimliği."""
    return f"{source}::{source_id}"


def text_sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def pdf_chunk_uid(doc_sha256, chunk_text):
    """PDF chunk'ı için kimlik: belge özeti + chunk metni özeti.

    Chunk sırası (`chunk_0`, `chunk_1`) kimliğe **girmiyor**. Parçalama
    parametreleri değişirse sıra kayar ama aynı metin aynı kimliği alır.
    """
    return f"pdf::{doc_sha256}::{text_sha256(chunk_text)}"


def file_sha256(path, block_size=1 << 20):
    """Dosyanın SHA-256 özeti. Büyük PDF'leri belleğe almadan okur."""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(block_size), b""):
            digest.update(block)
    return digest.hexdigest()


# ── Şema ─────────────────────────────────────────────────────────
def _existing_columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _table_exists(conn, table):
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def init_db(conn, reports_dir=None):
    """Şemayı oluşturur ve eski veritabanlarını geriye dönük uyumlu şekilde göç ettirir.

    Var olan satırlar **silinmez**. Eksik sütunlar eklenir, `chunk_uid` geriye
    doldurulur ve UNIQUE indeks ondan sonra kurulur.

    `reports_dir` verilirse eski PDF satırlarının belge özeti diskteki dosyadan
    hesaplanır; böylece aynı PDF tekrar yüklendiğinde tekilleştirme çalışır.
    Dosya artık yoksa satır dosya adı üzerinden kimliklendirilir (elde başka
    kanıt yok) ve bu dürüstçe böyle kalır.

    Dönen sözlük göçün ne yaptığını raporlar.
    """
    report = {"created": False, "added_columns": [], "backfilled": 0, "removed_duplicates": 0}

    fresh = not _table_exists(conn, "chunks")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS chunks (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            source      TEXT,   -- 'nvd', 'cisa-kev', 'mitre-attack-group' veya PDF adı
            source_id   TEXT,   -- CVE-ID, ATT&CK ID veya chunk_<n>
            severity    TEXT,   -- CRITICAL/HIGH/MEDIUM/LOW veya NULL
            chunk_text  TEXT,
            embedding   TEXT,   -- JSON string olarak saklanan vektör
            source_type TEXT,   -- 'nvd-cve' / 'cisa-kev' / 'mitre-attack' / 'report-pdf'
            metadata    TEXT,   -- JSON: CVSS, CWE, referanslar, ATT&CK ilişkileri ...
            chunk_uid   TEXT,   -- tekilleştirme anahtarı (UNIQUE)
            doc_sha256  TEXT,   -- yalnızca PDF chunk'larında
            created_at  TEXT
        )
        """
    )
    report["created"] = fresh

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS documents (
            sha256      TEXT PRIMARY KEY,
            name        TEXT,
            source_type TEXT,
            chunk_count INTEGER,
            ingested_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS kb_meta (
            key   TEXT PRIMARY KEY,
            value TEXT
        )
        """
    )

    existing = _existing_columns(conn, "chunks")
    for name, sql_type in _ADDED_COLUMNS:
        if name not in existing:
            conn.execute(f"ALTER TABLE chunks ADD COLUMN {name} {sql_type}")
            report["added_columns"].append(name)

    if not fresh:
        report["backfilled"] = _backfill_uids(conn, reports_dir)
        report["removed_duplicates"] = _drop_uid_duplicates(conn)

    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_chunks_uid ON chunks(chunk_uid)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_chunks_source ON chunks(source)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_chunks_source_type ON chunks(source_type)")

    conn.execute(
        "INSERT INTO kb_meta (key, value) VALUES ('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()
    return report


def _backfill_uids(conn, reports_dir):
    """`chunk_uid`'i olmayan eski satırları kimliklendirir. Güncellenen satır sayısını döndürür."""
    rows = conn.execute(
        "SELECT id, source, source_id, chunk_text FROM chunks WHERE chunk_uid IS NULL"
    ).fetchall()
    if not rows:
        return 0

    # Aynı PDF'in özeti satır başına bir kez değil, dosya başına bir kez hesaplanır.
    doc_hashes = {}

    def _doc_hash(source):
        if source in doc_hashes:
            return doc_hashes[source]
        digest = None
        if reports_dir and source.lower().endswith(".pdf"):
            path = os.path.join(reports_dir, source)
            if os.path.exists(path):
                digest = file_sha256(path)
        doc_hashes[source] = digest
        return digest

    updates = []
    for row_id, source, source_id, chunk_text in rows:
        digest = _doc_hash(source or "")
        if digest and chunk_text:
            uid = pdf_chunk_uid(digest, chunk_text)
            updates.append((uid, digest, SOURCE_TYPE_REPORT, row_id))
        else:
            # Belge özeti çıkarılamadı: kaynak adı + kayıt kimliği elde kalan
            # tek kararlı çift. Uydurma bir özet üretmiyoruz.
            uid = record_uid(source or "unknown", source_id or f"row_{row_id}")
            source_type = SOURCE_TYPE_REPORT if (source or "").lower().endswith(".pdf") else None
            updates.append((uid, None, source_type, row_id))

    conn.executemany(
        "UPDATE chunks SET chunk_uid = ?, doc_sha256 = ?, "
        "source_type = COALESCE(source_type, ?) WHERE id = ?",
        updates,
    )

    # Özeti hesaplanabilen PDF'ler belge kaydına da geçirilir, yoksa aynı dosya
    # yeniden yüklendiğinde "yeni belge" sanılır.
    for source, digest in doc_hashes.items():
        if not digest:
            continue
        count = conn.execute(
            "SELECT COUNT(*) FROM chunks WHERE source = ?", (source,)
        ).fetchone()[0]
        register_document(conn, digest, source, SOURCE_TYPE_REPORT, count)

    return len(updates)


def _drop_uid_duplicates(conn):
    """UNIQUE indeks kurulabilsin diye aynı kimlikli fazla satırları siler.

    En küçük `id` korunur. Bu bir onarım adımı: aynı kimlik zaten aynı içerik
    demek, dolayısıyla bilgi kaybı yok — ama kaç satır düştüğü raporlanır.
    """
    cursor = conn.execute(
        "DELETE FROM chunks WHERE chunk_uid IS NOT NULL AND id NOT IN ("
        "  SELECT MIN(id) FROM chunks WHERE chunk_uid IS NOT NULL GROUP BY chunk_uid"
        ")"
    )
    return cursor.rowcount or 0


# ── Yazma ────────────────────────────────────────────────────────
def insert_chunk(
    conn,
    source,
    source_id,
    severity,
    chunk_text,
    embedding,
    chunk_uid,
    source_type=None,
    metadata=None,
    doc_sha256=None,
):
    """Chunk'ı ekler. Kimlik zaten varsa hiçbir şey yazmaz ve False döner."""
    cursor = conn.execute(
        "INSERT OR IGNORE INTO chunks "
        "(source, source_id, severity, chunk_text, embedding, source_type, metadata, "
        " chunk_uid, doc_sha256, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            source,
            source_id,
            severity,
            chunk_text,
            json.dumps(embedding),
            source_type,
            json.dumps(metadata, ensure_ascii=False) if metadata is not None else None,
            chunk_uid,
            doc_sha256,
            utc_now(),
        ),
    )
    return cursor.rowcount > 0


def existing_uids(conn, uids):
    """Verilen kimliklerden veritabanında zaten bulunanları döndürür.

    Embedding hesaplamadan **önce** çağrılır: tekrarlanan ingest'in maliyetini
    sıfıra indiren asıl adım bu. UNIQUE indeks yalnızca son savunma hattı.
    """
    found = set()
    uids = list(uids)
    # SQLite'ın bağlı değişken sayısı sınırlı; sorguyu parçalayarak çalıştırıyoruz.
    for i in range(0, len(uids), 500):
        batch = uids[i : i + 500]
        placeholders = ",".join("?" * len(batch))
        rows = conn.execute(
            f"SELECT chunk_uid FROM chunks WHERE chunk_uid IN ({placeholders})", batch
        )
        found.update(r[0] for r in rows)
    return found


def document_row(conn, sha256):
    """Belge daha önce ingest edilmişse kaydını döndürür, yoksa None."""
    return conn.execute(
        "SELECT sha256, name, source_type, chunk_count, ingested_at FROM documents "
        "WHERE sha256 = ?",
        (sha256,),
    ).fetchone()


def document_chunk_count(conn, sha256):
    """Belgeye ait, veritabanında **gerçekten duran** chunk sayısı.

    `documents.chunk_count` bundan doldurulur. Tek bir çalıştırmada eklenen
    sayıyı yazmak, yarıda kalmış bir kurulum sürdürüldüğünde toplamı olduğundan
    az gösteriyordu.
    """
    return conn.execute(
        "SELECT COUNT(*) FROM chunks WHERE doc_sha256 = ?", (sha256,)
    ).fetchone()[0]


def delete_stale_document_chunks(conn, sha256, keep_uids):
    """Belgeye ait olup güncel parçalamada karşılığı olmayan satırları siler.

    Yarıda kesilen bir ingest, `documents` kaydı yazılmadan chunk bırakır. Araya
    bir parçalama değişikliği girerse bu satırların kimliği artık hiçbir güncel
    chunk'la eşleşmez: tekilleştirme onları görmez, hiçbir adım silmez ve eski
    metinler arama sonuçlarında durmaya devam eder. Silinen satır sayısını
    döndürür.
    """
    keep = set(keep_uids)
    stale = [
        row[0]
        for row in conn.execute(
            "SELECT chunk_uid FROM chunks WHERE doc_sha256 = ?", (sha256,)
        )
        if row[0] not in keep
    ]
    if not stale:
        return 0

    removed = 0
    for i in range(0, len(stale), 500):
        batch = stale[i : i + 500]
        placeholders = ",".join("?" * len(batch))
        cursor = conn.execute(
            f"DELETE FROM chunks WHERE chunk_uid IN ({placeholders})", batch
        )
        removed += cursor.rowcount or 0
    return removed


def register_document(conn, sha256, name, source_type, chunk_count):
    conn.execute(
        "INSERT INTO documents (sha256, name, source_type, chunk_count, ingested_at) "
        "VALUES (?,?,?,?,?) "
        "ON CONFLICT(sha256) DO UPDATE SET name = excluded.name, "
        "chunk_count = excluded.chunk_count, ingested_at = excluded.ingested_at",
        (sha256, name, source_type, chunk_count, utc_now()),
    )


# ── Sayımlar ─────────────────────────────────────────────────────
def chunk_count(conn):
    return conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]


def counts_by_source(conn):
    return dict(
        conn.execute(
            "SELECT COALESCE(source, '?'), COUNT(*) FROM chunks GROUP BY source ORDER BY 2 DESC"
        ).fetchall()
    )


def counts_by_source_type(conn):
    return dict(
        conn.execute(
            "SELECT COALESCE(source_type, 'unknown'), COUNT(*) FROM chunks "
            "GROUP BY source_type ORDER BY 2 DESC"
        ).fetchall()
    )


def counts_by_severity(conn):
    return dict(
        conn.execute(
            "SELECT COALESCE(severity, 'NONE'), COUNT(*) FROM chunks "
            "GROUP BY severity ORDER BY 2 DESC"
        ).fetchall()
    )


# ── Yedekleme / sıfırlama ────────────────────────────────────────
def backup_database(db_path, timestamp=None):
    """Veritabanını `<ad>.backup-<zaman>.db` olarak kopyalar; yolu döndürür.

    Dosya yoksa None döner — sıfırdan kurulumda yedeklenecek bir şey yok.
    """
    if not os.path.exists(db_path):
        return None

    stamp = timestamp or time.strftime("%Y%m%d-%H%M%S")
    base, _ = os.path.splitext(db_path)
    backup_path = f"{base}.backup-{stamp}.db"

    # Aynı saniyede iki kez sıfırlanırsa önceki yedek ezilmesin.
    suffix = 1
    while os.path.exists(backup_path):
        backup_path = f"{base}.backup-{stamp}-{suffix}.db"
        suffix += 1

    shutil.copy2(db_path, backup_path)
    return backup_path


def reset_database(db_path, timestamp=None):
    """Yedek alır ve veritabanını siler. (yedek yolu, silindi mi) döndürür.

    Dosyayı silmek `DELETE FROM chunks`'a tercih ediliyor: şema da sıfırlanır ve
    yarım kalmış bir göçten miras kalan sütun/indeks kalmaz.
    """
    backup_path = backup_database(db_path, timestamp)
    removed = False
    if os.path.exists(db_path):
        os.remove(db_path)
        removed = True
        # WAL açıkken yan dosyalar kalırsa yeni veritabanı eski sayfaları geri
        # oynatabilir; sıfırlamanın gerçekten sıfırlaması için onlar da gider.
        for extra in (db_path + "-wal", db_path + "-shm"):
            if os.path.exists(extra):
                os.remove(extra)
    return backup_path, removed


def connect(db_path):
    """Yazma işlemleri için ayarlanmış bağlantı.

    WAL, ingest sırasında okuma yapan bir sürecin (ör. açık kalmış sunucu)
    yazarı kilitlememesi için. `busy_timeout`, aynı anda iki yazar olduğunda
    saniyeler içinde "database is locked" ile düşmek yerine beklemek için.
    """
    conn = sqlite3.connect(db_path, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn
