"""Arayüzün istek gövdesi ve oturum sıfırlaması — davranış olarak sınanıyor.

Neden ayrı bir dosya ve neden Node: `web/app.js` tarayıcı için yazılmış, yükleme
anında DOM okuyor, dolayısıyla tümüyle import edilemiyor. Ama gövde kurgusu ve
oturum sıfırlaması saf fonksiyonlar (`buildHistory`, `askBody`, `newSessionId`,
`resetConversation`) — kaynaktan çıkarılıp Node ile **gerçekten çalıştırılıyor**.
Böylece test, dosyada bir kalıp aramak yerine davranışı ölçüyor.

İki hata bu dosyada kilitleniyor:

1. Başarısız asistan mesajları `state.messages` içinde kalıyor ve bir sonraki
   `/api/ask` gövdesine geçmiş olarak ekleniyordu. İçerikleri arayüz için
   üretilmiş HTML bildirimleri olduğu için modele şöyle bir "cevap" gidiyordu:

       <b>Hata</b>Model yanıt üretemedi.

2. "Yeni sohbet" yalnızca `state.messages`'ı boşaltıyor, `state.sessionId`'yi
   koruyordu. Sunucu son turun chunk'larını oturum kimliğine göre sakladığı için
   (`server.py`, `_remember_chunks` / `_recall_chunks`) temizlikten sonraki ilk
   belirsiz takip sorusu ÖNCEKİ konuşmanın kayıtlarına bağlanabiliyordu.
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

# Node'un `crypto` genel değişkenini kaldırır: `newSessionId` yedek yoluna düşer.
# Yedek yol yalnızca güvenli olmayan bağlamlarda (ör. LAN üzerinden `http://`)
# çalıştığı için burada zorlanmadan hiç sınanmazdı.
NO_CRYPTO = (
    'Object.defineProperty(globalThis, "crypto", '
    "{ value: undefined, configurable: true });\n"
)


def _extract_function(name: str) -> str:
    """Üst düzey bir fonksiyonu app.js'ten çıkarır.

    Fonksiyon üst düzeyde tanımlı olduğu için kapanış parantezi satır başındadır;
    çıkarma buna dayanıyor. Kalıp bulunamazsa test **başarısız olur**, sessizce
    geçmez — fonksiyon yeniden adlandırılırsa bunu bilmek istiyoruz.
    """
    source = APP_JS.read_text(encoding="utf-8")
    match = re.search(rf"^function {name}\(.*?^\}}", source, re.S | re.M)
    assert match, f"app.js içinde üst düzey `{name}` fonksiyonu bulunamadı"
    return match.group(0)


def run_js(names: list[str], body: str):
    """Adı verilen fonksiyonları çıkarır, `body` ile birlikte Node'da koşturur.

    `body` sonucu `process.stdout`'a JSON olarak yazmalı.
    """
    script = "\n".join(_extract_function(n) for n in names) + "\n" + body
    result = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def build_history(messages: list[dict]) -> list[dict]:
    """`buildHistory`'yi Node ile çalıştırıp sonucu Python'a döndürür."""
    return run_js(
        ["buildHistory"],
        "process.stdout.write(JSON.stringify(buildHistory("
        + json.dumps(messages, ensure_ascii=False)
        + ")));",
    )


def _js_state(session_id: str, messages: list[dict]) -> str:
    """Testlerde kullanılan asgari `state` nesnesi (app.js'teki alanlarla aynı)."""
    return (
        "const state = {"
        f"  sessionId: {json.dumps(session_id)},"
        f"  messages: {json.dumps(messages, ensure_ascii=False)},"
        "  severities: new Set(),"
        "  sources: new Set(),"
        "};"
    )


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


# ── "Yeni sohbet" gerçekten yeni bir oturum açar ─────────────────
# Sunucu son turun chunk'larını `session_id` altında saklıyor. Kimlik
# değişmezse temizlenmiş sohbetten sonraki belirsiz bir takip sorusu önceki
# konuşmanın kayıtlarını kullanabilir; kullanıcı bunu göremez.

RESET_FNS = ["newSessionId", "resetConversation"]


def _reset(session_id: str = "oturum-1", messages: list[dict] | None = None) -> dict:
    """`resetConversation`'ı çalıştırır, öncesini ve sonrasını döndürür."""
    body = (
        _js_state(session_id, messages or [])
        + "const before = state.sessionId;"
        "resetConversation(state);"
        "process.stdout.write(JSON.stringify({"
        "  before, after: state.sessionId, messages: state.messages,"
        "}));"
    )
    return run_js(RESET_FNS, body)


def test_yeni_sohbet_mesajlari_temizliyor():
    sonuc = _reset(messages=[
        {"role": "user", "content": "Lazarus grubu?"},
        {"role": "assistant", "content": "Lazarus phishing kullanıyor."},
    ])

    assert sonuc["messages"] == []


def test_yeni_sohbet_oturum_kimligini_yeniden_atiyor():
    sonuc = _reset(session_id="onceki-oturum")

    assert sonuc["before"] == "onceki-oturum"
    assert sonuc["after"] != "onceki-oturum", "oturum kimliği aynı kalmış"
    assert sonuc["after"], "yeni oturum kimliği boş olamaz"


def test_sonraki_istek_yeni_oturum_kimligini_kullaniyor():
    """Asıl iddia: sıfırlamadan sonraki `/api/ask` gövdesi yeni kimliği taşır."""
    body = (
        _js_state("onceki-oturum", [
            {"role": "user", "content": "Lazarus grubu?"},
            {"role": "assistant", "content": "Lazarus phishing kullanıyor."},
            {"role": "user", "content": "peki ya fidye yazılımı?"},
        ])
        + 'const once = askBody(state, "peki ya fidye yazılımı?");'
        "resetConversation(state);"
        'const sonra = askBody(state, "Apache zafiyetleri?");'
        "process.stdout.write(JSON.stringify({ once, sonra }));"
    )

    sonuc = run_js(["buildHistory", "askBody"] + RESET_FNS, body)

    assert sonuc["once"]["session_id"] == "onceki-oturum"
    assert sonuc["sonra"]["session_id"] != sonuc["once"]["session_id"]
    assert sonuc["sonra"]["history"] == [], "geçmiş de sıfırlanmalıydı"
    assert sonuc["sonra"]["question"] == "Apache zafiyetleri?"


def test_ust_uste_sifirlamalar_hep_farkli_kimlik_uretiyor():
    """Aynı milisaniyede iki kez tıklanırsa da kimlik tekrar etmemeli."""
    body = (
        "const gorulen = [];"
        "for (let i = 0; i < 500; i++) gorulen.push(newSessionId());"
        "process.stdout.write(JSON.stringify(gorulen));"
    )

    kimlikler = run_js(["newSessionId"], body)

    assert len(set(kimlikler)) == 500, "oturum kimliği tekrar etti"


def test_yedek_kimlik_guvenli_olmayan_baglamda_da_benzersiz():
    """`crypto.randomUUID` yokken de (LAN üzerinden `http://`) tekrar olmamalı."""
    body = (
        NO_CRYPTO
        + "const gorulen = [];"
        "for (let i = 0; i < 500; i++) gorulen.push(newSessionId());"
        "process.stdout.write(JSON.stringify("
        "  { benzersiz: new Set(gorulen).size, ornek: gorulen[0] }"
        "));"
    )

    sonuc = run_js(["newSessionId"], body)

    assert sonuc["benzersiz"] == 500, "yedek yol aynı kimliği iki kez üretti"
    assert "-" in sonuc["ornek"], "yedek kimlik rastgele sonek taşımalı"


# ── Kaynak sözleşmesi ────────────────────────────────────────────

def test_istek_govdesi_buildHistory_kullanir():
    """Fonksiyon var ama çağrılmıyorsa düzeltme etkisiz olurdu."""
    source = APP_JS.read_text(encoding="utf-8")

    assert "history: buildHistory(s.messages)" in source, (
        "istek gövdesi geçmişi `buildHistory` ile kurmuyor"
    )
    assert "body: JSON.stringify(askBody(state, question))" in source, (
        "`ask` istek gövdesini `askBody` ile kurmuyor"
    )
