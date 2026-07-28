"""Saf metin fonksiyonlarının testleri — model ya da veritabanı gerektirmez."""

import pytest

from src.rag_core import (
    RepetitionGuard,
    _disable_thinking,
    _without_thinking,
    batch_stream,
    build_search_query,
    content_words,
    needs_context,
    uses_thinking,
)


# ── İçerik kelimesi tespiti ──────────────────────────────────────
# Bu kapı, "cevap ver" gibi konu belirtmeyen sorguların eşiği sıyırıp modele
# uydurma cevap ürettirdiği hatayı kapatıyor (bkz. README > Değerlendirme).

@pytest.mark.parametrize(
    "query",
    ["cevap ver", "nasılsın", "açıkla", "anlat", "bilgi ver", "devam et",
     "ne var ne yok", "test", "selam", "tamam", "peki", ""],
)
def test_iceriksiz_sorgularda_icerik_kelimesi_kalmaz(query):
    assert content_words(query) == []


@pytest.mark.parametrize(
    "query",
    ["Apache zafiyetleri neler?", "Lazarus grubu hangi teknikleri kullanıyor?",
     "mercimek çorbası tarifi", "buffer overflow", "SOC nedir?"],
)
def test_konu_belirten_sorgularda_icerik_kelimesi_kalir(query):
    assert content_words(query)


@pytest.mark.parametrize(
    "query,expected",
    [
        ("en iyi güvenlik uygulamaları", ["guvenlik", "uygulamalari"]),
        ("en iyi futbol takımı hangisi", ["futbol", "takimi"]),
    ],
)
def test_ustunluk_belirteci_ve_soru_eki_icerik_sayilmaz(query, expected):
    """"en"/"iyi"/"hangisi" konu taşımaz; sorunun konusu geriye kalanıdır.

    "en" iki harfli olduğu için uzunluk filtresini geçiyordu ve korpusta adres
    içindeki dil kodu ("/en/") olarak 174 chunk'ta bulunuyor: alakasız bir
    sorgu sözcüksel skor kazanıyordu.
    """
    assert content_words(query) == expected


def test_icerik_kelimeleri_turkce_karakterden_bagimsiz():
    """Kullanıcılar 'açıkları' yerine 'aciklari' da yazıyor; ikisi eşit olmalı."""
    assert content_words("güvenlik açıkları") == content_words("guvenlik aciklari")


def test_guvenlik_acigi_alan_terimi_olarak_sayilir():
    """'açıkla' emir kipi içeriksiz, 'açıklar' ise alan terimi — karışmamalı."""
    assert content_words("açıkla") == []
    assert "aciklar" in content_words("uzaktan kod çalıştırmaya izin veren açıklar")


# ── Zamir (anafora) tespiti ──────────────────────────────────────

@pytest.mark.parametrize("query", ["bunları detaylandır", "bu teknikleri açıkla",
                                   "onları listele", "peki ya şunlar"])
def test_zamirli_sorular_baglam_ister(query):
    assert needs_context(query)


@pytest.mark.parametrize("query", ["Apache zafiyetleri neler?",
                                   "Lazarus grubu hangi teknikleri kullanıyor?"])
def test_konusunu_kendi_belirten_sorular_baglam_istemez(query):
    assert not needs_context(query)


def test_zamir_tespiti_turkce_karakterden_bagimsiz():
    assert needs_context("bunlari detaylandir") == needs_context("bunları detaylandır")


# ── Sorgu genişletme ─────────────────────────────────────────────

def test_gecmis_yoksa_sorgu_degismez():
    assert build_search_query("Apache zafiyetleri") == "Apache zafiyetleri"


def test_gecmis_varsa_onceki_kullanici_sorusu_eklenir():
    history = [
        {"role": "user", "content": "Lazarus grubu hangi teknikleri kullanıyor?"},
        {"role": "assistant", "content": "Lazarus spear-phishing kullanır."},
    ]
    expanded = build_search_query("bunları detaylandır", history)
    assert "Lazarus" in expanded
    assert expanded.endswith("bunları detaylandır")


def test_genisletme_asistan_cevabini_tasimaz():
    """Asistan cevabı yüzlerce token olabildiği için sorgu vektörünü seyreltir."""
    history = [
        {"role": "user", "content": "Apache zafiyetleri"},
        {"role": "assistant", "content": "BENZERSIZ_ASISTAN_METNI"},
    ]
    assert "BENZERSIZ_ASISTAN_METNI" not in build_search_query("bunları açıkla", history)


# ── Tekrar denetimi ──────────────────────────────────────────────

def test_tekrarlanan_cumle_yakalanir():
    guard = RepetitionGuard()
    assert not guard.feed("Lazarus grubu phishing teknikleri kullanır. ")
    assert guard.feed("Lazarus grubu phishing teknikleri kullanır. ")


def test_farkli_cumleler_tetiklemez():
    guard = RepetitionGuard()
    assert not guard.feed("Birinci cümle burada tamamen bitiyor. ")
    assert not guard.feed("İkinci cümle bambaşka kelimelerden oluşuyor. ")
    assert not guard.feed("Üçüncü cümle de öncekilere hiç benzemiyor. ")


def test_yarim_cumle_tetiklemez():
    """Cümle sonu gelmeden imza çıkarılmamalı, yoksa akış erken kesilir."""
    guard = RepetitionGuard()
    for parcali in ["Lazarus ", "grubu ", "phishing ", "teknikleri "]:
        assert not guard.feed(parcali)


def test_cumle_ici_obek_dongusu_yakalanir():
    """Ölçülen gerçek hata: model cümleyi hiç bitirmeden aynı öbeği yineliyordu.

    Cümle imzası noktalamaya dayandığı için bu vakada hiç hesaplanmıyordu ve
    üretim 400 token limitine kadar sürüyordu (1139 karakter, 18.2 saniye).
    """
    guard = RepetitionGuard()
    tetikledi = False
    for _ in range(30):
        if guard.feed("bir sonucu vermesi yoluyla, "):
            tetikledi = True
            break
    assert tetikledi, "cümle içi öbek döngüsü yakalanmadı"


def test_obek_dongusu_limit_dolmadan_kesilir():
    """Sınır 5 tekrar; 30 yinelemenin tamamı tüketilmemeli."""
    guard = RepetitionGuard(max_phrase_repeat=5)
    tekrar = 0
    for _ in range(30):
        tekrar += 1
        if guard.feed("bir sonucu vermesi yoluyla, "):
            break
    assert tekrar <= 8, f"çok geç yakalandı ({tekrar} yineleme)"


def test_saglikli_cevap_obek_kontrolunden_gecer():
    """Normal uzunlukta, tekrarsız bir cevap kesilmemeli."""
    guard = RepetitionGuard()
    saglikli = (
        "Lazarus grubu spear-phishing kampanyalarıyla hedef sistemlere sızıyor. "
        "Tedarik zinciri saldırıları ikinci yöntem olarak öne çıkıyor. "
        "Ele geçirilen web siteleri üzerinden watering hole tekniği de kullanılıyor. "
        "Raporda ayrıca kripto para borsalarına yönelik operasyonlar anlatılıyor. "
    )
    for kelime in saglikli.split(" "):
        assert not guard.feed(kelime + " ")


def test_tekrarlanan_teknik_terim_yanlis_alarm_vermez():
    """'güvenlik açığı' gibi terimler bir cevapta birkaç kez geçebilir."""
    guard = RepetitionGuard()
    metin = (
        "Bu güvenlik açığı uzaktan kod çalıştırmaya izin veriyor. "
        "İkinci güvenlik açığı kimlik doğrulamayı atlatıyor. "
        "Üçüncü güvenlik açığı ise yetki yükseltmeye yol açıyor. "
    )
    for kelime in metin.split(" "):
        assert not guard.feed(kelime + " ")


# ── Akış toplama ─────────────────────────────────────────────────

def test_batch_stream_icerigi_birebir_korur():
    deltas = [f"parca{i} " for i in range(60)]
    assert "".join(batch_stream(deltas, min_chars=80, max_delay=999)) == "".join(deltas)


def test_batch_stream_guncelleme_sayisini_dusurur():
    deltas = ["a"] * 400
    toplu = list(batch_stream(deltas, min_chars=80, max_delay=999))
    assert len(toplu) < len(deltas) / 4


def test_batch_stream_bos_girdide_bos_doner():
    assert list(batch_stream([], min_chars=80, max_delay=999)) == []


# ── Düşünme (reasoning) modu ─────────────────────────────────────
# Qwen3 ailesi cevaptan önce <think> bloğu üretiyor. Filtre olmadan kullanıcı
# arayüzde ham etiketi görür; bloğun hiç kapanmadığı durumda ise ortada cevap
# yoktur (bkz. README > Model seçimi).

@pytest.mark.parametrize("alias", ["qwen3-4b", "qwen3-1.7b", "qwen3-0.6b"])
def test_qwen3_ailesi_dusunme_modelidir(alias):
    assert uses_thinking(alias)


@pytest.mark.parametrize("alias", ["qwen2.5-1.5b", "phi-3.5-mini", "mistral-7b-v0.2", "", None])
def test_diger_modeller_dusunme_modeli_degildir(alias):
    assert not uses_thinking(alias)


def test_no_think_isareti_son_kullanici_mesajina_eklenir():
    messages = [
        {"role": "system", "content": "Sen asistansın."},
        {"role": "user", "content": "Soru: Apache zafiyetleri?"},
    ]
    out = _disable_thinking(messages)
    assert out[-1]["content"].endswith("/no_think")
    assert out[0]["content"] == messages[0]["content"], "system mesajı değişmemeli"
    assert messages[-1]["content"] == "Soru: Apache zafiyetleri?", "girdi mutasyona uğramamalı"


def _birlestir(parcalar):
    return "".join(_without_thinking(iter(parcalar)))


def test_dusunme_blogu_akistan_ayiklanir():
    parcalar = ["<think>", "\nHmm, kullanıcı ", "ne soruyor?\n", "</think>", "\n\nApache ", "zafiyeti var."]
    assert _birlestir(parcalar) == "Apache zafiyeti var."


def test_bos_dusunme_blogu_ayiklanir():
    """/no_think verildiğinde bile model boş bir <think></think> üretiyor."""
    assert _birlestir(["<think>\n\n</think>\n\n", "Cevap burada."]) == "Cevap burada."


def test_dusunme_blogu_yoksa_metin_bozulmaz():
    parcalar = ["Apache ", "zafiyeti ", "MacOS X ", "üzerinde görülüyor."]
    assert _birlestir(parcalar) == "Apache zafiyeti MacOS X üzerinde görülüyor."


def test_tek_parcalik_akis_bozulmaz():
    assert _birlestir(["Tek parçada gelen cevap."]) == "Tek parçada gelen cevap."


def test_kapanmayan_dusunme_blogu_bos_doner():
    """Düşünme token bütçesini doldurduysa ortada cevap yok — uydurma üretme."""
    parcalar = ["<think>", "Uzun uzun düşünüyorum ", "ve hiç bitirmiyorum "] * 5
    assert _birlestir(parcalar) == ""


def test_dusunme_blogu_tek_karakterlik_parcalarla_da_ayiklanir():
    """Akış token token gelebilir; karar mantığı parça sınırlarına dayanmamalı."""
    metin = "<think>kısa düşünce</think>Gerçek cevap."
    assert _birlestir(list(metin)) == "Gerçek cevap."


def test_bosluk_onceki_dusunme_blogu_ayiklanir():
    assert _birlestir(["\n\n<think>x</think>", "Cevap."]) == "Cevap."
