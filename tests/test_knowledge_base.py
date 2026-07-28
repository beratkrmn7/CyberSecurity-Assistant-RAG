"""Şema, göç, tekilleştirme ve yedekleme testleri.

Hepsi ağsız ve modelsiz: `src/knowledge_base.py` bilinçli olarak Foundry
SDK'sına bağımlı değil, tam da bu testler mümkün olsun diye.
"""

import hashlib
import json
import sqlite3

import pytest

from src import knowledge_base as kb

# Gerçek embedding 1024 boyutlu; testlerde uzunluğun bir önemi yok, JSON'a
# yazılıp geri okunabilmesi yeterli.
VECTOR = [0.1, 0.2, 0.3]

OLD_SCHEMA = """
    CREATE TABLE chunks (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        source     TEXT,
        source_id  TEXT,
        severity   TEXT,
        chunk_text TEXT,
        embedding  TEXT
    )
"""


@pytest.fixture
def conn(tmp_path):
    connection = kb.connect(str(tmp_path / "kb.db"))
    yield connection
    connection.close()


def _insert(connection, source, source_id, text="metin", **kwargs):
    return kb.insert_chunk(
        connection,
        source,
        source_id,
        kwargs.pop("severity", None),
        text,
        VECTOR,
        kwargs.pop("chunk_uid", kb.record_uid(source, source_id)),
        **kwargs,
    )


# ── Kimlik üretimi ───────────────────────────────────────────────
def test_record_uid_is_stable_and_source_scoped():
    assert kb.record_uid("nvd", "CVE-2024-0001") == "nvd::CVE-2024-0001"
    # Aynı CVE hem NVD hem KEV'de olabilir; ikisi ayrı chunk, ayrı kimlik.
    assert kb.record_uid("nvd", "CVE-2024-0001") != kb.record_uid("cisa-kev", "CVE-2024-0001")


def test_pdf_chunk_uid_depends_on_both_document_and_chunk():
    a = kb.pdf_chunk_uid("doc-a", "aynı metin")
    b = kb.pdf_chunk_uid("doc-b", "aynı metin")
    c = kb.pdf_chunk_uid("doc-a", "başka metin")

    assert a != b, "farklı belgelerdeki aynı metin ayrı kimlik almalı"
    assert a != c, "aynı belgedeki farklı metin ayrı kimlik almalı"
    assert a == kb.pdf_chunk_uid("doc-a", "aynı metin"), "kimlik kararlı olmalı"


def test_file_sha256_matches_hashlib(tmp_path):
    path = tmp_path / "belge.bin"
    payload = b"a" * 5000
    path.write_bytes(payload)

    assert kb.file_sha256(str(path)) == hashlib.sha256(payload).hexdigest()


# ── Şema ve göç ──────────────────────────────────────────────────
def test_init_db_creates_schema_and_is_idempotent(conn):
    first = kb.init_db(conn)
    assert first["created"] is True

    columns = {row[1] for row in conn.execute("PRAGMA table_info(chunks)")}
    assert {"source_type", "metadata", "chunk_uid", "doc_sha256", "created_at"} <= columns

    second = kb.init_db(conn)
    assert second["added_columns"] == []
    assert second["created"] is False


def test_migration_preserves_old_rows_and_adds_columns(tmp_path):
    """Eski şemadan gelen satırlar silinmemeli, kimliklendirilmeli."""
    path = str(tmp_path / "eski.db")
    old = sqlite3.connect(path)
    old.execute(OLD_SCHEMA)
    old.execute(
        "INSERT INTO chunks (source, source_id, severity, chunk_text, embedding) "
        "VALUES (?,?,?,?,?)",
        ("nvd", "CVE-2024-0001", "CRITICAL", "eski kayıt", json.dumps(VECTOR)),
    )
    old.commit()
    old.close()

    connection = kb.connect(path)
    try:
        report = kb.init_db(connection)

        assert report["created"] is False
        assert "chunk_uid" in report["added_columns"]
        assert report["backfilled"] == 1

        row = connection.execute(
            "SELECT source, severity, chunk_text, chunk_uid FROM chunks"
        ).fetchone()
        assert row[0] == "nvd"
        assert row[1] == "CRITICAL"
        assert row[2] == "eski kayıt"
        assert row[3] == "nvd::CVE-2024-0001"
    finally:
        connection.close()


def test_migration_backfills_pdf_rows_from_file_hash(tmp_path):
    """Diskteki PDF bulunabiliyorsa eski satırlar belge özetiyle kimliklenmeli."""
    reports = tmp_path / "reports"
    reports.mkdir()
    pdf = reports / "rapor.pdf"
    pdf.write_bytes(b"%PDF-1.4 sahte icerik")
    digest = kb.file_sha256(str(pdf))

    path = str(tmp_path / "eski.db")
    old = sqlite3.connect(path)
    old.execute(OLD_SCHEMA)
    old.execute(
        "INSERT INTO chunks (source, source_id, severity, chunk_text, embedding) "
        "VALUES (?,?,?,?,?)",
        ("rapor.pdf", "chunk_0", None, "rapor metni", json.dumps(VECTOR)),
    )
    old.commit()
    old.close()

    connection = kb.connect(path)
    try:
        kb.init_db(connection, reports_dir=str(reports))

        uid, doc_hash, source_type = connection.execute(
            "SELECT chunk_uid, doc_sha256, source_type FROM chunks"
        ).fetchone()

        assert uid == kb.pdf_chunk_uid(digest, "rapor metni")
        assert doc_hash == digest
        assert source_type == kb.SOURCE_TYPE_REPORT
        # Belge kaydı da oluşmalı, yoksa aynı PDF "yeni" sanılır.
        assert kb.document_row(connection, digest) is not None
    finally:
        connection.close()


def test_migration_removes_duplicate_rows_so_unique_index_can_be_built(tmp_path):
    path = str(tmp_path / "tekrarli.db")
    old = sqlite3.connect(path)
    old.execute(OLD_SCHEMA)
    for _ in range(3):
        old.execute(
            "INSERT INTO chunks (source, source_id, severity, chunk_text, embedding) "
            "VALUES (?,?,?,?,?)",
            ("nvd", "CVE-2024-0001", "HIGH", "aynı kayıt", json.dumps(VECTOR)),
        )
    old.commit()
    old.close()

    connection = kb.connect(path)
    try:
        report = kb.init_db(connection)
        assert report["removed_duplicates"] == 2
        assert kb.chunk_count(connection) == 1
    finally:
        connection.close()


# ── Tekilleştirme ────────────────────────────────────────────────
def test_insert_chunk_reports_duplicate_instead_of_inserting(conn):
    kb.init_db(conn)

    assert _insert(conn, "nvd", "CVE-2024-0001") is True
    assert _insert(conn, "nvd", "CVE-2024-0001") is False, "aynı kimlik ikinci kez eklenmemeli"
    assert kb.chunk_count(conn) == 1


def test_existing_uids_finds_known_identifiers(conn):
    kb.init_db(conn)
    _insert(conn, "nvd", "CVE-2024-0001")
    _insert(conn, "cisa-kev", "CVE-2024-0002")
    conn.commit()

    found = kb.existing_uids(
        conn, ["nvd::CVE-2024-0001", "cisa-kev::CVE-2024-0002", "nvd::CVE-2024-9999"]
    )
    assert found == {"nvd::CVE-2024-0001", "cisa-kev::CVE-2024-0002"}


def test_existing_uids_handles_more_than_one_query_batch(conn):
    """SQLite'ın bağlı değişken sınırı yüzünden sorgu parçalanıyor; sınır aşılmalı."""
    kb.init_db(conn)
    uids = [f"nvd::CVE-2024-{i:05d}" for i in range(1200)]
    for uid in uids:
        _insert(conn, "nvd", uid.split("::")[1])
    conn.commit()

    assert kb.existing_uids(conn, uids) == set(uids)


def test_metadata_and_source_type_round_trip(conn):
    kb.init_db(conn)
    metadata = {"cve_id": "CVE-2024-0001", "cwe": ["CWE-79"], "known_ransomware": True}
    _insert(
        conn, "cisa-kev", "CVE-2024-0001",
        source_type=kb.SOURCE_TYPE_KEV, metadata=metadata,
    )
    conn.commit()

    stored_type, stored_metadata = conn.execute(
        "SELECT source_type, metadata FROM chunks"
    ).fetchone()
    assert stored_type == kb.SOURCE_TYPE_KEV
    assert json.loads(stored_metadata) == metadata


# ── Sayımlar ─────────────────────────────────────────────────────
def test_counts_group_by_source_and_severity(conn):
    kb.init_db(conn)
    _insert(conn, "nvd", "CVE-1", severity="CRITICAL", source_type=kb.SOURCE_TYPE_NVD)
    _insert(conn, "nvd", "CVE-2", severity="HIGH", source_type=kb.SOURCE_TYPE_NVD)
    _insert(conn, "cisa-kev", "CVE-3", severity="CRITICAL", source_type=kb.SOURCE_TYPE_KEV)
    _insert(conn, "rapor.pdf", "chunk_0", source_type=kb.SOURCE_TYPE_REPORT)
    conn.commit()

    assert kb.counts_by_source(conn) == {"nvd": 2, "cisa-kev": 1, "rapor.pdf": 1}
    assert kb.counts_by_severity(conn) == {"CRITICAL": 2, "HIGH": 1, "NONE": 1}
    assert kb.counts_by_source_type(conn)[kb.SOURCE_TYPE_NVD] == 2


# ── Yedekleme / sıfırlama ────────────────────────────────────────
def test_backup_database_copies_with_timestamped_name(tmp_path):
    db_path = str(tmp_path / "knowledge_base.db")
    connection = kb.connect(db_path)
    kb.init_db(connection)
    _insert(connection, "nvd", "CVE-2024-0001")
    connection.commit()
    connection.close()

    backup = kb.backup_database(db_path, timestamp="20260727-173000")

    assert backup.endswith("knowledge_base.backup-20260727-173000.db")
    restored = sqlite3.connect(backup)
    try:
        assert restored.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 1
    finally:
        restored.close()


def test_backup_does_not_overwrite_an_existing_backup(tmp_path):
    db_path = str(tmp_path / "knowledge_base.db")
    (tmp_path / "knowledge_base.db").write_bytes(b"veri")

    first = kb.backup_database(db_path, timestamp="20260727-173000")
    second = kb.backup_database(db_path, timestamp="20260727-173000")

    assert first != second, "aynı saniyedeki ikinci yedek öncekini ezmemeli"


def test_backup_returns_none_when_there_is_nothing_to_back_up(tmp_path):
    assert kb.backup_database(str(tmp_path / "yok.db")) is None


def test_reset_database_backs_up_before_removing(tmp_path):
    db_path = str(tmp_path / "knowledge_base.db")
    connection = kb.connect(db_path)
    kb.init_db(connection)
    _insert(connection, "nvd", "CVE-2024-0001")
    connection.commit()
    connection.close()

    backup, removed = kb.reset_database(db_path, timestamp="20260727-173000")

    assert removed is True
    assert backup is not None
    assert not (tmp_path / "knowledge_base.db").exists()
    # Yedek gerçekten okunabilir olmalı — "yedek aldım" demek yetmez.
    restored = sqlite3.connect(backup)
    try:
        assert restored.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 1
    finally:
        restored.close()
