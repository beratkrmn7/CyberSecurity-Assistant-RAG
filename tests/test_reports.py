"""PDF rapor indiricisinin doğrulama kurallarının testleri (ağsız)."""

import json

import pytest

from scripts import download_public_reports as dpr
from src import http_fetch

PDF_BODY = b"%PDF-1.7\n" + b"x" * (dpr.MIN_BYTES + 100)
HTML_ERROR_PAGE = b"<html><head><title>Access Denied</title></head><body>403</body></html>"


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    def _forbidden(*args, **kwargs):
        raise AssertionError("test sırasında gerçek ağ çağrısı yapıldı")

    monkeypatch.setattr(http_fetch.requests, "get", _forbidden)


class FakeResponse:
    def __init__(self, body=b"", content_type="application/pdf", status_code=200, length=None):
        self.status_code = status_code
        self.content = body
        declared = len(body) if length is None else length
        self.headers = {"Content-Type": content_type, "Content-Length": str(declared)}
        self.closed = False

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i : i + chunk_size]

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, response):
        self.response = response

    def get(self, url, params=None, headers=None, timeout=None, stream=False):
        return self.response


# ── Yanıt doğrulama ──────────────────────────────────────────────
def test_validate_accepts_a_real_pdf_response():
    assert dpr.validate_response(FakeResponse(PDF_BODY)) is None


def test_validate_accepts_octet_stream():
    """Bazı sunucular PDF'i application/octet-stream olarak etiketliyor."""
    response = FakeResponse(PDF_BODY, content_type="application/octet-stream")
    assert dpr.validate_response(response) is None


def test_validate_rejects_html_content_type():
    problem = dpr.validate_response(FakeResponse(HTML_ERROR_PAGE, content_type="text/html"))
    assert problem is not None
    assert "içerik tipi" in problem


def test_validate_rejects_files_larger_than_the_limit():
    problem = dpr.validate_response(FakeResponse(PDF_BODY, length=dpr.MAX_BYTES + 1))

    assert problem is not None
    assert "çok büyük" in problem


def test_validate_rejects_suspiciously_small_files():
    problem = dpr.validate_response(FakeResponse(b"%PDF-1.7 kisa", length=200))

    assert problem is not None
    assert "çok küçük" in problem


# ── Gövde doğrulama ──────────────────────────────────────────────
def test_download_rejects_html_disguised_as_pdf(tmp_path):
    """Content-Type doğru olsa bile gövde PDF değilse indirme reddedilmeli."""
    session = FakeSession(FakeResponse(HTML_ERROR_PAGE * 200, content_type="application/pdf"))
    report = {
        "filename": "sahte.pdf",
        "title": "Sahte",
        "publisher": "Test",
        "url": "https://example.invalid/a.pdf",
        "topics": [],
    }

    with pytest.raises(http_fetch.FetchError, match="PDF değil"):
        dpr.download_report(report, reports_dir=str(tmp_path), session=session)

    assert list(tmp_path.glob("*")) == [], "başarısız indirme dosya bırakmamalı"


def test_download_aborts_when_the_body_exceeds_the_limit(tmp_path):
    """Content-Length yalan söylerse bile yazarken sınır uygulanmalı."""
    limit = dpr.MIN_BYTES + 5000
    # Sunucu makul bir boyut bildiriyor ama gövde çok daha büyük geliyor:
    # başlığa güvenmek yetmez, akış sırasında da sayılmalı.
    body = b"%PDF-1.7\n" + b"x" * (limit * 2)
    session = FakeSession(FakeResponse(body, length=dpr.MIN_BYTES + 100))
    report = {
        "filename": "buyuk.pdf",
        "title": "Büyük",
        "publisher": "Test",
        "url": "https://example.invalid/a.pdf",
        "topics": [],
    }

    with pytest.raises(http_fetch.FetchError, match="sınırını aştı"):
        dpr.download_report(report, reports_dir=str(tmp_path), max_bytes=limit, session=session)

    assert list(tmp_path.glob("*")) == []


def test_successful_download_records_hash_and_size(tmp_path):
    session = FakeSession(FakeResponse(PDF_BODY))
    report = {
        "filename": "rapor.pdf",
        "title": "Örnek Rapor",
        "publisher": "Örnek Kurum",
        "url": "https://example.invalid/rapor.pdf",
        "topics": ["ransomware"],
    }

    entry = dpr.download_report(report, reports_dir=str(tmp_path), session=session)

    assert entry["filename"] == "rapor.pdf"
    assert entry["title"] == "Örnek Rapor"
    assert entry["publisher"] == "Örnek Kurum"
    assert entry["url"] == "https://example.invalid/rapor.pdf"
    assert entry["topics"] == ["ransomware"]
    assert entry["bytes"] == len(PDF_BODY)
    assert len(entry["sha256"]) == 64
    assert entry["retrieved_at"].endswith("+00:00")
    assert (tmp_path / "rapor.pdf").read_bytes() == PDF_BODY
    assert list(tmp_path.glob("*.part-*")) == [], "geçici dosya kalmamalı"


# ── Manifest ─────────────────────────────────────────────────────
def test_manifest_is_written_with_every_required_field(tmp_path, monkeypatch):
    monkeypatch.setattr(
        dpr,
        "REPORTS",
        (
            {
                "filename": "rapor.pdf",
                "title": "Örnek Rapor",
                "publisher": "Örnek Kurum",
                "url": "https://example.invalid/rapor.pdf",
                "topics": ["zero-day"],
            },
        ),
    )
    monkeypatch.setattr(dpr, "get", lambda url, **kwargs: FakeResponse(PDF_BODY))

    code = dpr.main(["--reports-dir", str(tmp_path)])

    assert code == 0
    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    entry = manifest["reports"][0]
    assert set(entry) >= {
        "url", "publisher", "title", "retrieved_at", "sha256", "filename", "bytes",
    }
    assert manifest["count"] == 1


def test_failed_download_is_reported_and_does_not_stop_the_others(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        dpr,
        "REPORTS",
        (
            {"filename": "kotu.pdf", "title": "Kötü", "publisher": "X",
             "url": "https://example.invalid/kotu.pdf", "topics": []},
            {"filename": "iyi.pdf", "title": "İyi", "publisher": "Y",
             "url": "https://example.invalid/iyi.pdf", "topics": []},
        ),
    )

    def fake_get(url, **kwargs):
        if "kotu" in url:
            raise http_fetch.FetchError("HTTP 403")
        return FakeResponse(PDF_BODY)

    monkeypatch.setattr(dpr, "get", fake_get)

    code = dpr.main(["--reports-dir", str(tmp_path)])
    output = capsys.readouterr()

    assert code == 0, "bir rapor indiyse çalışma başarılı sayılmalı"
    assert "BAŞARISIZ" in output.out + output.err
    assert (tmp_path / "iyi.pdf").exists(), "başarısızlık diğer indirmeyi durdurmamalı"

    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert [r["filename"] for r in manifest["reports"]] == ["iyi.pdf"]


def test_already_downloaded_reports_are_skipped(tmp_path, monkeypatch):
    report = {
        "filename": "rapor.pdf", "title": "Örnek", "publisher": "X",
        "url": "https://example.invalid/rapor.pdf", "topics": [],
    }
    monkeypatch.setattr(dpr, "REPORTS", (report,))
    monkeypatch.setattr(dpr, "get", lambda url, **kwargs: FakeResponse(PDF_BODY))

    dpr.main(["--reports-dir", str(tmp_path)])

    def _forbidden(url, **kwargs):
        raise AssertionError("var olan rapor yeniden indirilmemeli")

    monkeypatch.setattr(dpr, "get", _forbidden)
    assert dpr.main(["--reports-dir", str(tmp_path)]) == 0


def test_load_manifest_tolerates_a_corrupt_file(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text("{bozuk", encoding="utf-8")

    assert dpr.load_manifest(str(path)) == {}


# ── Rapor listesi ────────────────────────────────────────────────
def test_report_list_is_well_formed_and_uses_https():
    assert 6 <= len(dpr.REPORTS) <= 10, "görev tanımı 6-10 rapor istiyor"

    filenames = [r["filename"] for r in dpr.REPORTS]
    assert len(set(filenames)) == len(filenames), "dosya adları benzersiz olmalı"

    for report in dpr.REPORTS:
        assert report["url"].startswith("https://"), report["url"]
        assert report["filename"].endswith(".pdf")
        assert report["title"] and report["publisher"]
        assert report["topics"], f"{report['filename']} konu etiketi taşımalı"


def test_report_list_covers_every_required_topic():
    """Görev tanımındaki altı konu başlığı da temsil edilmeli."""
    topics = {topic for report in dpr.REPORTS for topic in report["topics"]}

    for required in ("lazarus", "ransomware", "zero-day", "windows", "apache", "phishing"):
        assert required in topics, f"'{required}' konusunu kapsayan rapor yok"
