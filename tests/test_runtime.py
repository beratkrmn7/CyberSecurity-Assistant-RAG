"""`FoundryRuntime`'ın eşzamanlılık ve durum sözleşmesi.

Bu testler **gerçek model yüklemez**: yükleyici enjekte edilebilir olduğu için
sahte istemcilerle çalışıyorlar. Sözleşme zaten "kaç kez yüklendi, kim bekledi"
üzerine; 2.7 GB'lık bir modeli indirmek bunu daha doğru sınamaz, yalnızca testi
dakikalara çıkarırdı.

Ölçülen davranışların hepsi gerçek bir hatadan geliyor:
  * kilitsiz `if _clients is None` iki isteğin aynı modeli iki kez yüklemesine
    izin veriyordu,
  * kapısız üretim iki isteği paralel çalıştırıp ikisini de yavaşlatıyordu
    (28 sn → 48 sn, bkz. `docs/performance-investigation.md`).
"""

import json
import threading
import time

import pytest

from src.foundry_runtime import (
    ERROR,
    MODEL_LOAD_FAILED,
    NOT_LOADED,
    PUBLIC_LOAD_ERROR,
    READY,
    FoundryRuntime,
    LoadAttribution,
    ModelNotReadyError,
)


class FakeManager:
    """Katalog davranışını taklit eder; model yüklemez."""

    def __init__(self, cached=("chat-model", "embed-model")):
        self.catalog = self
        self._cached = set(cached)

    def get_model(self, alias):
        if alias not in self._cached:
            raise LookupError(alias)
        return type("FakeModel", (), {"is_cached": True})()


def make_runtime(client_loader=None, manager_factory=None):
    """Sahte bağımlılıklarla bir çalışma zamanı kurar."""
    loads = []

    def default_loader(manager, alias, kind):
        loads.append(alias)
        # Yükleme sırasında başka bir iş parçacığının kilide çarpması için
        # gerçekçi bir gecikme.
        time.sleep(0.05)
        return f"client::{alias}"

    runtime = FoundryRuntime(
        app_name="test-app",
        chat_model="chat-model",
        embed_model="embed-model",
        manager_factory=manager_factory or (lambda name: FakeManager()),
        client_loader=client_loader or default_loader,
    )
    runtime.test_loads = loads
    return runtime


# ── Durum ────────────────────────────────────────────────────────
def test_baslangic_durumu_yuklu_degil():
    runtime = make_runtime()
    assert runtime.state == NOT_LOADED
    assert runtime.load_count == 0
    assert runtime.is_ready() is False


def test_durum_sorgusu_model_yuklemez():
    """`/api/meta` ve `/api/runtime` bu sözleşmeye dayanıyor."""
    runtime = make_runtime()

    status = runtime.get_status()

    assert status["model_state"] == NOT_LOADED
    assert status["models_loaded_in_process"] is False
    assert runtime.test_loads == [], "durum sorgusu yükleme tetikledi"


def test_basarili_yukleme_durumu_ready_yapar():
    runtime = make_runtime()

    _manager, chat, embed = runtime.ensure_loaded()

    assert runtime.state == READY
    assert (chat, embed) == ("client::chat-model", "client::embed-model")
    assert runtime.load_count == 1

    status = runtime.get_status()
    assert status["models_loaded_in_process"] is True
    assert status["model_load_duration_ms"] > 0
    assert status["error"] is None


def test_ikinci_cagri_yeniden_yuklemez():
    runtime = make_runtime()

    first = runtime.ensure_loaded()
    second = runtime.ensure_loaded()

    assert first == second
    assert runtime.load_count == 1
    assert runtime.test_loads == ["embed-model", "chat-model"]


# ── Eşzamanlı ilk istek ──────────────────────────────────────────
def test_es_zamanli_ensure_loaded_tek_yukleme_yapar():
    """Sekiz iş parçacığı aynı anda ilk isteği yaparsa model bir kez yüklenmeli.

    Eski kalıp (`if _clients is None: yükle`) tam burada kalıyordu: kontrol ile
    atama arasında başka bir iş parçacığı araya girebiliyordu.
    """
    runtime = make_runtime()
    start = threading.Barrier(8)
    results = []
    errors = []

    def worker():
        try:
            start.wait(timeout=5)
            results.append(runtime.ensure_loaded())
        except Exception as e:  # noqa: BLE001 - hatayı testin kendisi raporlar
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    assert not errors, errors
    assert len(results) == 8
    assert runtime.load_count == 1, "model birden fazla kez yüklendi"
    assert runtime.test_loads == ["embed-model", "chat-model"]
    # Bekleyen istekler birincinin yüklediği istemcileri kullanmalı.
    assert all(r == results[0] for r in results)


# ── Hata yolu ────────────────────────────────────────────────────
def test_basarisiz_yukleme_durumu_error_yapar():
    def failing_loader(manager, alias, kind):
        raise ModelNotReadyError(f"{alias} yok")

    runtime = make_runtime(client_loader=failing_loader)

    with pytest.raises(ModelNotReadyError):
        runtime.ensure_loaded()

    assert runtime.state == ERROR
    status = runtime.get_status()
    assert status["models_loaded_in_process"] is False
    assert status["error_code"] == MODEL_LOAD_FAILED
    # Durum sözlüğü dışarı (HTTP) veriliyor: ham istisna metni değil, sabit
    # mesaj taşımalı. Gerçek sebep `get_internal_error()` ile log'a gider.
    assert status["error"] == PUBLIC_LOAD_ERROR
    assert "yok" in runtime.get_internal_error()
    assert status["model_load_duration_ms"] is None


def test_yukleme_hatasi_yerel_dosya_yolu_sizdirmaz():
    """SDK hataları yerel yol ve `site-packages` yolu içerebiliyor.

    Bunlar kullanıcıya gösterilen bir yüzeyde (`/api/runtime`) sızarsa kurulum
    dizini, kullanıcı adı ve kütüphane sürümleri dışarı verilmiş olur. Gerçek
    metin log'da kalmalı, durum sözlüğünde değil.
    """
    sizinti = (
        r"OSError: [WinError 126] C:\Users\berat\proje\venv\Lib\site-packages"
        r"\foundry_local\onnx.dll yüklenemedi; /home/ci/models/qwen3-4b eksik"
    )

    def leaking_loader(manager, alias, kind):
        raise RuntimeError(sizinti)

    runtime = make_runtime(client_loader=leaking_loader)

    with pytest.raises(RuntimeError):
        runtime.ensure_loaded()

    serilestirilmis = json.dumps(runtime.get_status(), default=str)
    for kalip in ("C:\\", "/home/", "site-packages", "onnx.dll", "WinError"):
        assert kalip not in serilestirilmis, f"durum yerel ayrıntı sızdırıyor: {kalip}"

    # Ayrıntı tamamen kaybolmuş da olmamalı: tanılama için içeride durmalı.
    assert "site-packages" in runtime.get_internal_error()


def test_basarili_yuklemeden_sonra_hata_alanlari_temizlenir():
    """Yeniden deneme başarılıysa eski hata durumda kalmamalı."""
    denemeler = []

    def flaky_loader(manager, alias, kind):
        denemeler.append(alias)
        if len(denemeler) <= 1:
            raise ModelNotReadyError("ilk denemede hata")
        return f"client::{alias}"

    runtime = make_runtime(client_loader=flaky_loader)
    with pytest.raises(ModelNotReadyError):
        runtime.ensure_loaded()

    runtime.ensure_loaded()

    status = runtime.get_status()
    assert status["error"] is None
    assert status["error_code"] is None
    assert runtime.get_internal_error() is None


# ── Yükleme sahipliği ────────────────────────────────────────────
# Sunucu "bu istek yüklemeyi başlattı mı" ile "yalnızca bekledi mi" ayrımını
# buradan okuyor. Önceki sürüm bunu zaman damgalarından *çıkarıyordu* ("yükleme
# penceresi isteğin başlangıcından sonra mı başladı") ve eş zamanlı iki soğuk
# istekte yanlış cevap veriyordu: ikisi de yükleme başlamadan önce başladığı
# için ikisi de "ben başlattım" diyordu. Sahiplik artık `_load_lock`'u alıp
# yüklemeyi fiilen çalıştıran çağırana yazılıyor.

def test_hazir_calisma_zamani_kayda_hicbir_sey_yazmaz():
    runtime = make_runtime()
    runtime.ensure_loaded()  # ısıt

    kayit = LoadAttribution()
    with runtime.attribute_loads(kayit):
        runtime.ensure_loaded()

    assert kayit.initiated is False
    assert kayit.waited is False
    assert kayit.wait_ms == 0.0


def test_yuklemeyi_baslatan_kayitta_isaretlenir():
    runtime = make_runtime()

    kayit = LoadAttribution()
    with runtime.attribute_loads(kayit):
        runtime.ensure_loaded()

    assert kayit.initiated is True
    assert kayit.waited is True, "başlatan istek de yüklemeyi beklemiştir"
    # Sahte yükleyici iki modeli 0.05'er saniyede kuruyor.
    assert kayit.wait_ms >= 50


def test_es_zamanli_soguk_cagrilarda_yalnizca_biri_baslatir():
    """**Asıl regresyon.** Sekiz eş zamanlı soğuk çağrı, tek başlatan.

    Zaman damgasına dayanan eski mantıkta hepsi yükleme başlamadan önce
    başladığı için hepsi `triggered` raporlardı.
    """
    runtime = make_runtime()
    start = threading.Barrier(8)
    kayitlar = []
    kayit_kilidi = threading.Lock()
    hatalar = []

    def worker():
        kayit = LoadAttribution()
        try:
            start.wait(timeout=5)
            with runtime.attribute_loads(kayit):
                runtime.ensure_loaded()
        except Exception as e:  # noqa: BLE001 - hatayı testin kendisi raporlar
            hatalar.append(e)
        with kayit_kilidi:
            kayitlar.append(kayit)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    assert not hatalar, hatalar
    assert len(kayitlar) == 8
    baslatanlar = [k for k in kayitlar if k.initiated]
    assert len(baslatanlar) == 1, (
        f"{len(baslatanlar)} çağrı yüklemeyi başlattığını raporladı"
    )
    assert all(k.waited for k in kayitlar), "bekleyen çağrılar beklemediğini söyledi"
    assert runtime.load_count == 1


def test_arka_planda_baslayan_yuklemeyi_bekleyen_baslatan_sayilmaz():
    """Isınma zaten sürerken gelen istek: bekledi, ama başlatmadı."""
    yuklemede = threading.Event()
    devam = threading.Event()

    def slow_loader(manager, alias, kind):
        yuklemede.set()
        devam.wait(timeout=5)
        return f"client::{alias}"

    runtime = make_runtime(client_loader=slow_loader)
    # Isınma iş parçacığının kaydı yok: yükleme ona ait, hiçbir isteğe yazılmaz.
    isinma = threading.Thread(target=runtime.ensure_loaded)
    isinma.start()
    yuklemede.wait(timeout=5)

    kayit = LoadAttribution()

    def istek():
        with runtime.attribute_loads(kayit):
            runtime.ensure_loaded()

    bekleyen = threading.Thread(target=istek)
    bekleyen.start()
    time.sleep(0.1)  # istek bu süre boyunca kilitte beklesin
    devam.set()

    isinma.join(timeout=10)
    bekleyen.join(timeout=10)

    assert kayit.initiated is False, "arka planda başlayan yükleme isteğe yazıldı"
    assert kayit.waited is True
    assert kayit.wait_ms >= 50
    assert runtime.load_count == 1


def test_basarisiz_yuklemede_de_sahiplik_kaydedilir():
    """Yükleme patlasa da bekleme gerçekleşti; kayıt bunu yansıtmalı."""

    def failing_loader(manager, alias, kind):
        time.sleep(0.05)
        raise ModelNotReadyError("model yok")

    runtime = make_runtime(client_loader=failing_loader)
    kayit = LoadAttribution()

    with pytest.raises(ModelNotReadyError):
        with runtime.attribute_loads(kayit):
            runtime.ensure_loaded()

    assert kayit.initiated is True
    assert kayit.waited is True
    assert kayit.wait_ms >= 50


def test_kayit_bloktan_cikinca_cozulur():
    """Blok bittikten sonraki yüklemeler artık o isteğe yazılmamalı."""
    runtime = make_runtime()
    kayit = LoadAttribution()

    with runtime.attribute_loads(kayit):
        pass

    runtime.ensure_loaded()  # blok dışında yükleme

    assert kayit.initiated is False
    assert kayit.waited is False


def test_yarim_yuklenen_istemciler_yayinlanmaz():
    """Embedding yüklenip chat patlarsa hiçbiri kullanıma açılmamalı.

    Yoksa `models_loaded_in_process` yanlış şekilde kısmen doğru görünür ve
    sonraki istek yarım bir çalışma zamanına düşerdi.
    """

    def partial_loader(manager, alias, kind):
        if kind == "chat":
            raise ModelNotReadyError("chat yüklenemedi")
        return f"client::{alias}"

    runtime = make_runtime(client_loader=partial_loader)

    with pytest.raises(ModelNotReadyError):
        runtime.ensure_loaded()

    assert runtime.state == ERROR
    assert runtime.get_status()["models_loaded_in_process"] is False


def test_hatadan_sonra_yeniden_deneme_calisir():
    """Yeniden deneme açık bir davranış: sonraki çağrı yüklemeyi tekrar dener."""
    attempts = []

    def flaky_loader(manager, alias, kind):
        attempts.append(alias)
        if len(attempts) <= 1:
            raise ModelNotReadyError("ilk denemede hata")
        return f"client::{alias}"

    runtime = make_runtime(client_loader=flaky_loader)

    with pytest.raises(ModelNotReadyError):
        runtime.ensure_loaded()
    assert runtime.state == ERROR

    runtime.ensure_loaded()
    assert runtime.state == READY
    assert runtime.load_count == 1


def test_warm_up_hata_firlatmaz_durumu_yazar():
    """Arka plan iş parçacığından çağrıldığı için istisna fırlatmamalı."""

    def failing_loader(manager, alias, kind):
        raise ModelNotReadyError("model yok")

    runtime = make_runtime(client_loader=failing_loader)

    status = runtime.warm_up()

    assert status["model_state"] == ERROR
    assert status["error"]


def test_arka_plan_isinmasi_iki_kez_yuklemez():
    runtime = make_runtime()

    thread = runtime.start_background_warm_up()
    assert thread is not None
    # Isınma sürerken gelen istek aynı kilitte buluşmalı, ikinci yükleme değil.
    runtime.ensure_loaded()
    thread.join(timeout=10)

    assert runtime.load_count == 1


# ── Üretim kapısı ────────────────────────────────────────────────
def test_ayni_anda_tek_uretim_calisir():
    """İki üretim işi çakışmamalı.

    Çakışma doğrudan ölçülüyor: her iş girip çıkarken sayaç artıp azalıyor;
    görülen en yüksek eşzamanlılık 1'i geçmemeli.
    """
    runtime = make_runtime()
    active = 0
    peak = 0
    counter_lock = threading.Lock()
    start = threading.Barrier(4)

    def worker():
        nonlocal active, peak
        start.wait(timeout=5)
        with runtime.generation_slot():
            with counter_lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.05)
            with counter_lock:
                active -= 1

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    assert peak == 1, f"aynı anda {peak} üretim çalıştı"


def test_ikinci_istek_sira_beklemesini_olcer():
    runtime = make_runtime()
    holding = threading.Event()
    release = threading.Event()
    waits = []

    def holder():
        with runtime.generation_slot():
            holding.set()
            release.wait(timeout=5)

    def waiter():
        holding.wait(timeout=5)
        with runtime.generation_slot() as slot:
            waits.append(slot.queue_wait_ms)

    first = threading.Thread(target=holder)
    second = threading.Thread(target=waiter)
    first.start()
    second.start()

    holding.wait(timeout=5)
    time.sleep(0.15)  # ikinci istek bu süre boyunca sırada beklemeli
    release.set()

    first.join(timeout=10)
    second.join(timeout=10)

    assert waits, "bekleyen istek kilide hiç girmedi"
    assert waits[0] >= 100, f"sıra beklemesi ölçülmedi: {waits[0]:.1f} ms"


def test_ilk_istek_sirada_beklemez():
    runtime = make_runtime()
    with runtime.generation_slot() as slot:
        assert slot.queue_wait_ms < 100


def test_kilit_basaridan_sonra_birakilir():
    runtime = make_runtime()

    with runtime.generation_slot():
        pass

    assert runtime.get_status()["generation_busy"] is False
    # İkinci kez alınabiliyorsa kilit gerçekten bırakılmış demektir.
    with runtime.generation_slot() as slot:
        assert slot.queue_wait_ms < 100


def test_kilit_hatadan_sonra_birakilir():
    """Patlayan bir üretim sonraki istekleri bloke etmemeli."""
    runtime = make_runtime()

    with pytest.raises(ValueError):
        with runtime.generation_slot():
            raise ValueError("üretim patladı")

    assert runtime.get_status()["generation_busy"] is False
    with runtime.generation_slot() as slot:
        assert slot.queue_wait_ms < 100, "kilit hatadan sonra bırakılmamış"


def test_kilit_jenerator_kapatilinca_birakilir():
    """İstemci bağlantıyı keserse jeneratör kapanır; kilit orada bırakılmalı.

    Sunucudaki akış bir jeneratördür ve iptal oraya `GeneratorExit` olarak gelir.
    """
    runtime = make_runtime()

    def streaming():
        with runtime.generation_slot():
            yield "ilk parça"
            yield "ikinci parça"  # buraya hiç gelinmeyecek

    stream = streaming()
    assert next(stream) == "ilk parça"
    assert runtime.get_status()["generation_busy"] is True

    stream.close()  # tarayıcının bağlantıyı kesmesine karşılık gelir

    assert runtime.get_status()["generation_busy"] is False
    with runtime.generation_slot() as slot:
        assert slot.queue_wait_ms < 100


def test_sira_derinligi_raporlanir():
    runtime = make_runtime()
    holding = threading.Event()
    release = threading.Event()
    seen = []

    def holder():
        with runtime.generation_slot():
            holding.set()
            release.wait(timeout=5)

    def waiter():
        holding.wait(timeout=5)
        with runtime.generation_slot():
            pass

    first = threading.Thread(target=holder)
    first.start()
    holding.wait(timeout=5)

    second = threading.Thread(target=waiter)
    second.start()
    time.sleep(0.15)
    seen.append(runtime.get_status())
    release.set()

    first.join(timeout=10)
    second.join(timeout=10)

    assert seen[0]["generation_busy"] is True
    assert seen[0]["queued_requests"] == 1


# ── Disk kontrolü ────────────────────────────────────────────────
def test_eksik_model_raporlanir():
    runtime = make_runtime(
        manager_factory=lambda name: FakeManager(cached=("embed-model",))
    )

    ok, missing = runtime.missing_models()

    assert ok is False
    assert missing == ["chat-model"]


def test_katalog_okunamazsa_bilmiyorum_doner():
    """'Diskte yok' ile 'bakamadım' farklı şeyler; ikincisi None olmalı."""

    def broken_factory(name):
        raise RuntimeError("Foundry Local kurulu değil")

    runtime = make_runtime(manager_factory=broken_factory)

    assert runtime.models_cached() is None
    assert runtime.missing_models() == (False, None)
