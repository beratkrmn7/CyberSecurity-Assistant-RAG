"""FastAPI uç noktalarının testleri.

Model gerektiren yollar (asıl soru-cevap akışı) burada değil
`test_retrieval.py` içinde sınanıyor; burada HTTP sözleşmesi, hata kodları ve
dosya adı temizleme test ediliyor.
"""

import json
import time
import uuid
from pathlib import Path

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
    """Her çağrı **kendi oturumunda** koşar.

    Sabit bir `session_id` gizli bir sıra bağımlılığı yaratıyordu: sunucu her
    cevabın chunk'larını oturuma yazıyor ve içeriksiz bir sorgu ("cevap ver")
    bağlam varsa meşru bir takip sorusuna dönüşüyor. Böylece daha önce koşan bir
    testin bıraktığı bağlam, sonraki bir testte reddedilmesi beklenen sorgunun
    üretime girmesine yol açıyordu (yalnızca tam süitte, dosya sırasına bağlı).
    Oturum sürekliliği gereken testler `session_id`'yi açıkça geçebilir.
    """
    payload = {"question": question, "session_id": f"test-{uuid.uuid4().hex[:8]}"}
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


def test_runtime_sdk_hata_metnini_disari_vermez(monkeypatch):
    """Yükleme patladığında ham SDK metni **yanıta** girmemeli.

    Gerçek bir Foundry hatası kurulum dizinini, kullanıcı adını ve
    `site-packages` yolunu içerebiliyor. `/api/runtime` tanılama için herkese
    açık bir uç nokta; ayrıntı log'da kalmalı, yanıtta sabit bir kod olmalı.
    """
    from src.foundry_runtime import FoundryRuntime

    sizinti = (
        r"OSError: [WinError 126] C:\Users\berat\proje\venv\Lib\site-packages"
        r"\foundry_local\onnx.dll; /home/ci/.cache/qwen3-4b bulunamadı"
    )

    def patlayan_yukleyici(manager, alias, kind):
        raise RuntimeError(sizinti)

    hatali_runtime = FoundryRuntime(
        app_name="test-app",
        chat_model="sahte-chat",
        embed_model="sahte-embed",
        manager_factory=lambda name: object(),
        client_loader=patlayan_yukleyici,
    )
    hatali_runtime.warm_up()  # hata fırlatmaz, durumu ERROR yapar
    monkeypatch.setattr(server, "runtime", hatali_runtime)

    yanit = client.get("/api/runtime")
    data = yanit.json()

    assert data["model_state"] == "error"
    assert data["error_code"] == "MODEL_LOAD_FAILED"
    assert "log" in data["error"].lower() or "doctor" in data["error"].lower()
    for kalip in ("C:\\", "/home/", "site-packages", "onnx.dll", "WinError", "Traceback"):
        assert kalip not in yanit.text, f"yanıt iç ayrıntı sızdırıyor: {kalip}"

    # Ayrıntı yalnızca sunucu tarafında duruyor olmalı.
    assert "site-packages" in hatali_runtime.get_internal_error()


def test_model_hazir_degil_hatasi_akista_da_sizdirmaz(monkeypatch):
    """Aynı gizleme SSE `error` olayı için de geçerli olmalı."""
    from src.rag_core import ModelNotReadyError

    def patlayan_prepare(*a, **k):
        raise ModelNotReadyError(
            r"chat modeli yüklenemedi: C:\Users\berat\site-packages\foundry\x.dll"
        )

    monkeypatch.setattr(server, "prepare_query", patlayan_prepare)

    yanit = ask("Lazarus grubu hangi teknikleri kullanıyor?")
    olaylar = sse_events(yanit)
    hata = next(e for e in olaylar if e["type"] == "error")

    assert hata["kind"] == "model"
    for kalip in ("C:\\", "site-packages", "x.dll"):
        assert kalip not in yanit.text, f"akış iç ayrıntı sızdırıyor: {kalip}"


# ── Retrieval önbelleğinin ısınması ──────────────────────────────
# Modeller açılışta ısıtılıyordu ama vektör önbelleği ve sözcüksel indeks
# ısıtılmıyordu; ölçüldü: 2.871 chunk'ta bu 3.1 saniye ve maliyet **ilk soruya**
# biniyordu. Isınma model gerektirmez (yalnızca SQLite okur).

def test_retrieval_onbellegi_model_yuklemeden_isinir(tmp_path, monkeypatch):
    from src import knowledge_base as kb
    from src import rag_core

    db_path = str(tmp_path / "kb.db")
    baglanti = kb.connect(db_path)
    try:
        kb.init_db(baglanti)
        for i in range(3):
            kb.insert_chunk(
                baglanti, "nvd", f"CVE-{i}", "HIGH", f"Apache zafiyeti {i}",
                [0.1, 0.2, 0.3], kb.record_uid("nvd", f"CVE-{i}"),
                source_type=kb.SOURCE_TYPE_NVD,
            )
        baglanti.commit()
    finally:
        baglanti.close()

    monkeypatch.setattr(rag_core, "DB_PATH", db_path)
    rag_core.invalidate_embeddings_cache()

    def model_istenmemeli():
        raise AssertionError("önbellek ısınması model yükledi")

    monkeypatch.setattr(rag_core.runtime, "get_embedding_client", model_istenmemeli)

    try:
        assert rag_core.warm_retrieval_cache() == 3
        # İkinci çağrı önbelleği yeniden kurmamalı.
        assert rag_core.warm_retrieval_cache() == 3
    finally:
        # Sonraki testler gerçek veritabanını görsün.
        rag_core.invalidate_embeddings_cache()


def test_isinma_ipligi_baslatilir_ve_sunucuyu_bloke_etmez(monkeypatch):
    """Isınma arka planda: açılış onu beklememeli."""
    cagrildi = []
    monkeypatch.setattr(server, "warm_retrieval_cache", lambda: cagrildi.append(1) or 7)

    thread = server._start_retrieval_warm_up()
    thread.join(timeout=5)

    assert thread.daemon, "ısınma iş parçacığı süreç kapanışını engellememeli"
    assert cagrildi == [1]


def test_isinma_hatasi_sunucuyu_dusurmez(monkeypatch):
    """Veritabanı yoksa ısınma sessizce vazgeçmeli; sayfa yine açılmalı."""
    def patlayan():
        raise RuntimeError("veritabanı yok")

    monkeypatch.setattr(server, "warm_retrieval_cache", patlayan)

    server._warm_retrieval_cache()  # istisna yükseltmemeli

    assert client.get("/api/meta").status_code == 200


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


# ── /api/upload doğrulaması ──────────────────────────────────────
# Uzantı denetimi (yukarıda) bir *ad* denetimidir; buradaki testler **içeriği**
# denetliyor. Üç somut boşluk kapatıldı: boyut sınırı yoktu (dosya tamamen
# belleğe okunuyordu), `%PDF-` başlığı hiç kontrol edilmiyordu ve okunamayan bir
# PDF 500 dönüp `data/reports/` altında kalıyordu — o klasör bilgi tabanının
# kaynağı olduğu için bir sonraki ingest'i de düşürüyordu.

GECERLI_PDF = (Path(__file__).parent / "fixtures" / "sample-report.pdf").read_bytes()


@pytest.fixture
def reports_dir(tmp_path, monkeypatch):
    """Yüklemeleri gerçek `data/reports/` yerine geçici klasöre yönlendirir."""
    hedef = tmp_path / "reports"
    hedef.mkdir()
    monkeypatch.setattr(server, "REPORTS_DIR", str(hedef))
    return hedef


def _yukle(icerik, ad="rapor.pdf"):
    return client.post(
        "/api/upload", files={"file": (ad, icerik, "application/pdf")}
    )


def test_pdf_olmayan_icerik_reddedilir(reports_dir):
    """`.pdf` adı taşıyan bir ZIP içerik denetiminden geçmemeli."""
    yanit = _yukle(b"PK\x03\x04 aslinda bir zip dosyasi", ad="sahte.pdf")

    assert yanit.status_code == 400
    assert "PDF" in yanit.json()["detail"]
    assert list(reports_dir.iterdir()) == [], "reddedilen dosya diske bırakıldı"


def test_bos_dosya_reddedilir(reports_dir):
    yanit = _yukle(b"")

    assert yanit.status_code == 400
    assert list(reports_dir.iterdir()) == []


def test_boyut_sinirini_asan_dosya_413_doner(reports_dir, monkeypatch):
    """Sınır yazarken uygulanıyor; istemcinin beyanına güvenilmiyor."""
    monkeypatch.setattr(server, "MAX_UPLOAD_BYTES", 2048)
    monkeypatch.setattr(server, "UPLOAD_BLOCK_BYTES", 512)

    yanit = _yukle(b"%PDF-1.7\n" + b"x" * 5000)

    assert yanit.status_code == 413
    assert "MB" in yanit.json()["detail"]
    assert list(reports_dir.iterdir()) == [], "sınırı aşan yarım dosya bırakıldı"


def test_sinirin_altindaki_dosya_kabul_edilir(reports_dir, monkeypatch):
    """Sınır denetimi geçerli yüklemeyi engellememeli."""
    monkeypatch.setattr(
        server, "ingest_single_pdf",
        lambda path: {
            "added": 3, "duplicates": 0, "total": 3,
            "duplicate_document": False, "sha256": "abc",
        },
    )

    yanit = _yukle(GECERLI_PDF)

    assert yanit.status_code == 200
    assert yanit.json()["added"] == 3
    assert (reports_dir / "rapor.pdf").read_bytes() == GECERLI_PDF


def test_bozuk_pdf_400_doner_ve_dosya_silinir(reports_dir, monkeypatch):
    """`%PDF-` başlığı doğru ama içerik okunamıyor.

    `ingest_single_pdf` **sahtelenmiyor**: gerçek yol sınanıyor. Model
    yüklenmemesi de bu testin konusu — parçalama embedding istemcisinden önce
    yapıldığı için bozuk dosya 2.7 GB'lık modeli hiç istemez.
    """
    from src import rag_core

    monkeypatch.setattr(rag_core, "DB_PATH", str(reports_dir / "kb.db"))

    def model_istenmemeli():
        raise AssertionError("bozuk PDF için model yüklendi")

    monkeypatch.setattr(rag_core.runtime, "get_embedding_client", model_istenmemeli)

    yanit = _yukle(b"%PDF-1.7\nbu dosya bir PDF gibi baslar ama bozuk")

    assert yanit.status_code == 400
    assert "PDF okunamadı" in yanit.json()["detail"]
    assert not (reports_dir / "rapor.pdf").exists(), (
        "okunamayan dosya bilgi tabanı klasöründe bırakıldı — sonraki ingest'i düşürür"
    )


def test_gecici_part_dosyasi_birakilmaz(reports_dir):
    _yukle(b"aslinda pdf degil")

    assert list(reports_dir.glob("*.part*")) == []


# ── Üretim yolu (sahte çalışma zamanıyla, model yüklemeden) ──────
# Gerçek modelle koşmak her testte ~30 saniye demek. Ölçülen şey zaten
# sunucunun kendi muhasebesi: hangi aşama olayları çıkıyor, süreler hangi
# noktadan itibaren sayılıyor, kilit alınıyor mu.

def _sahte_prepare(*_a, **_k):
    """Retrieval sonucunu taklit eder; kendisi model istemcisi almaz."""
    return {
        "ready": True,
        "messages": [{"role": "user", "content": "soru"}],
        "sources": [
            {"source": "nvd", "id": "CVE-1", "severity": "CRITICAL", "score": 0.51}
        ],
        "chunks": [(0.51, "nvd", "CVE-1", "CRITICAL", "metin")],
        "below_threshold": False,
        "used_embedding": True,
    }


def _sahte_runtime(client_loader=None):
    from src.foundry_runtime import FoundryRuntime

    return FoundryRuntime(
        app_name="test-app",
        chat_model="sahte-chat",
        embed_model="sahte-embed",
        manager_factory=lambda name: object(),
        client_loader=client_loader
        or (lambda manager, alias, kind: f"client::{alias}"),
    )


@pytest.fixture
def sahte_uretim(monkeypatch):
    """`prepare_query` ve `stream_completion`'ı sahteleriyle değiştirir."""
    sahte_runtime = _sahte_runtime()
    monkeypatch.setattr(server, "runtime", sahte_runtime)
    monkeypatch.setattr(server, "prepare_query", _sahte_prepare)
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


# ── Model yükleme muhasebesi ─────────────────────────────────────
# Düzeltilen hata: alanın anlamı "istek başladığında çalışma zamanı hazır
# değildi" idi. Bu yüzden soğuk bir sunucuda **içerik kapısında reddedilen**
# ("cevap ver") bir soru da model yüklediğini raporluyordu — oysa o istek ne
# embedding ne de sohbet istemcisine dokunuyor. Artık iki ayrı soru var:
# yüklemeyi bu istek mi *başlattı*, yoksa yalnızca *bekledi* mi.

def test_ilk_alakali_soru_yuklemeyi_baslattigini_raporlar(sahte_uretim):
    metrics = sse_events(ask("Lazarus grubu hangi teknikleri kullanıyor?"))[-1]

    assert metrics["triggered_model_load"] is True
    assert metrics["waited_for_model_load"] is True
    # Sahte yükleyici anında döndüğü için süre 0.1 ms'in altında kalabilir;
    # sürenin gerçekten ölçüldüğü aşağıda yavaş yükleyiciyle sınanıyor.
    assert metrics["model_load_ms"] >= 0


def test_yukleme_suresi_gercekten_olculur(monkeypatch):
    """`model_load_ms` isteğin yükleme için beklediği süredir, sabit değil."""
    from src.foundry_runtime import FoundryRuntime

    def yavas_yukleyici(manager, alias, kind):
        time.sleep(0.1)
        return f"client::{alias}"

    yavas_runtime = FoundryRuntime(
        app_name="test-app",
        chat_model="sahte-chat",
        embed_model="sahte-embed",
        manager_factory=lambda name: object(),
        client_loader=yavas_yukleyici,
    )
    monkeypatch.setattr(server, "runtime", yavas_runtime)
    monkeypatch.setattr(server, "prepare_query", _sahte_prepare)
    monkeypatch.setattr(server, "stream_completion", lambda *a, **k: iter(["cevap"]))

    metrics = sse_events(ask("Lazarus grubu hangi teknikleri kullanıyor?"))[-1]

    # İki model 0.1'er saniyede yükleniyor.
    assert metrics["triggered_model_load"] is True
    assert metrics["model_load_ms"] >= 150, metrics["model_load_ms"]
    assert metrics["total_ms"] >= metrics["model_load_ms"]


def test_isinmis_istek_yukleme_raporlamaz(sahte_uretim):
    sse_events(ask("Lazarus grubu hangi teknikleri kullanıyor?"))  # ısıtma
    metrics = sse_events(ask("Lazarus grubu hangi teknikleri kullanıyor?"))[-1]

    assert metrics["triggered_model_load"] is False
    assert metrics["waited_for_model_load"] is False
    assert metrics["model_load_ms"] == 0
    assert sahte_uretim.load_count == 1, "model süreçte birden fazla kez yüklendi"


def test_iceriksiz_soru_soguk_sunucuda_yukleme_iddia_etmez(monkeypatch):
    """Asıl regresyon: "cevap ver" modele hiç dokunmuyor.

    `prepare_query` **sahtelenmiyor** — içerik kapısının gerçek reddi ölçülüyor.
    Çalışma zamanı bilinçli olarak soğuk bırakılıyor: eski kod burada yalnızca
    "hazır mıydı" diye baktığı için reddedilen soruyu da yükleme yapmış gibi
    raporluyordu.
    """
    from src.foundry_runtime import FoundryRuntime

    soguk_runtime = FoundryRuntime(
        app_name="test-app",
        chat_model="sahte-chat",
        embed_model="sahte-embed",
        manager_factory=lambda name: object(),
        client_loader=lambda manager, alias, kind: f"client::{alias}",
    )
    monkeypatch.setattr(server, "runtime", soguk_runtime)

    # Kendi oturumu: içeriksiz bir sorgu **bağlam varsa** meşru bir takip
    # sorusudur ("açıkla" + önceki kayıtlar) ve o zaman üretime girer. Burada
    # ölçülen şey bağlamsız red, o yüzden başka testlerin oturum belleği
    # miras alınmamalı.
    metrics = sse_events(ask("cevap ver", session_id="soguk-red-oturumu"))[-1]

    assert metrics["triggered_model_load"] is False
    assert metrics["waited_for_model_load"] is False
    assert metrics["model_load_ms"] == 0
    assert metrics["generated"] is False
    # Ölçüm doğru çünkü gerçekten hiçbir yükleme olmadı.
    assert soguk_runtime.load_count == 0
    assert soguk_runtime.state == "not_loaded"


def test_arka_plan_isinmasini_bekleyen_istek_baslatan_gorunmez(monkeypatch):
    """Isınma zaten sürerken gelen istek *bekler* ama *başlatmaz*.

    İkisini tek alanda toplamak ölçümü bozuyordu: arka planda ısınan bir
    sunucuda ilk soru, yükleme maliyetini kendisi doğurmuş gibi görünüyordu.
    """
    import threading

    from src.foundry_runtime import FoundryRuntime

    yuklemede = threading.Event()

    def yavas_yukleyici(manager, alias, kind):
        yuklemede.set()
        time.sleep(0.2)
        return f"client::{alias}"

    yavas_runtime = FoundryRuntime(
        app_name="test-app",
        chat_model="sahte-chat",
        embed_model="sahte-embed",
        manager_factory=lambda name: object(),
        client_loader=yavas_yukleyici,
    )
    monkeypatch.setattr(server, "runtime", yavas_runtime)
    monkeypatch.setattr(
        server,
        "prepare_query",
        lambda *a, **k: {
            "ready": True,
            "messages": [{"role": "user", "content": "soru"}],
            "sources": [],
            "chunks": [],
            "below_threshold": False,
            "used_embedding": True,
        },
    )
    monkeypatch.setattr(server, "stream_completion", lambda *a, **k: iter(["cevap"]))

    # Isınma isteğin *öncesinde* başlıyor.
    yavas_runtime.start_background_warm_up()
    yuklemede.wait(timeout=5)

    metrics = sse_events(ask("Lazarus grubu hangi teknikleri kullanıyor?"))[-1]

    assert metrics["waited_for_model_load"] is True, "bekleme raporlanmadı"
    assert metrics["triggered_model_load"] is False, (
        "arka planda başlayan yükleme isteğe fatura edildi"
    )
    assert yavas_runtime.load_count == 1


def test_es_zamanli_iki_soguk_istekte_tek_baslatan_var(monkeypatch):
    """**Asıl regresyon.** Aynı anda gelen iki soğuk istek, tek yükleme sahibi.

    Eski mantık sahipliği zaman damgasından çıkarıyordu ("yükleme penceresi bu
    isteğin başlangıcından sonra mı başladı"). Aynı anda gelen iki soğuk istek
    de yükleme başlamadan önce başladığı için **ikisi de** `triggered` diyordu;
    oysa `_load_lock` gereği yalnızca biri yüklemeyi çalıştırır.

    Yükleme bilinçli olarak retrieval sırasında tetikleniyor: üretim kapısı
    dışında kaldığı için iki istek gerçekten aynı anda yarışır (üretim kilidinin
    içinde olsaydı ikinci istek zaten hazır bir çalışma zamanı bulurdu).
    """
    import threading

    kapi = threading.Barrier(2)

    def yavas_yukleyici(manager, alias, kind):
        time.sleep(0.15)
        return f"client::{alias}"

    yavas_runtime = _sahte_runtime(client_loader=yavas_yukleyici)

    def eszamanli_prepare(*a, **k):
        # İki istek burada buluşur, sonra ikisi birden yüklemeye koşar.
        kapi.wait(timeout=5)
        server.runtime.get_embedding_client()
        return _sahte_prepare()

    monkeypatch.setattr(server, "runtime", yavas_runtime)
    monkeypatch.setattr(server, "prepare_query", eszamanli_prepare)
    monkeypatch.setattr(server, "stream_completion", lambda *a, **k: iter(["cevap"]))

    sonuclar = []
    sonuc_kilidi = threading.Lock()

    def istek():
        metrics = sse_events(ask("Lazarus grubu hangi teknikleri kullanıyor?"))[-1]
        with sonuc_kilidi:
            sonuclar.append(metrics)

    threads = [threading.Thread(target=istek) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)

    assert len(sonuclar) == 2, "istekler tamamlanmadı"
    baslatanlar = [m for m in sonuclar if m["triggered_model_load"]]
    assert len(baslatanlar) == 1, (
        f"{len(baslatanlar)} istek yüklemeyi başlattığını raporladı"
    )
    # İkisi de yüklemeyi bekledi: biri yükledi, diğeri kilitte bekledi.
    assert all(m["waited_for_model_load"] for m in sonuclar)
    assert all(m["model_load_ms"] > 0 for m in sonuclar)
    assert yavas_runtime.load_count == 1, "model birden fazla kez yüklendi"


def test_geriye_donuk_alan_bekleme_anlamini_tasir(sahte_uretim):
    """`model_was_loaded_for_request` korundu; anlamı artık "bekledi mi"."""
    ilk = sse_events(ask("Lazarus grubu hangi teknikleri kullanıyor?"))[-1]
    ikinci = sse_events(ask("Lazarus grubu hangi teknikleri kullanıyor?"))[-1]

    assert ilk["model_was_loaded_for_request"] == ilk["waited_for_model_load"] is True
    assert ikinci["model_was_loaded_for_request"] is False


# ── Üretim hatası (gerçek `stream_completion` yolundan) ──────────
# Kasıtlı olarak `server.stream_completion` sahtelenmiyor: sahtelenirse
# `_generate_deltas` içindeki "hatayı metne çevirme" regresyonu geri geldiğinde
# test yine geçerdi. Burada yalnızca SDK istemcisi sahte.

@pytest.fixture
def patlayan_model(monkeypatch):
    """Üretim sırasında SDK hatası veren bir çalışma zamanı kurar."""
    from src.foundry_runtime import FoundryRuntime

    from tests.test_generation import PatlayanIstemci

    sahte_runtime = FoundryRuntime(
        app_name="test-app",
        chat_model="sahte-chat",
        embed_model="sahte-embed",
        manager_factory=lambda name: object(),
        client_loader=lambda manager, alias, kind: PatlayanIstemci(),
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
            "used_embedding": True,
        },
    )
    return sahte_runtime


def test_uretim_hatasi_error_olayi_yayinlar(patlayan_model):
    olaylar = sse_events(ask("Lazarus grubu hangi teknikleri kullanıyor?"))
    hata = next(e for e in olaylar if e["type"] == "error")

    assert hata["kind"] == "generation"
    assert hata["message"] == "Model yanıt üretemedi."
    assert hata["request_id"]


def test_uretim_hatasi_basarili_cevap_gibi_gorunmez(patlayan_model):
    """Asıl regresyon: hata token olarak akıyor ve `generated: true` oluyordu."""
    olaylar = sse_events(ask("Lazarus grubu hangi teknikleri kullanıyor?"))
    tipler = [e["type"] for e in olaylar]
    metrics = olaylar[-1]

    assert "done" not in tipler, "başarısız üretim tamamlanmış cevap yayınladı"
    assert metrics["type"] == "metrics"
    assert metrics["generated"] is False
    assert metrics["generation_failed"] is True


def test_uretim_hatasi_yerel_yol_sizdirmaz(patlayan_model):
    yanit = ask("Lazarus grubu hangi teknikleri kullanıyor?")

    for kalip in ("C:\\", "site-packages", "onnx.dll", "WinError", "Traceback"):
        assert kalip not in yanit.text, f"akış iç ayrıntı sızdırıyor: {kalip}"


def test_uretim_hatasi_kilidi_birakir(patlayan_model):
    ask("Lazarus grubu hangi teknikleri kullanıyor?")

    durum = patlayan_model.get_status()
    assert durum["generation_busy"] is False
    assert durum["queued_requests"] == 0


def test_uretim_hatasindan_sonraki_istek_calisir(patlayan_model, monkeypatch):
    """Bir başarısızlık sunucuyu kilitlememeli."""
    ask("Lazarus grubu hangi teknikleri kullanıyor?")

    monkeypatch.setattr(server, "stream_completion", lambda *a, **k: iter(["tamam"]))
    olaylar = sse_events(ask("Lazarus grubu hangi teknikleri kullanıyor?"))

    assert olaylar[-1]["generated"] is True
    assert olaylar[-1]["generation_failed"] is False


# ── Boş üretim ───────────────────────────────────────────────────
# Ölçülen vaka: `qwen3-4b`, `/no_think` verilmiş olmasına rağmen `<think>`
# bloğunu hiç kapatmadı ve filtre bloğu attığı için akışa hiç token girmedi —
# 271 saniyede boş cevap. Sunucu bunu `done` + boş metin + `generated: true`
# diye raporluyordu: arayüzde sessizce boş bir balon.

@pytest.mark.parametrize("bos_akis", [[], [""], ["   ", "\n"]])
def test_bos_uretim_basarili_sayilmaz(sahte_uretim, monkeypatch, bos_akis):
    monkeypatch.setattr(server, "stream_completion", lambda *a, **k: iter(bos_akis))

    olaylar = sse_events(ask("Lazarus grubu hangi teknikleri kullanıyor?"))
    tipler = [e["type"] for e in olaylar]
    metrics = olaylar[-1]

    assert "done" not in tipler, "boş üretim tamamlanmış cevap yayınladı"
    hata = next(e for e in olaylar if e["type"] == "error")
    assert hata["kind"] == "empty"
    assert hata["request_id"]
    assert metrics["generated"] is False
    assert metrics["empty_answer"] is True
    # Boş üretim bir SDK hatası değil; ikisi karışmamalı.
    assert metrics["generation_failed"] is False


def test_dolu_cevap_bos_sayilmaz(sahte_uretim):
    metrics = sse_events(ask("Lazarus grubu hangi teknikleri kullanıyor?"))[-1]

    assert metrics["empty_answer"] is False
    assert metrics["generated"] is True


def test_bos_uretimden_sonraki_istek_calisir(sahte_uretim, monkeypatch):
    """Boş cevap sunucuyu ya da üretim kilidini bozmamalı."""
    monkeypatch.setattr(server, "stream_completion", lambda *a, **k: iter([]))
    sse_events(ask("Lazarus grubu hangi teknikleri kullanıyor?"))

    assert sahte_uretim.get_status()["generation_busy"] is False

    monkeypatch.setattr(server, "stream_completion", lambda *a, **k: iter(["tamam"]))
    olaylar = sse_events(ask("Lazarus grubu hangi teknikleri kullanıyor?"))

    assert olaylar[-1]["generated"] is True


def test_basarili_cevapta_hata_isareti_yok(sahte_uretim):
    metrics = sse_events(ask("Lazarus grubu hangi teknikleri kullanıyor?"))[-1]

    assert metrics["generation_failed"] is False
    assert metrics["generated"] is True
