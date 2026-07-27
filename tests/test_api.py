"""FastAPI uç noktalarının testleri.

Model gerektiren yollar (asıl soru-cevap akışı) burada değil
`test_retrieval.py` içinde sınanıyor; burada HTTP sözleşmesi, hata kodları ve
dosya adı temizleme test ediliyor.
"""

import json

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import server
from server import _safe_pdf_name, app

client = TestClient(app)


def sse_events(response):
    """SSE gövdesini olay listesine çevirir (test tarafı çözümleyici)."""
    events = []
    for block in response.text.split("\n\n"):
        for line in block.split("\n"):
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
    return events


def ask(question, **extra):
    payload = {"question": question, "session_id": "test-oturum"}
    payload.update(extra)
    return client.post("/api/ask", json=payload)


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
    assert server.runtime.load_count == 0, "meta çağrısı model yükledi"


def test_meta_surec_ve_model_durumunu_bildirir():
    """Arayüz "modeller yükleniyor" durumunu tahminle değil veriyle göstermeli."""
    data = client.get("/api/meta").json()

    assert data["process_id"] > 0
    assert data["model_state"] in ("not_loaded", "loading", "ready", "error")
    assert data["preload_enabled"] is False, "testlerde ön yükleme kapalı olmalı"


# ── /api/runtime ─────────────────────────────────────────────────

def test_runtime_beklenen_alanlari_dondurur():
    data = client.get("/api/runtime").json()

    for alan in (
        "model_state",
        "chat_model",
        "embedding_model",
        "models_loaded_in_process",
        "models_cached_on_disk",
        "model_load_duration_ms",
        "model_load_count",
        "generation_busy",
        "queued_requests",
        "process_id",
        "preload_enabled",
    ):
        assert alan in data, f"'{alan}' alanı eksik"


def test_runtime_model_yuklemez():
    """Durum sorgusu tanılama içindir; kendisi maliyeti tetiklememeli."""
    onceki = server.runtime.load_count
    assert client.get("/api/runtime").status_code == 200
    assert server.runtime.load_count == onceki


def test_runtime_yerel_dosya_yolu_sizdirmaz():
    ham = client.get("/api/runtime").text
    for kalip in ("C:\\", "/home/", "\\Users\\", "site-packages"):
        assert kalip not in ham, f"yanıt yerel yol içeriyor: {kalip}"


def test_warmup_durum_dondurur():
    """Isınma çağrısı istek yapan tarafı bloke etmeden durum döndürmeli."""
    data = client.post("/api/warmup").json()
    assert data["model_state"] in ("not_loaded", "loading", "ready", "error")
    assert data["process_id"] > 0


# ── /api/ask akış sözleşmesi ─────────────────────────────────────
# Bu testler model gerektirmiyor: "cevap ver" sorgusu içerik kapısında,
# embedding hesaplanmadan reddediliyor. Böylece akışın tüm iskeleti
# (start → status → sources → done → metrics) modelsiz doğrulanabiliyor.

def test_akis_start_olayiyla_baslar_ve_kimlik_tasir():
    events = sse_events(ask("cevap ver"))

    assert events[0]["type"] == "start"
    assert events[0]["request_id"]
    assert events[0]["process_id"] > 0
    assert events[0]["model_state"] in ("not_loaded", "loading", "ready", "error")


def test_akis_asama_sirasi_belirli():
    events = sse_events(ask("cevap ver"))
    types = [e["type"] for e in events]

    assert types[0] == "start"
    assert types[-1] == "metrics", "metrics en sonda olmalı (total_ms orada kesinleşir)"
    assert "sources" in types
    assert types.index("sources") < types.index("done")

    phases = [e["phase"] for e in events if e["type"] == "status"]
    assert "retrieving" in phases
    # Reddedilen soruda üretim kuyruğuna hiç girilmemeli.
    assert "queued" not in phases and "generating" not in phases


def test_reddedilen_soru_uretim_cagirmadan_metrik_yayinlar(monkeypatch):
    cagrildi = []
    monkeypatch.setattr(
        server, "stream_completion", lambda *a, **k: cagrildi.append(1) or iter(())
    )

    events = sse_events(ask("cevap ver"))
    metrics = events[-1]

    assert not cagrildi, "reddedilen soruda LLM çağrıldı"
    assert metrics["type"] == "metrics"
    assert metrics["generated"] is False
    assert metrics["request_id"]
    assert metrics["process_id"] > 0
    assert metrics["first_token_ms"] is None
    assert metrics["total_ms"] >= 0


def test_metrik_ve_done_ayni_request_id_tasir():
    events = sse_events(ask("cevap ver"))
    start = events[0]
    done = next(e for e in events if e["type"] == "done")
    metrics = events[-1]

    assert start["request_id"] == done["request_id"] == metrics["request_id"]


def test_her_istek_farkli_request_id_alir():
    ilk = sse_events(ask("cevap ver"))[0]["request_id"]
    ikinci = sse_events(ask("cevap ver"))[0]["request_id"]
    assert ilk != ikinci


def test_isinmamis_sunucuda_yukleme_asamasi_bildirilir():
    """Model hazır değilse arayüz bunu gerçek olaydan öğrenmeli."""
    events = sse_events(ask("cevap ver"))
    phases = [e["phase"] for e in events if e["type"] == "status"]

    if server.runtime.state != "ready":
        assert "loading_models" in phases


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


# ── Üretim yolu (sahte çalışma zamanıyla, model yüklemeden) ──────
# Gerçek modelle koşmak her testte ~30 saniye demek. Ölçülen şey zaten
# sunucunun kendi muhasebesi: hangi aşama olayları çıkıyor, süreler hangi
# noktadan itibaren sayılıyor, kilit alınıyor mu.

@pytest.fixture
def sahte_uretim(monkeypatch):
    """`prepare_query` ve `stream_completion`'ı sahteleriyle değiştirir."""
    from src.foundry_runtime import FoundryRuntime

    sahte_runtime = FoundryRuntime(
        app_name="test-app",
        chat_model="sahte-chat",
        embed_model="sahte-embed",
        manager_factory=lambda name: object(),
        client_loader=lambda manager, alias, kind: f"client::{alias}",
    )
    monkeypatch.setattr(server, "runtime", sahte_runtime)

    monkeypatch.setattr(
        server,
        "prepare_query",
        lambda *a, **k: {
            "ready": True,
            "messages": [{"role": "user", "content": "soru"}],
            "sources": [
                {"source": "nvd", "id": "CVE-1", "severity": "CRITICAL", "score": 0.51}
            ],
            "chunks": [(0.51, "nvd", "CVE-1", "CRITICAL", "metin")],
            "below_threshold": False,
        },
    )
    monkeypatch.setattr(
        server, "stream_completion", lambda *a, **k: iter(["Lazarus ", "phishing."])
    )
    return sahte_runtime


def test_uretim_yolu_tam_asama_dizisi_yayinlar(sahte_uretim):
    events = sse_events(ask("Lazarus grubu hangi teknikleri kullanıyor?"))
    types = [e["type"] for e in events]
    phases = [e["phase"] for e in events if e["type"] == "status"]

    assert types[0] == "start"
    assert types[-1] == "metrics"
    assert phases == ["loading_models", "retrieving", "queued", "generating"]
    assert types.count("token") == 2
    # Mevcut davranış korunmalı: token'lar `done`'dan önce gelir.
    assert types.index("token") < types.index("done")


def test_uretilen_cevapta_metrikler_doldurulur(sahte_uretim):
    events = sse_events(ask("Lazarus grubu hangi teknikleri kullanıyor?"))
    metrics = events[-1]

    assert metrics["generated"] is True
    assert metrics["source_count"] == 1
    assert metrics["queue_wait_ms"] >= 0
    assert metrics["first_token_ms"] is not None
    assert metrics["request_to_first_token_ms"] is not None
    # İlk token kilitten sonra sayılır; uçtan uca süre ondan küçük olamaz.
    assert metrics["request_to_first_token_ms"] >= metrics["first_token_ms"]
    assert metrics["total_ms"] >= metrics["generation_ms"]
    assert metrics["process_id"] == server.PROCESS_ID


def test_uretim_kilidi_istek_sonunda_birakilir(sahte_uretim):
    ask("Lazarus grubu hangi teknikleri kullanıyor?")
    ask("Lazarus grubu hangi teknikleri kullanıyor?")

    durum = sahte_uretim.get_status()
    assert durum["generation_busy"] is False
    assert durum["queued_requests"] == 0


def test_uretim_hatasi_kilidi_bloke_etmez(sahte_uretim, monkeypatch):
    """Patlayan bir üretimden sonra sonraki istek çalışabilmeli."""
    def patlayan(*_a, **_k):
        raise RuntimeError("üretim patladı")
        yield  # pragma: no cover - jeneratör yapmak için

    monkeypatch.setattr(server, "stream_completion", patlayan)
    with pytest.raises(RuntimeError):
        ask("Lazarus grubu hangi teknikleri kullanıyor?")

    assert sahte_uretim.get_status()["generation_busy"] is False

    monkeypatch.setattr(server, "stream_completion", lambda *a, **k: iter(["tamam"]))
    events = sse_events(ask("Lazarus grubu hangi teknikleri kullanıyor?"))
    assert events[-1]["generated"] is True


def test_model_yukleme_durumu_dogru_raporlanir(sahte_uretim):
    """İlk istek yüklemeyi bekler, ikincisi beklemez."""
    ilk = sse_events(ask("Lazarus grubu hangi teknikleri kullanıyor?"))[-1]
    ikinci = sse_events(ask("Lazarus grubu hangi teknikleri kullanıyor?"))[-1]

    assert ilk["model_was_loaded_for_request"] is True
    assert ilk["model_load_ms"] > 0
    assert ikinci["model_was_loaded_for_request"] is False, (
        "ısınmış istek model yüklediğini raporluyor"
    )
    assert ikinci["model_load_ms"] == 0
    assert sahte_uretim.load_count == 1, "model süreçte birden fazla kez yüklendi"
