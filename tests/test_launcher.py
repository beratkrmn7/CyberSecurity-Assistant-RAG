"""`scripts/run_app.py` başlatıcısının sözleşmesi.

Betiğin tek işi var: sunucuyu **tek süreçte, tek model kopyasıyla** başlatmak.
Bu yüzden burada Uvicorn'a geçilen argümanlar test ediliyor; gerçek sunucu
başlatılmıyor (o zaten `test_api.py` içinde `TestClient` ile sınanıyor).

Neden ayrı bir test: `workers=None` sessizce yanlıştı. Uvicorn `Config`, işçi
sayısı `None` ise `WEB_CONCURRENCY` ortam değişkenine bakar. `WEB_CONCURRENCY=4`
ayarlanmış bir kabukta bu betik dört işçi — dört ayrı model kopyası — başlatırdı
ve tek çalışma zamanı garantisi kâğıt üzerinde kalırdı.
"""

import sys
from pathlib import Path

import pytest
import uvicorn

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import run_app  # noqa: E402


@pytest.fixture
def uvicorn_cagrisi(monkeypatch):
    """`uvicorn.run`'ı yakalar: sunucu açılmadan argümanları görebilelim."""
    yakalanan = {}

    def sahte_run(app, **kwargs):
        yakalanan["app"] = app
        yakalanan.update(kwargs)

    # `main()` içinde `import uvicorn` yapılıyor ama modül nesnesi aynı;
    # buradaki yama orada da görünür.
    monkeypatch.setattr(uvicorn, "run", sahte_run)
    return yakalanan


def test_baslatici_tek_isci_kullanir(uvicorn_cagrisi):
    run_app.main([])

    assert uvicorn_cagrisi["workers"] == 1, "tek model kopyası garantisi kayboldu"


def test_baslatici_reload_kapatir(uvicorn_cagrisi):
    """Yeniden başlatma yüklü modelleri bellekten düşürür; kapalı kalmalı."""
    run_app.main([])

    assert uvicorn_cagrisi["reload"] is False


def test_web_concurrency_isci_sayisini_degistiremez(uvicorn_cagrisi, monkeypatch):
    """Asıl regresyon: dışarıdan gelen `WEB_CONCURRENCY` yok sayılmalı.

    `workers=None` geçilseydi Uvicorn bu değişkeni okuyup dört işçi açardı.
    """
    monkeypatch.setenv("WEB_CONCURRENCY", "4")

    run_app.main([])

    assert uvicorn_cagrisi["workers"] == 1


def test_baslatici_sunucu_uygulamasini_import_yoluyla_verir(uvicorn_cagrisi):
    run_app.main([])

    assert uvicorn_cagrisi["app"] == "server:app"


def test_host_ve_port_argumanlari_gecer(uvicorn_cagrisi):
    run_app.main(["--host", "0.0.0.0", "--port", "9123"])

    assert uvicorn_cagrisi["host"] == "0.0.0.0"
    assert uvicorn_cagrisi["port"] == 9123


def test_no_preload_on_yuklemeyi_kapatir(uvicorn_cagrisi, monkeypatch):
    # `setenv` önce çağrılıyor ki `main()` ortamı değiştirse bile test sonunda
    # eski değer geri gelsin.
    monkeypatch.setenv("PRELOAD_MODELS", "true")

    run_app.main(["--no-preload"])

    assert run_app.preload_setting() is False


def test_varsayilan_on_yukleme_acik(monkeypatch):
    monkeypatch.delenv("PRELOAD_MODELS", raising=False)

    assert run_app.preload_setting() is True
