"""Foundry Local model yaşam döngüsünün tek sahibi.

Neden ayrı bir modül: modeller eskiden `rag_core` içinde modül seviyesindeki
`_clients = None` değişkeninde tutuluyordu. Bu önbellek **sürece özeldir** ve iki
somut soruna yol açıyordu:

  1. `python cli_app.py` ile `uvicorn server:app` ayrı süreçlerdir, dolayısıyla
     her biri qwen3-4b'nin *kendi kopyasını* yükler. Ölçüldü: tek süreç 4.3 GB
     RSS tutuyor; iki süreç aynı anda üretim yaparken cevap süresi 31 saniyeden
     78 saniyeye çıktı (bkz. `docs/performance-investigation.md`).
  2. `if _clients is None: yükle` kalıbı kilitsizdi. İki istek aynı anda gelirse
     ikisi de yüklemeye girebiliyordu.

Bu modül üç şeyi garanti eder:

  * **Süreç başına en fazla bir yükleme** — çift kontrollü kilit.
  * **Aynı anda tek üretim** — yerel çalışma zamanı paylaşımlı; iki üretim
    paralel koşunca ikisi de yavaşlıyor (ölçüm: 28 sn → 48 sn). Sıra bekleme
    süresi ayrıca ölçülür.
  * **Yükleme yapmayan durum sorgusu** — `/api/runtime` ve `/api/meta` modeli
    belleğe almadan durum raporlayabilmeli.

`rag_core` bu modüle bağımlıdır, tersi değil: burada retrieval veya prompt
mantığı yoktur.
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Optional

from foundry_local_sdk import Configuration, FoundryLocalManager
from foundry_local_sdk.exception import FoundryLocalException

logger = logging.getLogger("ragapp.runtime")


class ModelNotReadyError(RuntimeError):
    """Foundry Local modeli diskte yok veya yüklenemedi.

    Ayrı bir tip olarak tanımlanmıştır ki arayüz katmanı bunu ham bir stack
    trace yerine anlaşılır bir mesaja çevirebilsin.
    """


class GenerationFailedError(RuntimeError):
    """Model üretim sırasında hata verdi.

    Ayrı bir tip olmasının somut bir sebebi var: bu hata eskiden yakalanıp
    **metne çevriliyor** ve akışa normal bir token gibi yazılıyordu. Sunucu da
    bunu başarılı bir cevap sanıp `generated: true` raporluyordu — yani
    başarısız bir üretim hem arayüzde hem ölçümlerde başarılı görünüyordu.

    `original` yalnızca sunucu log'una yazılır; `PUBLIC_MESSAGE` istemciye
    gider. SDK hata metni yerel dosya yolu içerebildiği için ikisi ayrı tutulur.
    """

    PUBLIC_MESSAGE = "Model yanıt üretemedi."

    def __init__(self, original: BaseException) -> None:
        super().__init__(f"{type(original).__name__}: {original}")
        self.original = original
        self.public_message = self.PUBLIC_MESSAGE


class LoadAttribution:
    """Tek bir isteğin model yüklemesiyle ilişkisi.

    Üç durumu ayırt eder ve üçü de **kesin**dir, tahmin değil:

      * `initiated` — yüklemeyi bu istek başlattı (yani `_load_now()`'ı bu
        isteğin çağrı yığını çalıştırdı),
      * `waited`    — bu istek bir yüklemenin bitmesini bekledi (kendi
        başlattığı ya da başkasının sürdürdüğü),
      * ikisi de yanlış — çalışma zamanı zaten hazırdı ya da istek modele hiç
        dokunmadı.

    Neden zaman damgası karşılaştırması yetmiyordu: önceki sürüm "yükleme
    penceresinin başlangıcı isteğin başlangıcından sonra mı" diye bakıyordu.
    Aynı anda gelen iki soğuk istek düşünüldüğünde ikisi de yükleme
    başlamadan *önce* başlamış olur, dolayısıyla **ikisi de** yüklemeyi
    başlattığını raporlardı. Oysa `_load_lock` gereği yalnızca biri başlatır.

    Kayıt nesnesi isteğe aittir (iş parçacığına değil): SSE jeneratörü iki
    `yield` arasında farklı iş parçacıklarına taşınabiliyor. `attribute_loads()`
    yalnızca **eşzamanlı (yield içermeyen) çağrı blokları** boyunca bu nesneyi
    o anki iş parçacığına bağlar.
    """

    __slots__ = ("initiated", "waited", "wait_ms")

    def __init__(self) -> None:
        self.initiated = False
        self.waited = False
        self.wait_ms = 0.0

    def _note_wait(self, seconds: float) -> None:
        self.waited = True
        self.wait_ms += seconds * 1000

    def _note_initiated(self) -> None:
        self.initiated = True

    def __repr__(self) -> str:  # pragma: no cover - yalnızca hata ayıklama
        return (
            f"LoadAttribution(initiated={self.initiated}, "
            f"waited={self.waited}, wait_ms={self.wait_ms:.1f})"
        )


# İstemciye gönderilen yükleme hatası. Gerçek istisna metni (dosya yolları,
# site-packages, stack trace) yalnızca log'a yazılır.
MODEL_LOAD_FAILED = "MODEL_LOAD_FAILED"
PUBLIC_LOAD_ERROR = (
    "Model yüklenemedi. Ayrıntılar için sunucu loglarını ya da "
    "`python scripts/doctor.py` çıktısını kontrol edin."
)


# ── Durumlar ─────────────────────────────────────────────────────
NOT_LOADED = "not_loaded"
LOADING = "loading"
READY = "ready"
ERROR = "error"


@dataclass(frozen=True)
class GenerationSlot:
    """Üretim kilidini tutan isteğe verilen ölçüm bilgisi."""

    queue_wait_ms: float
    acquired_at: float


# ── Varsayılan SDK bağlantıları ──────────────────────────────────
# Testlerde bunların yerine sahte (fake) sürümler geçirilir; böylece 2.7 GB'lık
# modeli indirmeden eşzamanlılık sözleşmesi sınanabilir.

def default_manager_factory(app_name: str) -> Any:
    """Foundry Local yöneticisini döndürür. Model **yüklemez**.

    SDK'nın `FoundryLocalManager` sınıfı singleton'dır ve ikinci kez
    `initialize` çağrılırsa `FoundryLocalException` atar. Bu beklenen bir
    durumdur (aynı süreçte ikinci kez çağrılmış), ama gerçek bir başlatma
    hatasını yutmamak için istisna yalnızca singleton *gerçekten* kurulmuşsa
    yok sayılır.
    """
    if FoundryLocalManager.instance is not None:
        return FoundryLocalManager.instance

    try:
        FoundryLocalManager.initialize(Configuration(app_name=app_name))
    except FoundryLocalException:
        if FoundryLocalManager.instance is None:
            raise

    return FoundryLocalManager.instance


def default_client_loader(manager: Any, alias: str, kind: str) -> Any:
    """Tek bir modeli belleğe alıp ilgili istemciyi döndürür (yavaş)."""
    try:
        model = manager.catalog.get_model(alias)
        model.load()
    except Exception as e:  # SDK hataları tek bir tipte sarmalanmıyor
        raise ModelNotReadyError(
            f"'{alias}' modeli yüklenemedi. Model diske indirilmemiş olabilir. "
            f"Şu komutla indirebilirsin: python scripts/download_models.py\n"
            f"Orijinal hata: {e}"
        ) from e

    if kind == "embedding":
        return model.get_embedding_client()

    # SDK sürümleri arasında ad değişti; ikisini de destekliyoruz.
    if hasattr(model, "get_chat_client"):
        return model.get_chat_client()
    return model.create_chat_client()


class FoundryRuntime:
    """Bir süreçteki Foundry Local istemcilerinin tek sahibi.

    Bir uygulama süreci bundan **tek bir örnek** oluşturur (`rag_core.runtime`).
    İkinci bir örnek ikinci bir model kopyası demektir.
    """

    def __init__(
        self,
        app_name: str,
        chat_model: str,
        embed_model: str,
        manager_factory: Callable[[str], Any] = default_manager_factory,
        client_loader: Callable[[Any, str, str], Any] = default_client_loader,
    ) -> None:
        self.app_name = app_name
        self.chat_model = chat_model
        self.embed_model = embed_model

        self._manager_factory = manager_factory
        self._client_loader = client_loader

        # Yüklemeyi seri hale getirir. Yükleme dakikalar sürebildiği için durum
        # okuyanlar bu kilidi beklememeli — onlar `_status_lock` kullanır.
        self._load_lock = threading.Lock()
        # Yalnızca alan yayınlama/okuma sırasında tutulur (mikrosaniyeler).
        self._status_lock = threading.Lock()

        self._manager: Optional[Any] = None
        self._chat_client: Optional[Any] = None
        self._embed_client: Optional[Any] = None

        self._state = NOT_LOADED
        # İki ayrı hata alanı: `_error_internal` gerçek istisna metnidir (dosya
        # yolu, SDK ayrıntısı içerebilir) ve yalnızca log'a/yerel araçlara gider;
        # `_error_code` istemciye gönderilebilecek sabit bir koddur.
        self._error_internal: Optional[str] = None
        self._error_code: Optional[str] = None
        self._load_ms: Optional[float] = None
        self._load_count = 0

        # Yükleme sahipliği kaydı. `attribute_loads()` bir isteğin `LoadAttribution`
        # nesnesini, yalnızca eşzamanlı bir çağrı bloğu süresince o anki iş
        # parçacığına bağlar; `ensure_loaded()` yüklemeyi kimin başlattığını ve
        # kimin beklediğini buraya işaretler.
        self._attribution_slot = threading.local()

        # Üretim kapısı: yerel çalışma zamanına aynı anda tek üretim girer.
        self._generation_lock = threading.Lock()
        self._counter_lock = threading.Lock()
        self._queued = 0
        self._busy = False

    # ── Durum ────────────────────────────────────────────────────
    @property
    def state(self) -> str:
        with self._status_lock:
            return self._state

    @property
    def load_count(self) -> int:
        """Bu süreçte kaç kez model yüklendiği. Sözleşme: en fazla 1."""
        with self._status_lock:
            return self._load_count

    def is_ready(self) -> bool:
        return self.state == READY

    def get_status(self, include_disk_check: bool = False) -> dict:
        """Durum anlık görüntüsü. Model **yüklemez**.

        `include_disk_check` verilirse katalogla konuşup modellerin diskte olup
        olmadığına bakar. Bu dosya/servis erişimi gerektirebildiği için
        varsayılan olarak kapalıdır — `/api/meta` gibi sık çağrılan uçlar hızlı
        kalmalı.
        """
        with self._status_lock:
            snapshot = {
                "model_state": self._state,
                "chat_model": self.chat_model,
                "embedding_model": self.embed_model,
                "models_loaded_in_process": (
                    self._chat_client is not None and self._embed_client is not None
                ),
                "model_load_duration_ms": self._load_ms,
                "model_load_count": self._load_count,
                # Ham istisna metni **bilinçli olarak** dışarı verilmiyor: SDK
                # hataları yerel dosya yolu ve site-packages yolu içerebiliyor.
                # Ayrıntı log'da; burada yalnızca sabit bir kod ve mesaj var.
                "error_code": self._error_code,
                "error": PUBLIC_LOAD_ERROR if self._error_code else None,
            }

        with self._counter_lock:
            snapshot["generation_busy"] = self._busy
            snapshot["queued_requests"] = self._queued

        snapshot["models_cached_on_disk"] = (
            self.models_cached() if include_disk_check else None
        )
        return snapshot

    def get_internal_error(self) -> Optional[str]:
        """Gerçek istisna metni. **Yalnızca log ve yerel araçlar için.**

        HTTP yanıtına konmamalı: dosya yolu ve SDK ayrıntısı içerebilir.
        """
        with self._status_lock:
            return self._error_internal

    @contextmanager
    def attribute_loads(self, attribution: LoadAttribution) -> Iterator[LoadAttribution]:
        """Blok içinde olan yüklemeleri `attribution` nesnesine yazar.

        **Yalnızca eşzamanlı bloklarda kullanılmalı** — içine `yield` konmamalı.
        Bağlama iş parçacığı üzerinden yapılıyor; jeneratör iki `yield` arasında
        başka bir iş parçacığına taşınırsa işaret yanlış isteğe yazılırdı. Blok
        eşzamanlı olduğu sürece çağrı yığını (dolayısıyla iş parçacığı) sabittir,
        `prepare_query()` ya da `get_chat_client()` ne kadar derinde yüklerse
        yüklesin işaret doğru isteğe düşer.

        İç içe kullanım güvenli: önceki kayıt saklanıp çıkışta geri konur.
        """
        previous = getattr(self._attribution_slot, "current", None)
        self._attribution_slot.current = attribution
        try:
            yield attribution
        finally:
            self._attribution_slot.current = previous

    def _current_attribution(self) -> Optional[LoadAttribution]:
        return getattr(self._attribution_slot, "current", None)

    def models_cached(self) -> Optional[bool]:
        """Her iki model de diskte mi? Yükleme yapmaz.

        Katalog okunamazsa (Foundry Local kurulu değil) `None` döner — "hayır"
        ile "bilmiyorum" farklı şeylerdir.
        """
        ok, missing = self.missing_models()
        return ok if missing is not None else None

    def missing_models(self) -> tuple[bool, Optional[list[str]]]:
        """(hepsi diskte mi, eksik olanlar). Katalog okunamazsa (False, None)."""
        try:
            manager = self._manager_factory(self.app_name)
        except Exception as e:  # noqa: BLE001 - SDK yok/başlatılamıyor
            logger.warning("catalog_unavailable error=%s", type(e).__name__)
            return False, None

        missing = []
        for alias in (self.embed_model, self.chat_model):
            try:
                if not manager.catalog.get_model(alias).is_cached:
                    missing.append(alias)
            except Exception:  # noqa: BLE001 - katalogda yoksa da "eksik"
                missing.append(alias)
        return (not missing), missing

    # ── Yükleme ──────────────────────────────────────────────────
    def ensure_loaded(self) -> tuple[Any, Any, Any]:
        """(manager, chat_client, embed_client) döndürür; gerekiyorsa yükler.

        Çift kontrollü kilit: hızlı yolda hiç kilit alınmaz; yükleme sürerken
        gelen ikinci istek birincinin yüklediği istemcileri kullanır, ikinci bir
        yükleme başlatmaz.

        Sahiplik tam da burada belirlenir: `_load_lock`'u alıp `_load_now()`'ı
        çalıştıran **tek** çağıran yüklemeyi başlatmış olur; kilitte bekleyip
        hazır istemcileri bulan çağıran ise yalnızca beklemiştir. İkisi
        `attribute_loads()` ile bağlanmış kayda ayrı ayrı işaretlenir.
        """
        clients = self._published_clients()
        if clients is not None:
            # Hızlı yol: hazır çalışma zamanı. Ne bekleme var ne yükleme.
            return clients

        attribution = self._current_attribution()
        wait_started = time.perf_counter()

        with self._load_lock:
            # Kilidi beklerken başka bir iş parçacığı yüklemiş olabilir.
            clients = self._published_clients()
            if clients is not None:
                if attribution is not None:
                    attribution._note_wait(time.perf_counter() - wait_started)
                return clients

            if attribution is not None:
                attribution._note_initiated()
            try:
                return self._load_now()
            finally:
                # Hata durumunda da bekleme gerçekleşti; `finally` ile yazılıyor.
                if attribution is not None:
                    attribution._note_wait(time.perf_counter() - wait_started)

    def _published_clients(self) -> Optional[tuple[Any, Any, Any]]:
        with self._status_lock:
            if self._chat_client is not None and self._embed_client is not None:
                return (self._manager, self._chat_client, self._embed_client)
        return None

    def _load_now(self) -> tuple[Any, Any, Any]:
        """`_load_lock` tutulurken çağrılır. Yarım yüklenmiş istemci yayınlamaz."""
        started = time.perf_counter()
        with self._status_lock:
            self._state = LOADING
            self._error_internal = None
            self._error_code = None

        logger.info(
            "model_load_started chat=%s embed=%s", self.chat_model, self.embed_model
        )

        try:
            manager = self._manager_factory(self.app_name)
            # Yerel değişkenler: ikisi de başarılı olmadan hiçbiri yayınlanmaz.
            # Yoksa embedding yüklenip chat patladığında istemciler kısmen
            # kurulmuş görünürdü.
            embed_client = self._client_loader(manager, self.embed_model, "embedding")
            chat_client = self._client_loader(manager, self.chat_model, "chat")
        except Exception as e:
            finished = time.perf_counter()
            elapsed_ms = (finished - started) * 1000
            with self._status_lock:
                self._state = ERROR
                self._error_internal = f"{type(e).__name__}: {e}"
                self._error_code = MODEL_LOAD_FAILED
                self._load_ms = None
                self._manager = None
                self._chat_client = None
                self._embed_client = None
            # Ayrıntı yalnızca burada: log yereldir, HTTP yanıtı değil.
            logger.error(
                "model_load_failed duration_ms=%.0f error=%s detail=%s",
                elapsed_ms,
                type(e).__name__,
                e,
            )
            raise

        finished = time.perf_counter()
        elapsed_ms = (finished - started) * 1000
        with self._status_lock:
            self._manager = manager
            self._embed_client = embed_client
            self._chat_client = chat_client
            self._state = READY
            self._error_internal = None
            self._error_code = None
            self._load_ms = elapsed_ms
            self._load_count += 1

        logger.info("model_load_finished duration_ms=%.0f", elapsed_ms)
        return (manager, chat_client, embed_client)

    def get_chat_client(self) -> Any:
        return self.ensure_loaded()[1]

    def get_embedding_client(self) -> Any:
        return self.ensure_loaded()[2]

    def warm_up(self) -> dict:
        """Modelleri şimdi yükler; hatayı yutup duruma yazar.

        Arka plan iş parçacığından çağrıldığı için istisna fırlatmaz — kimse
        yakalamazdı. Sonuç `get_status()` üzerinden görünür.
        """
        try:
            self.ensure_loaded()
        except Exception as e:  # noqa: BLE001 - durum zaten ERROR'a yazıldı
            logger.warning("warmup_failed error=%s", type(e).__name__)
        return self.get_status()

    def start_background_warm_up(self) -> Optional[threading.Thread]:
        """Yüklemeyi arka planda başlatır ve hemen döner.

        Zaten yüklüyse ya da yükleme sürüyorsa yeni iş parçacığı açmaz: aynı
        `_load_lock` üzerinde beklemek boşuna bir iş parçacığı demek olurdu.
        """
        if self.state in (READY, LOADING):
            return None

        thread = threading.Thread(
            target=self.warm_up, name="foundry-warmup", daemon=True
        )
        thread.start()
        return thread

    # ── Üretim kapısı ────────────────────────────────────────────
    @contextmanager
    def generation_slot(self) -> Iterator[GenerationSlot]:
        """Üretim kilidini alır; sıra bekleme süresini ölçer.

        Kilit **her durumda** `finally` içinde bırakılır: hata, iptal ya da
        jeneratörün kapatılması sonraki isteği bloke etmemeli.
        """
        entered = time.perf_counter()
        with self._counter_lock:
            self._queued += 1

        try:
            self._generation_lock.acquire()
        except BaseException:
            with self._counter_lock:
                self._queued -= 1
            raise

        with self._counter_lock:
            self._queued -= 1
            self._busy = True

        wait_ms = (time.perf_counter() - entered) * 1000
        try:
            yield GenerationSlot(queue_wait_ms=wait_ms, acquired_at=time.perf_counter())
        finally:
            with self._counter_lock:
                self._busy = False
            self._generation_lock.release()
