"""Ingest'in idempotent, tekilleştirilmiş ve güvenli olduğunun testleri.

Model **yüklenmiyor**: embedding istemcisi sahte ve `load_embedding_client`
yönlendiriliyor, dolayısıyla `foundry_local_sdk` hiç çağrılmıyor. Ağ da yok.
"""

import json
import shutil
from pathlib import Path

import pytest

from scripts import ingest_data
from src import knowledge_base as kb

FIXTURE_PDF = Path(__file__).parent / "fixtures" / "sample-report.pdf"


# ── Sahte embedding ──────────────────────────────────────────────
class FakeEmbedding:
    def __init__(self, index, embedding):
        self.index = index
        self.embedding = embedding


class FakeResponse:
    def __init__(self, data):
        self.data = data


class FakeEmbeddingClient:
    """Deterministik, kısa vektörler üretir ve kaç çağrı geldiğini sayar.

    Gerçek modelin yerine geçmesi yeterli: ingest tarafı vektörün *içeriğine*
    değil, yalnızca saklanabilir olmasına bakıyor.
    """

    def __init__(self, batch=True):
        self.batch = batch
        self.calls = 0
        self.texts = []

    def _vector(self, text):
        self.texts.append(text)
        return [float(len(text) % 7), 0.5, -0.25]

    def generate_embedding(self, text):
        self.calls += 1
        return FakeResponse([FakeEmbedding(0, self._vector(text))])

    def generate_embeddings(self, texts):
        if not self.batch:
            raise RuntimeError("toplu embedding desteklenmiyor")
        self.calls += 1
        # Sıra bilerek ters çevriliyor: kod `index` alanına göre sıralamalı.
        items = [FakeEmbedding(i, self._vector(t)) for i, t in enumerate(texts)]
        return FakeResponse(list(reversed(items)))


@pytest.fixture
def embedder():
    return ingest_data.Embedder(FakeEmbeddingClient(), batch_size=4)


@pytest.fixture
def conn(tmp_path):
    connection = kb.connect(str(tmp_path / "kb.db"))
    kb.init_db(connection)
    yield connection
    connection.close()


def _chunks(count, source="nvd"):
    return [
        {
            "source": source,
            "source_id": f"CVE-2026-{i:05d}",
            "severity": "HIGH",
            "source_type": kb.SOURCE_TYPE_NVD,
            "text": f"CVE ID: CVE-2026-{i:05d}\nSeverity: HIGH\n\nÖrnek açıklama {i}.",
            "metadata": {"cve_id": f"CVE-2026-{i:05d}", "cvss_score": 7.5},
            "uid": kb.record_uid(source, f"CVE-2026-{i:05d}"),
        }
        for i in range(count)
    ]


# ── Embedder ─────────────────────────────────────────────────────
def test_embedder_uses_batch_calls_and_keeps_vector_order(embedder):
    texts = ["bir", "iki uzun metin", "üç"]

    vectors = embedder.embed_many(texts)

    assert len(vectors) == 3
    assert embedder.client.calls == 1, "üç metin tek toplu çağrıda gitmeli"
    # Sahte istemci sonuçları ters sırada döndürüyor; `index` ile düzeltilmeli.
    assert vectors == [[float(len(t) % 7), 0.5, -0.25] for t in texts]


def test_embedder_falls_back_to_single_calls_when_batching_fails():
    client = FakeEmbeddingClient(batch=False)
    embedder = ingest_data.Embedder(client, batch_size=4)

    vectors = embedder.embed_many(["bir", "iki"])

    assert len(vectors) == 2
    assert client.calls == 2, "toplu çağrı düşünce teke inilmeli"


def test_dry_run_embedder_refuses_to_produce_vectors():
    embedder = ingest_data.Embedder(ingest_data.NullEmbeddingClient())

    with pytest.raises(RuntimeError, match="dry-run"):
        embedder.embed_many(["metin"])


# ── Embedding dayanıklılığı ──────────────────────────────────────
# Gerçek kurulumda Foundry Local uzun metinlerde isteği "Operation was
# cancelled" ile iptal etti; tekil çağrı yolunda hata yakalama olmadığı için
# 45 dakikalık ingest tamamen düştü. Aynı metin sonraki denemede başarılıydı.

class FlakyEmbeddingClient(FakeEmbeddingClient):
    """İlk `fail_times` tekil çağrıda patlar, sonra düzelir."""

    def __init__(self, fail_times):
        super().__init__(batch=False)
        self.fail_times = fail_times
        self.single_calls = 0

    def generate_embedding(self, text):
        self.single_calls += 1
        if self.single_calls <= self.fail_times:
            raise RuntimeError("Operation was cancelled")
        return super().generate_embedding(text)


class BrokenEmbeddingClient:
    """Tekil embedding her zaman başarısız — kalıcı arıza."""

    def generate_embedding(self, text):
        raise RuntimeError("Operation was cancelled")


def test_embedder_retries_a_transient_failure():
    client = FlakyEmbeddingClient(fail_times=2)
    embedder = ingest_data.Embedder(client, batch_size=4, attempts=3, retry_delay=0)

    vectors = embedder.embed_many(["metin"])

    assert vectors == [[float(len("metin") % 7), 0.5, -0.25]]
    assert embedder.failures == [], "başarıya ulaşan metin arıza sayılmamalı"


def test_embedder_skips_the_chunk_when_every_attempt_fails():
    embedder = ingest_data.Embedder(
        BrokenEmbeddingClient(), batch_size=4, attempts=2, retry_delay=0
    )

    vectors = embedder.embed_many(["bir", "iki"])

    assert vectors == [None, None], "vektörlenemeyen metnin yerinde None durmalı"
    assert len(embedder.failures) == 2, "atlanan chunk'lar sessizce kaybolmamalı"


def test_unembeddable_chunks_are_counted_and_never_inserted(conn):
    embedder = ingest_data.Embedder(
        BrokenEmbeddingClient(), batch_size=4, attempts=1, retry_delay=0
    )

    stats = ingest_data.ingest_chunks(conn, embedder, _chunks(3), "NVD CVE")

    assert stats["inserted"] == 0
    assert stats["failed"] == 3
    assert kb.chunk_count(conn) == 0, "vektörsüz satır yazılmamalı"


def test_one_bad_chunk_does_not_stop_the_rest(conn):
    """Tek bir arızalı chunk bütün kurulumu düşürmemeli."""
    client = FlakyEmbeddingClient(fail_times=2)
    embedder = ingest_data.Embedder(client, batch_size=2, attempts=2, retry_delay=0)

    stats = ingest_data.ingest_chunks(conn, embedder, _chunks(4), "NVD CVE")

    assert stats["failed"] == 1
    assert stats["inserted"] == 3
    assert kb.chunk_count(conn) == 3


# ── Yapısal kayıtların idempotentliği ────────────────────────────
def test_repeated_ingest_does_not_increase_row_count(conn, embedder):
    chunks = _chunks(10)

    first = ingest_data.ingest_chunks(conn, embedder, chunks, "NVD CVE")
    count_after_first = kb.chunk_count(conn)

    second = ingest_data.ingest_chunks(conn, embedder, chunks, "NVD CVE")

    assert first["inserted"] == 10
    assert first["duplicates"] == 0
    assert second["inserted"] == 0
    assert second["duplicates"] == 10, "tekrar durumu açıkça raporlanmalı"
    assert kb.chunk_count(conn) == count_after_first == 10


def test_repeated_ingest_skips_embedding_for_known_records(conn, embedder):
    chunks = _chunks(8)
    ingest_data.ingest_chunks(conn, embedder, chunks, "NVD CVE")
    calls_after_first = embedder.client.calls

    ingest_data.ingest_chunks(conn, embedder, chunks, "NVD CVE")

    assert embedder.client.calls == calls_after_first, (
        "değişmemiş kayıtlar için yeniden embedding hesaplanmamalı"
    )


def test_ingest_adds_only_the_new_records(conn, embedder):
    ingest_data.ingest_chunks(conn, embedder, _chunks(5), "NVD CVE")

    stats = ingest_data.ingest_chunks(conn, embedder, _chunks(8), "NVD CVE")

    assert stats["inserted"] == 3
    assert stats["duplicates"] == 5
    assert kb.chunk_count(conn) == 8


def test_generated_chunk_metadata_is_stored(conn, embedder):
    ingest_data.ingest_chunks(conn, embedder, _chunks(1), "NVD CVE")

    source, source_id, severity, source_type, metadata = conn.execute(
        "SELECT source, source_id, severity, source_type, metadata FROM chunks"
    ).fetchone()

    assert source == "nvd"
    assert source_id == "CVE-2026-00000"
    assert severity == "HIGH"
    assert source_type == kb.SOURCE_TYPE_NVD
    assert json.loads(metadata)["cvss_score"] == 7.5


# ── PDF tekilleştirmesi ──────────────────────────────────────────
def test_pdf_ingest_is_idempotent_via_document_hash(conn, embedder, tmp_path):
    pdf = tmp_path / "rapor.pdf"
    shutil.copy(FIXTURE_PDF, pdf)

    first = ingest_data.ingest_pdf_file(conn, embedder, str(pdf))
    second = ingest_data.ingest_pdf_file(conn, embedder, str(pdf))

    assert first["inserted"] > 0
    assert first["document_seen"] is False
    assert second["document_seen"] is True, "aynı belge ikinci kez ayrıştırılmamalı"
    assert second["inserted"] == 0
    assert second["duplicates"] == first["inserted"], (
        "atlanan chunk sayısı raporlanmalı; '0 tekrar' demek tekilleştirmeyi gizler"
    )
    assert kb.chunk_count(conn) == first["inserted"]


def test_document_record_counts_every_row_not_only_the_new_ones(conn, embedder, tmp_path):
    """Yarıda kalmış bir kurulum sürdürülünce belge kaydı eksik saymamalı.

    Kurulum PDF'in ortasında kesilirse chunk'lar yazılmış ama `documents`
    kaydı yazılmamış olur. Devam edildiğinde yalnızca *yeni* satırlar eklenir;
    belge kaydına o sayı yazılırsa bir sonraki çalıştırma "atlanan chunk"
    sayısını olduğundan az raporlar.
    """
    pdf = tmp_path / "rapor.pdf"
    shutil.copy(FIXTURE_PDF, pdf)

    ingest_data.ingest_pdf_file(conn, embedder, str(pdf))
    rows = kb.chunk_count(conn)
    # Yarıda kesilmiş kurulumu taklit et: satırlar dursun, belge kaydı gitsin.
    conn.execute("DELETE FROM documents")
    conn.commit()

    resumed = ingest_data.ingest_pdf_file(conn, embedder, str(pdf))

    assert resumed["inserted"] == 0, "var olan satırlar yeniden vektörlenmemeli"
    assert kb.document_row(conn, resumed["sha256"])[3] == rows


def test_stale_rows_from_an_older_chunking_are_removed(conn, embedder, tmp_path):
    """Parçalama değişmişse eski satırlar ortada kalmamalı.

    Kimlik metnin özetinden türediği için parçalama değişince eski satırlar
    hiçbir güncel kimlikle eşleşmez: tekilleştirme onları görmez ve silinmezse
    eski metinler arama sonuçlarında durmaya devam eder.
    """
    pdf = tmp_path / "rapor.pdf"
    shutil.copy(FIXTURE_PDF, pdf)
    digest = kb.file_sha256(str(pdf))

    kb.insert_chunk(
        conn, "rapor.pdf", "chunk_0", None, "eski parçalamadan kalan metin", [0.1],
        f"pdf::{digest}::eskihash", source_type=kb.SOURCE_TYPE_REPORT, doc_sha256=digest,
    )
    conn.commit()

    stats = ingest_data.ingest_pdf_file(conn, embedder, str(pdf))

    assert stats["removed_stale"] == 1
    remaining = [
        row[0]
        for row in conn.execute(
            "SELECT chunk_text FROM chunks WHERE doc_sha256 = ?", (digest,)
        )
    ]
    assert "eski parçalamadan kalan metin" not in remaining
    assert kb.document_row(conn, digest)[3] == len(remaining)


def test_same_pdf_content_under_a_different_name_is_still_deduplicated(conn, embedder, tmp_path):
    """Tekilleştirme dosya adına değil içeriğe bakmalı."""
    first_path = tmp_path / "rapor.pdf"
    second_path = tmp_path / "rapor-kopya.pdf"
    shutil.copy(FIXTURE_PDF, first_path)
    shutil.copy(FIXTURE_PDF, second_path)

    first = ingest_data.ingest_pdf_file(conn, embedder, str(first_path))
    second = ingest_data.ingest_pdf_file(conn, embedder, str(second_path))

    assert second["document_seen"] is True
    assert kb.chunk_count(conn) == first["inserted"]


def test_different_pdf_content_is_ingested_separately(conn, embedder, tmp_path):
    original = tmp_path / "rapor.pdf"
    shutil.copy(FIXTURE_PDF, original)
    ingest_data.ingest_pdf_file(conn, embedder, str(original))

    changed = tmp_path / "baska.pdf"
    changed.write_bytes(FIXTURE_PDF.read_bytes() + b"\n% ek yorum\n")

    stats = ingest_data.ingest_pdf_file(conn, embedder, str(changed))

    assert stats["document_seen"] is False, "içerik değiştiyse belge yeni sayılmalı"


def test_pdf_chunk_limit_is_applied(conn, embedder, tmp_path):
    pdf = tmp_path / "rapor.pdf"
    shutil.copy(FIXTURE_PDF, pdf)

    stats = ingest_data.ingest_pdf_file(conn, embedder, str(pdf), max_chunks=1)

    assert stats["total"] == 1
    assert kb.chunk_count(conn) == 1


def test_pdf_chunks_carry_document_hash_and_source_type(conn, embedder, tmp_path):
    pdf = tmp_path / "rapor.pdf"
    shutil.copy(FIXTURE_PDF, pdf)
    digest = kb.file_sha256(str(pdf))

    ingest_data.ingest_pdf_file(conn, embedder, str(pdf))

    source, source_type, doc_hash, uid = conn.execute(
        "SELECT source, source_type, doc_sha256, chunk_uid FROM chunks LIMIT 1"
    ).fetchone()

    assert source == "rapor.pdf"
    assert source_type == kb.SOURCE_TYPE_REPORT
    assert doc_hash == digest
    assert uid.startswith(f"pdf::{digest}::")


# ── Okunamayan PDF ───────────────────────────────────────────────
# `data/reports/` klasörüne elle ya da arayüzden dosya konabiliyor. Tek bir
# bozuk dosya 45 dakikalık vektörlemeyi çöpe atmamalı — ama sessizce de
# geçilmemeli, yoksa bilgi tabanının eksik olduğunu kimse fark etmez.

def test_unreadable_pdf_is_skipped_without_aborting_the_run(conn, embedder, tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "bozuk.pdf").write_bytes(b"%PDF-1.7\nbu dosya bozuk")
    shutil.copy(FIXTURE_PDF, reports / "saglam.pdf")

    totals = ingest_data.ingest_pdfs(conn, embedder, str(reports))

    assert totals["unreadable"] == 1
    assert totals["inserted"] > 0, "sağlam dosya yine ingest edilmeli"
    assert totals["files"] == 2


def test_unreadable_pdf_makes_the_exit_code_non_zero(tmp_path, monkeypatch, capsys):
    """Eksik kurulum çıkış koduna yansımalı; iş akışı bunu görebilmeli."""
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "bozuk.pdf").write_bytes(b"%PDF-1.7\nbozuk")

    monkeypatch.setattr(ingest_data, "load_embedding_client", lambda: FakeEmbeddingClient())

    kod = ingest_data.main([
        "--db", str(tmp_path / "kb.db"),
        "--reports-dir", str(reports),
        "--skip-nvd", "--skip-kev", "--skip-attack",
    ])

    assert kod == 1
    assert "okunamadığı için atlanan PDF: 1" in capsys.readouterr().err


def test_extract_pdf_text_raises_a_typed_error(tmp_path):
    """Çağıranların PyPDF2'yi import etmesi gerekmemeli."""
    from src.chunking import PdfExtractionError, extract_pdf_text

    bozuk = tmp_path / "bozuk.pdf"
    bozuk.write_bytes(b"%PDF-1.7 bozuk")

    with pytest.raises(PdfExtractionError):
        extract_pdf_text(str(bozuk))


def test_missing_file_is_not_reported_as_a_broken_pdf(tmp_path):
    """"dosya yok" ile "dosya bozuk" farklı sorunlar; tip de farklı kalmalı."""
    from src.chunking import extract_pdf_text

    with pytest.raises(OSError):
        extract_pdf_text(str(tmp_path / "yok.pdf"))


# ── Arayüzden yükleme (server /api/upload) ───────────────────────
def test_repeated_web_upload_creates_no_duplicate_chunks(tmp_path, monkeypatch):
    """Aynı PDF arayüzden iki kez yüklenince chunk'lar tekrarlanmamalı."""
    from src import rag_core

    reports = tmp_path / "reports"
    reports.mkdir()
    pdf = reports / "yuklenen.pdf"
    shutil.copy(FIXTURE_PDF, pdf)

    db_path = str(tmp_path / "kb.db")
    monkeypatch.setattr(rag_core, "DB_PATH", db_path)
    monkeypatch.setattr(rag_core.runtime, "get_embedding_client", lambda: FakeEmbeddingClient())

    first = rag_core.ingest_single_pdf(str(pdf))
    second = rag_core.ingest_single_pdf(str(pdf))

    assert first["added"] > 0
    assert first["duplicate_document"] is False
    assert second["added"] == 0
    assert second["duplicate_document"] is True, "tekrar durumu açıkça bildirilmeli"
    assert second["duplicates"] == first["added"], "kaç chunk atlandığı bildirilmeli"

    connection = kb.connect(db_path)
    try:
        assert kb.chunk_count(connection) == first["added"]
    finally:
        connection.close()


def test_web_upload_reports_the_document_hash(tmp_path, monkeypatch):
    from src import rag_core

    pdf = tmp_path / "yuklenen.pdf"
    shutil.copy(FIXTURE_PDF, pdf)

    monkeypatch.setattr(rag_core, "DB_PATH", str(tmp_path / "kb.db"))
    monkeypatch.setattr(rag_core.runtime, "get_embedding_client", lambda: FakeEmbeddingClient())

    result = rag_core.ingest_single_pdf(str(pdf))

    assert result["sha256"] == kb.file_sha256(str(pdf))
    assert result["total"] == result["added"] + result["duplicates"]


# ── Veri dosyalarının okunması ───────────────────────────────────
def test_load_cve_records_reads_the_normalized_format(tmp_path, monkeypatch):
    path = tmp_path / "cve.json"
    path.write_text(
        json.dumps({"source": "nvd", "cves": [{"cve_id": "CVE-2026-00001", "description": "x"}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(ingest_data, "CVE_PATH", str(path))

    records = ingest_data.load_cve_records()

    assert [r["cve_id"] for r in records] == ["CVE-2026-00001"]


def test_load_cve_records_still_reads_the_old_raw_nvd_format(tmp_path, monkeypatch):
    """Eski `fetch_nvd.py` ham NVD JSON'u yazıyordu; o dosyalar çalışmaya devam etmeli."""
    path = tmp_path / "cve.json"
    path.write_text(
        json.dumps(
            {
                "vulnerabilities": [
                    {
                        "cve": {
                            "id": "CVE-2026-00002",
                            "vulnStatus": "Analyzed",
                            "descriptions": [{"lang": "en", "value": "Eski biçim kaydı."}],
                            "metrics": {
                                "cvssMetricV31": [
                                    {
                                        "type": "Primary",
                                        "cvssData": {"baseSeverity": "HIGH", "baseScore": 7.5},
                                    }
                                ]
                            },
                        }
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(ingest_data, "CVE_PATH", str(path))

    records = ingest_data.load_cve_records()

    assert records[0]["cve_id"] == "CVE-2026-00002"
    assert records[0]["severity"] == "HIGH"


def test_load_cve_records_returns_empty_when_the_file_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest_data, "CVE_PATH", str(tmp_path / "yok.json"))
    assert ingest_data.load_cve_records() == []


# ── Uçtan uca: execute() ─────────────────────────────────────────
@pytest.fixture
def data_files(tmp_path, monkeypatch):
    """Küçük ama gerçekçi veri dosyaları hazırlar ve yollarını yönlendirir."""
    cve_path = tmp_path / "cve.json"
    cve_path.write_text(
        json.dumps(
            {
                "cves": [
                    {
                        "cve_id": "CVE-2026-00001",
                        "description": "Apache HTTP Server uzaktan kod çalıştırma zafiyeti.",
                        "severity": "CRITICAL",
                        "cvss_score": 9.8,
                        "cwe": ["CWE-94"],
                        "vendors": ["apache"],
                        "products": ["http_server"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    kev_path = tmp_path / "kev.json"
    kev_path.write_text(
        json.dumps(
            {
                "vulnerabilities": [
                    {
                        "cve_id": "CVE-2026-00001",
                        "vendor_project": "Apache",
                        "product": "HTTP Server",
                        "vulnerability_name": "Apache RCE",
                        "short_description": "Vahşi doğada istismar edildi.",
                        "date_added": "2026-01-01",
                        "due_date": "2026-01-15",
                        "required_action": "Yamayı uygula.",
                        "known_ransomware_campaign_use": "Known",
                        "notes": "https://example.invalid/a",
                        "cwes": ["CWE-94"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    attack_path = tmp_path / "attack.json"
    attack_path.write_text(
        json.dumps(
            {
                "groups": [
                    {
                        "attack_id": "G0032",
                        "name": "Lazarus Group",
                        "aliases": ["HIDDEN COBRA"],
                        "description": "Kuzey Kore bağlantılı tehdit grubu.",
                        "url": "https://attack.mitre.org/groups/G0032",
                    }
                ],
                "techniques": [
                    {
                        "attack_id": "T1566.001",
                        "name": "Spearphishing Attachment",
                        "description": "Zararlı ek içeren e-posta.",
                        "tactics": ["initial-access"],
                    }
                ],
                "software": [],
                "campaigns": [],
                "relationships": [
                    {
                        "source_attack_id": "G0032",
                        "source_name": "Lazarus Group",
                        "source_aliases": ["HIDDEN COBRA"],
                        "relationship_type": "uses",
                        "target_attack_id": "T1566.001",
                        "target_name": "Spearphishing Attachment",
                        "target_kind": "technique",
                        "description": "Grup bu tekniği kullandı.",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    reports = tmp_path / "reports"
    reports.mkdir()
    shutil.copy(FIXTURE_PDF, reports / "rapor.pdf")

    monkeypatch.setattr(ingest_data, "CVE_PATH", str(cve_path))
    monkeypatch.setattr(ingest_data, "KEV_PATH", str(kev_path))
    monkeypatch.setattr(ingest_data, "ATTACK_PATH", str(attack_path))
    monkeypatch.setattr(ingest_data, "load_embedding_client", lambda: FakeEmbeddingClient())
    return {"reports": str(reports), "db": str(tmp_path / "knowledge_base.db")}


def _args(data_files, *extra):
    return ingest_data.build_parser().parse_args(
        ["--db", data_files["db"], "--reports-dir", data_files["reports"], *extra]
    )


def test_full_ingest_then_identical_rerun_adds_nothing(data_files):
    first = ingest_data.execute(_args(data_files))
    total_after_first = first["counts"]["total"]

    second = ingest_data.execute(_args(data_files))

    assert total_after_first > 0
    assert second["counts"]["total"] == total_after_first, "ikinci çalıştırma büyütmemeli"

    inserted = sum(s["inserted"] for s in second["sources"].values())
    inserted += second["pdfs"]["inserted"]
    assert inserted == 0

    duplicates = sum(s["duplicates"] for s in second["sources"].values())
    assert duplicates > 0, "tekrar sayısı raporlanmalı"


def test_ingest_records_every_source_type(data_files):
    summary = ingest_data.execute(_args(data_files))
    by_type = summary["counts"]["by_source_type"]

    assert by_type[kb.SOURCE_TYPE_NVD] == 1
    assert by_type[kb.SOURCE_TYPE_KEV] == 1
    assert by_type[kb.SOURCE_TYPE_ATTACK] == 3, "grup + teknik + ilişki chunk'ı"
    assert by_type[kb.SOURCE_TYPE_REPORT] > 0


def test_kev_chunk_inherits_severity_from_the_matching_nvd_record(data_files):
    ingest_data.execute(_args(data_files))

    connection = kb.connect(data_files["db"])
    try:
        severity = connection.execute(
            "SELECT severity FROM chunks WHERE source = 'cisa-kev'"
        ).fetchone()[0]
    finally:
        connection.close()

    assert severity == "CRITICAL"


def test_incremental_run_keeps_previously_uploaded_documents(data_files):
    """Artımlı ingest arayüzden eklenmiş kayıtları silmemeli."""
    ingest_data.execute(_args(data_files))

    connection = kb.connect(data_files["db"])
    try:
        kb.insert_chunk(
            connection, "elle-yuklenen.pdf", "chunk_0", None, "kullanıcının yüklediği metin",
            [0.1, 0.2], "pdf::elle::0", source_type=kb.SOURCE_TYPE_REPORT,
        )
        connection.commit()
    finally:
        connection.close()

    ingest_data.execute(_args(data_files))

    connection = kb.connect(data_files["db"])
    try:
        remaining = connection.execute(
            "SELECT COUNT(*) FROM chunks WHERE source = 'elle-yuklenen.pdf'"
        ).fetchone()[0]
    finally:
        connection.close()

    assert remaining == 1, "artımlı çalıştırma mevcut kayıtları silmemeli"


def test_reset_backs_up_the_existing_database(data_files, tmp_path):
    ingest_data.execute(_args(data_files))

    summary = ingest_data.execute(_args(data_files, "--reset"))

    backups = list(tmp_path.glob("knowledge_base.backup-*.db"))
    assert len(backups) == 1, "sıfırlamadan önce yedek alınmalı"
    assert summary["backup"] == str(backups[0])
    assert summary["counts"]["total"] > 0


def test_reset_replaces_the_database_only_after_a_successful_build(data_files, monkeypatch):
    ingest_data.execute(_args(data_files))

    connection = kb.connect(data_files["db"])
    try:
        original_total = kb.chunk_count(connection)
    finally:
        connection.close()

    class Boom:
        def generate_embedding(self, text):
            raise RuntimeError("embedding servisi çöktü")

        def generate_embeddings(self, texts):
            raise RuntimeError("embedding servisi çöktü")

    monkeypatch.setattr(ingest_data, "load_embedding_client", Boom)
    monkeypatch.setattr(ingest_data, "DEFAULT_RETRY_DELAY", 0)

    # Tek tük chunk atlanması tolere ediliyor ama *hiçbiri* vektörlenemiyorsa
    # bu bir arıza: çalışan veritabanı boş bir dosyayla değiştirilmemeli.
    with pytest.raises(RuntimeError, match="çöktü"):
        ingest_data.execute(_args(data_files, "--reset"))

    # Hedef veritabanı dokunulmadan kalmalı, yarım bir dosya bırakılmamalı.
    connection = kb.connect(data_files["db"])
    try:
        assert kb.chunk_count(connection) == original_total
    finally:
        connection.close()

    leftovers = list(Path(data_files["db"]).parent.glob("*.building-*"))
    assert leftovers == [], "yarım kalan geçici veritabanı silinmeli"


def test_a_single_unembeddable_chunk_does_not_abort_the_build(data_files, monkeypatch):
    """Bir chunk vektörlenemezse kurulum sürmeli — ama eksiklik raporlanmalı.

    Gerçek kurulumda tek bir uzun chunk'ın SDK tarafından iptal edilmesi
    45 dakikalık ingest'i tamamen düşürüyordu.
    """
    failing_text = {"count": 0}

    class OneBadChunk(FakeEmbeddingClient):
        def __init__(self):
            super().__init__(batch=False)

        def generate_embedding(self, text):
            if "G0032" in text:
                failing_text["count"] += 1
                raise RuntimeError("Operation was cancelled")
            return super().generate_embedding(text)

    monkeypatch.setattr(ingest_data, "load_embedding_client", OneBadChunk)
    monkeypatch.setattr(ingest_data, "DEFAULT_RETRY_DELAY", 0)

    summary = ingest_data.execute(_args(data_files, "--reset"))

    assert failing_text["count"] > 1, "geçici arıza sayılıp yeniden denenmeli"
    assert summary["embedding_failures"], "atlanan chunk sessizce kaybolmamalı"
    assert summary["counts"]["total"] > 0, "diğer kaynaklar yine de kurulmalı"


def test_dry_run_writes_nothing_and_loads_no_model(data_files, monkeypatch):
    def _never(*args, **kwargs):
        raise AssertionError("--dry-run sırasında model yüklenmemeli")

    monkeypatch.setattr(ingest_data, "load_embedding_client", _never)

    summary = ingest_data.execute(_args(data_files, "--dry-run"))

    assert summary["counts"]["total"] == 0
    assert all(s["inserted"] == 0 for s in summary["sources"].values())
    assert summary["sources"]["NVD CVE"]["total"] == 1, "sayım yine de yapılmalı"


def test_skip_flags_exclude_sources(data_files):
    summary = ingest_data.execute(
        _args(data_files, "--skip-kev", "--skip-attack", "--skip-pdfs")
    )

    assert "CISA KEV" not in summary["sources"]
    assert "MITRE ATT&CK" not in summary["sources"]
    assert summary["pdfs"] is None
    assert summary["counts"]["total"] == 1
