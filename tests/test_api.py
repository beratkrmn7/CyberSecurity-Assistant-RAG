"""FastAPI uç noktalarının testleri.

Model gerektiren yollar (asıl soru-cevap akışı) burada değil
`test_retrieval.py` içinde sınanıyor; burada HTTP sözleşmesi, hata kodları ve
dosya adı temizleme test ediliyor.
"""

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from server import _safe_pdf_name, app

client = TestClient(app)


# ── Statik sunum ─────────────────────────────────────────────────

def test_ana_sayfa_servis_ediliyor():
    r = client.get("/")
    assert r.status_code == 200
    assert "<title>" in r.text


@pytest.mark.parametrize("path", ["/static/style.css", "/static/app.js"])
def test_statik_dosyalar_servis_ediliyor(path):
    assert client.get(path).status_code == 200


def test_arayuz_harici_kaynak_istemiyor():
    """Çevrimdışı çalışma gereksinimi: CDN, uzak font veya uzak görsel olmamalı.

    Ham "http" araması yanıltıcı olurdu: SVG'lerdeki
    `xmlns="http://www.w3.org/2000/svg"` bir ağ isteği değil, XML ad alanı
    tanımlayıcısıdır ve çevrimdışıyken de geçerlidir. Bu yüzden gerçekten
    kaynak yükleyen kalıplar aranıyor.
    """
    varliklar = {
        "index.html": client.get("/").text,
        "style.css": client.get("/static/style.css").text,
        "app.js": client.get("/static/app.js").text,
    }
    yukleyen_kaliplar = (
        'src="http', "src='http",
        'href="http', "href='http",
        "url(http", "url('http", 'url("http',
        "@import",
    )

    for ad, icerik in varliklar.items():
        for kalip in yukleyen_kaliplar:
            assert kalip not in icerik, f"{ad} harici kaynak yüklüyor: {kalip}"


# ── /api/meta ────────────────────────────────────────────────────

def test_meta_beklenen_alanlari_dondurur():
    data = client.get("/api/meta").json()
    for alan in ("chunks", "severities", "sources", "min_score",
                 "top_k", "chat_model", "embed_model"):
        assert alan in data, f"'{alan}' alanı eksik"
    assert isinstance(data["severities"], list)
    assert isinstance(data["sources"], list)


def test_meta_model_yuklemez():
    """Sayfa açılışı bloke olmamalı; /api/meta yalnızca diski okur."""
    import time

    basladi = time.monotonic()
    assert client.get("/api/meta").status_code == 200
    assert time.monotonic() - basladi < 10, "meta çağrısı model yüklüyor olabilir"


# ── Hata yolları ─────────────────────────────────────────────────

@pytest.mark.parametrize("payload", [{"question": ""}, {"question": "   "}, {}])
def test_bos_soru_400_doner(payload):
    assert client.post("/api/ask", json=payload).status_code == 400
    assert client.post("/api/score", json=payload).status_code == 400


# ── Dosya adı temizleme ──────────────────────────────────────────

@pytest.mark.parametrize(
    "ham,beklenen",
    [
        ("rapor.pdf", "rapor.pdf"),
        ("../../../evil.pdf", "evil.pdf"),
        ("..\\..\\windows\\sys.pdf", "sys.pdf"),
        ("C:/Windows/x.pdf", "x.pdf"),
        ("/etc/passwd.pdf", "passwd.pdf"),
        ("Lazarus Report v2.PDF", "Lazarus Report v2.PDF"),
        ("a b(1).pdf", "a b(1).pdf"),
    ],
)
def test_dosya_adi_dizin_gecisine_karsi_temizlenir(ham, beklenen):
    assert _safe_pdf_name(ham) == beklenen


@pytest.mark.parametrize("ham", ["kotu.exe", "", ".pdf", "rapor.pdf.exe", "arsiv.zip"])
def test_pdf_olmayan_dosya_reddedilir(ham):
    with pytest.raises(HTTPException) as hata:
        _safe_pdf_name(ham)
    assert hata.value.status_code == 400


def test_temizlenen_ad_hicbir_zaman_ayirici_icermez():
    for ham in ("../../a.pdf", "..\\b.pdf", "/c/d.pdf", "e/f/g.pdf"):
        temiz = _safe_pdf_name(ham)
        assert "/" not in temiz and "\\" not in temiz
        assert not temiz.startswith("..")
