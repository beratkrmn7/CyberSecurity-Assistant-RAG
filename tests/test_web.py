"""Arayüzün sunucuya gönderdiği sohbet geçmişinin sözleşmesi.

Neden ayrı bir dosya ve neden Node: `web/app.js` tarayıcı için yazılmış, yükleme
anında DOM okuyor, dolayısıyla tümüyle import edilemiyor. Ama geçmiş kurgusu saf
bir fonksiyon (`buildHistory`) — kaynaktan çıkarılıp Node ile **gerçekten
çalıştırılıyor**. Böylece test, dosyada bir kalıp aramak yerine davranışı ölçüyor.

Düzeltilen hata: başarısız asistan mesajları `state.messages` içinde kalıyor ve
bir sonraki `/api/ask` gövdesine geçmiş olarak ekleniyordu. İçerikleri arayüz
için üretilmiş HTML bildirimleri olduğu için modele şöyle bir "cevap" gidiyordu:

    <b>Hata</b>Model yanıt üretemedi.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
APP_JS = ROOT / "web" / "app.js"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="Node.js kurulu değil (arayüz testi atlanır)"
)


def _extract_build_history() -> str:
    """`buildHistory` fonksiyonunu app.js'ten çıkarır.

    Fonksiyon üst düzeyde tanımlı olduğu için kapanış parantezi satır başındadır;
    çıkarma buna dayanıyor. Kalıp bulunamazsa test **başarısız olur**, sessizce
    geçmez — fonksiyon yeniden adlandırılırsa bunu bilmek istiyoruz.
    """
    source = APP_JS.read_text(encoding="utf-8")
    match = re.search(r"^function buildHistory\(.*?^\}", source, re.S | re.M)
    assert match, "app.js içinde üst düzey `buildHistory` fonksiyonu bulunamadı"
    return match.group(0)


def build_history(messages: list[dict]) -> list[dict]:
    """`buildHistory`'yi Node ile çalıştırıp sonucu Python'a döndürür."""
    script = (
        _extract_build_history()
        + "\nprocess.stdout.write(JSON.stringify(buildHistory("
        + json.dumps(messages, ensure_ascii=False)
        + ")));"
    )
    result = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


# ── Başarısız mesajlar geçmişe girmez ────────────────────────────

def test_basarisiz_cevap_sonraki_isteğe_gonderilmez():
    mesajlar = [
        {"role": "user", "content": "Lazarus grubu hangi teknikleri kullanıyor?"},
        {
            "role": "assistant",
            "content": "<b>Hata</b>Model yanıt üretemedi.",
            "failed": True,
        },
        {"role": "user", "content": "peki ya phishing?"},  # şu an sorulan soru
    ]

    history = build_history(mesajlar)

    assert history == [
        {"role": "user", "content": "Lazarus grubu hangi teknikleri kullanıyor?"}
    ]


def test_hata_html_i_prompt_a_sizmaz():
    """Somut kontrol: gönderilen hiçbir içerik arayüz biçimlendirmesi taşımamalı."""
    mesajlar = [
        {"role": "user", "content": "soru"},
        {"role": "assistant", "content": "<b>Hata</b>Model yanıt üretemedi.", "failed": True},
        {"role": "user", "content": "başka soru"},
        {"role": "assistant", "content": "<b>Bağlantı hatası</b>fetch failed", "failed": True},
        {"role": "user", "content": "şimdiki soru"},
    ]

    history = build_history(mesajlar)

    icerikler = " ".join(m["content"] for m in history)
    for kalip in ("<b>", "Hata", "Bağlantı hatası", "fetch failed"):
        assert kalip not in icerikler, f"arayüz metni geçmişe sızdı: {kalip}"


def test_iptal_edilen_uretim_de_dusurulur():
    """Bağlantı hatası yolu da `failed` işaretliyor; o da geçmişe girmemeli."""
    mesajlar = [
        {"role": "user", "content": "soru"},
        {"role": "assistant", "content": "<b>Bağlantı hatası</b>NetworkError", "failed": True},
        {"role": "user", "content": "yeni soru"},
    ]

    assert build_history(mesajlar) == [{"role": "user", "content": "soru"}]


# ── Başarılı ve reddedilen geçmiş korunur ────────────────────────

def test_basarili_cevaplar_geçmişte_kalir():
    mesajlar = [
        {"role": "user", "content": "Lazarus grubu?"},
        {"role": "assistant", "content": "Lazarus phishing kullanıyor.", "sources": [1]},
        {"role": "user", "content": "peki ya fidye yazılımı?"},
    ]

    history = build_history(mesajlar)

    assert history == [
        {"role": "user", "content": "Lazarus grubu?"},
        {"role": "assistant", "content": "Lazarus phishing kullanıyor."},
    ]


def test_reddedilen_cevap_geçmişte_kalir():
    """Red bir hata değil, gerçek bir cevaptır: takip soruları ona dayanabilir."""
    mesajlar = [
        {"role": "user", "content": "mercimek çorbası tarifi"},
        {
            "role": "assistant",
            "content": "Bu soruyla ilgili bilgi veritabanında bulunamadı.",
            "refused": True,
        },
        {"role": "user", "content": "peki Apache zafiyetleri?"},
    ]

    history = build_history(mesajlar)

    assert len(history) == 2
    assert history[1]["role"] == "assistant"


def test_son_mesaj_her_zaman_dusurulur():
    """Son mesaj şu an sorulan sorudur; gövdede ayrı alanda gidiyor."""
    mesajlar = [{"role": "user", "content": "tek soru"}]

    assert build_history(mesajlar) == []


def test_bos_gecmis_bos_doner():
    assert build_history([]) == []


# ── Kaynak sözleşmesi ────────────────────────────────────────────

def test_istek_govdesi_buildHistory_kullanir():
    """Fonksiyon var ama çağrılmıyorsa düzeltme etkisiz olurdu."""
    source = APP_JS.read_text(encoding="utf-8")

    assert "history: buildHistory(state.messages)" in source, (
        "istek gövdesi geçmişi `buildHistory` ile kurmuyor"
    )
