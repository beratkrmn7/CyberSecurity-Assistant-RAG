"""Retrieval kapısının fonksiyonel testleri.

Proje planının Faz 3 (Hafta 5) milestone'u üç davranışı doğrulamayı istiyor:

  1. Cevap belgelerde varsa sistem ilgili bilgiyle cevap vermeli
  2. Bilgi yoksa uydurmayıp "bilmiyorum" demeli
  3. Uç durumları (boş sorgu, çok genel soru) düzgün karşılamalı

Aşağıdaki tablo bu üç maddeyi karşılar. Testler LLM'i **çağırmaz** —
`prepare_query()` cevabın üretilip üretilmeyeceğine retrieval aşamasında karar
verir, dolayısıyla kapıyı sınamak için 12 saniyelik üretimi beklemek gerekmez.
"""

import pytest

from src.rag_core import (
    MIN_SCORE,
    content_words,
    get_top_chunks,
    lexical_scores,
    prepare_query,
)

# (sorgu, cevaplanmalı mı, neden)
GATING_CASES = [
    # 1) Bilgi veritabanında var → cevaplanmalı
    ("Lazarus grubu hangi teknikleri kullanıyor?", True, "CTI raporunda var"),
    ("Apache zafiyetleri neler?", True, "CVE kayıtlarında var"),
    ("Apache'yi etkileyen kritik zafiyetler neler?", True, "CVE kayıtlarında var"),
    ("buffer overflow zafiyetleri neler?", True, "CVE kayıtlarında var"),
    ("kimlik doğrulamayı atlatan güvenlik açıkları", True, "CVE kayıtlarında var"),

    # 2) Anlamlı ama alakasız → reddedilmeli, uydurulmamalı
    ("mercimek çorbası nasıl yapılır", False, "konu veritabanı dışı"),
    ("mercimek çorbası tarifi", False, "kısa sorgu, eskiden eşiği geçiyordu"),
    ("yarın hava nasıl olacak", False, "konu veritabanı dışı"),
    ("en iyi futbol takımı hangisi", False, "konu veritabanı dışı"),
    ("kedi maması önerisi", False, "konu veritabanı dışı"),

    # 3) Uç durumlar → konu belirtmeyen sorgular
    ("cevap ver", False, "konu yok — bildirilen hata"),
    ("nasılsın", False, "sohbet, konu yok"),
    ("açıkla", False, "konu yok"),
    ("selam", False, "konu yok"),
    ("test", False, "konu yok"),
    ("", False, "boş sorgu"),
    ("   ", False, "yalnızca boşluk"),
]


@pytest.mark.db
@pytest.mark.model
@pytest.mark.parametrize(
    "query,should_answer,neden",
    GATING_CASES,
    ids=[f"{'cevapla' if c[1] else 'reddet'}::{c[0][:28] or 'bos'}" for c in GATING_CASES],
)
def test_kapi_dogru_karar_veriyor(query, should_answer, neden):
    prepared = prepare_query(query)
    assert prepared["ready"] is should_answer, (
        f"{neden}: beklenen ready={should_answer}, gelen={prepared['ready']}\n"
        f"cevap: {prepared.get('answer', '(uretilecekti)')}"
    )


@pytest.mark.db
@pytest.mark.model
def test_reddedilen_cevap_kullaniciya_yol_gosterir():
    """Red mesajı sadece 'bulunamadı' dememeli; ne yapılacağını söylemeli."""
    prepared = prepare_query("mercimek çorbası nasıl yapılır")
    assert not prepared["ready"]
    assert prepared["below_threshold"]
    assert f"{MIN_SCORE:.2f}" in prepared["answer"], "eşik değeri mesajda görünmeli"
    assert not prepared["sources"], "reddedilen soruda kaynak gösterilmemeli"


@pytest.mark.db
@pytest.mark.model
def test_iceriksiz_soru_esikten_degil_kapidan_reddedilir():
    """Ayrı bir hata sınıfı: skor değil, sorgunun kendisi yetersiz."""
    prepared = prepare_query("cevap ver")
    assert not prepared["ready"]
    assert not prepared["below_threshold"], "bu bir eşik reddi değil"
    assert "konu" in prepared["answer"].lower()


@pytest.mark.db
@pytest.mark.model
def test_cevaplanan_soruda_kaynak_dondurulur():
    prepared = prepare_query("Lazarus grubu hangi teknikleri kullanıyor?")
    assert prepared["ready"]
    assert prepared["sources"], "cevap kaynaksız dönmemeli"
    for src in prepared["sources"]:
        assert src["score"] >= MIN_SCORE
        assert src["source"] and src["id"]


@pytest.mark.db
@pytest.mark.model
def test_iceriksiz_soru_baglam_varken_onceki_kayitlara_doner():
    """'açıkla' tek başına anlamsız ama bir cevabın ardından meşru bir takip."""
    ilk = prepare_query("Lazarus grubu hangi teknikleri kullanıyor?")
    assert ilk["ready"]

    takip = prepare_query("açıkla", previous_chunks=ilk["chunks"])
    assert takip["ready"], "bağlam varken içeriksiz takip reddedilmemeli"
    assert takip["sources"] == ilk["sources"], "önceki turun kayıtları kullanılmalı"


@pytest.mark.db
@pytest.mark.model
def test_zamirli_takip_sorusu_calisir():
    ilk = prepare_query("Apache'yi etkileyen kritik zafiyetler neler?")
    assert ilk["ready"]

    takip = prepare_query(
        "bunları detaylandır",
        chat_history=[{"role": "user", "content": "Apache'yi etkileyen kritik zafiyetler neler?"}],
        previous_chunks=ilk["chunks"],
    )
    assert takip["ready"]


@pytest.mark.db
@pytest.mark.model
def test_eslesmeyen_filtre_llm_cagirmadan_reddedilir():
    prepared = prepare_query("Apache zafiyetleri neler?", sources=["boyle-bir-kaynak-yok"])
    assert not prepared["ready"]


@pytest.mark.db
@pytest.mark.model
def test_kaynak_filtresi_sonuclari_daraltir():
    sonuclar = get_top_chunks("zafiyet", sources=["nvd"])
    assert sonuclar
    assert all(r[1] == "nvd" for r in sonuclar)


# ── Sözcüksel sinyal (model gerekmez, yalnızca veritabanı) ───────
# Hibrit skorun ikinci bileşeni. Ölçümde alakasız ve içeriksiz sorguların
# hepsinde tam 0.000 çıktı — yanlış alarm üretmeyen tek yönlü bir kanıt.

@pytest.mark.db
@pytest.mark.parametrize("query", ["mercimek çorbası tarifi", "yarın hava nasıl olacak",
                                   "en iyi futbol takımı hangisi", "kedi maması önerisi"])
def test_sozcuksel_skor_alakasiz_sorguda_sifir(query):
    assert float(lexical_scores(query).max()) == 0.0


@pytest.mark.db
@pytest.mark.parametrize("query", ["Apache zafiyetleri", "Lazarus grubu", "buffer overflow"])
def test_sozcuksel_skor_gecen_terimde_pozitif(query):
    assert float(lexical_scores(query).max()) > 0.0


@pytest.mark.db
def test_sozcuksel_skor_iceriksiz_sorguda_sifir():
    assert content_words("cevap ver") == []
    assert float(lexical_scores("cevap ver").max()) == 0.0


@pytest.mark.db
def test_sozcuksel_skor_sinirli_araliktadir():
    """Kapsama oranı olduğu için [0,1] dışına çıkmamalı."""
    skorlar = lexical_scores("Apache Windows Lazarus phishing zafiyet")
    assert 0.0 <= float(skorlar.min())
    assert float(skorlar.max()) <= 1.0


# ── `used_embedding` sözleşmesi ──────────────────────────────────
# Sunucu model yükleme metriklerini bu alana göre dolduruyor: alan yanlışsa
# "bu istek model yükledi" raporu da yanlış olur. Buradaki üç yol embedding
# **hesaplamadan** sonuçlandığı için model gerektirmiyor; dolayısıyla CI'de de
# koşuyorlar. Bu bölüm gerçek bir hatadan doğdu: alan yalnızca normal retrieval
# dalında atanmıştı ve bağlamlı takip sorusu yolu `UnboundLocalError` veriyordu.

def test_bos_sorgu_embedding_kullanmaz():
    sonuc = prepare_query("")

    assert sonuc["ready"] is False
    assert sonuc["used_embedding"] is False


def test_iceriksiz_sorgu_baglamsiz_embedding_kullanmaz():
    """"cevap ver" içerik kapısında durur: embedding hiç hesaplanmaz."""
    sonuc = prepare_query("cevap ver")

    assert sonuc["ready"] is False
    assert sonuc["used_embedding"] is False


def test_baglamli_takip_sorusu_embedding_kullanmadan_cevaplanir():
    """"açıkla" + önceki kayıtlar → yeni arama yok, model istemcisi yok.

    Regresyon: bu yol `used_embedding` atanmadan `return`'e ulaşıyordu.
    """
    onceki = [(0.51, "nvd", "CVE-1", "CRITICAL", "Apache HTTP Server zafiyeti")]

    sonuc = prepare_query("açıkla", previous_chunks=onceki)

    assert sonuc["ready"] is True, "bağlamlı takip sorusu reddedilmemeli"
    assert sonuc["used_embedding"] is False, (
        "önceki kayıtlara dönen sorgu embedding hesaplamıyor"
    )
    assert sonuc["sources"], "önceki turun kaynakları taşınmalı"
