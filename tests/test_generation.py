"""Üretim hatasının sözleşmesi: hata **metne çevrilmez**, tipli olarak yükselir.

Düzeltilen davranış somut: `_generate_deltas` içindeki `except` bloğu hatayı
`yield _describe_error(e)` ile akışa yazıyordu. Sunucu akıştan token gördüğü
için cevabı başarılı sayıyor, `generated: true` raporluyor ve kaynak listesini
iliştiriyordu — yani model hiç cevap üretmediği hâlde arayüzde de ölçümlerde de
başarılı bir cevap görünüyordu.

Testler **sahte bir `stream_completion` ile değil**, gerçek üretim yolundan
geçiyor: sahtelenen tek şey SDK istemcisi. Böylece `_apply_settings`,
`_raw_deltas`, `RepetitionGuard` ve düşünme bloğu ayıklaması dahil bütün zincir
sınanıyor — doğrudan istisna fırlatan bir sahte fonksiyon bu zinciri atlardı ve
regresyon geri geldiğinde test yine geçerdi.
"""

import pytest

from src import rag_core
from src.rag_core import GenerationFailedError, answer_query, stream_completion

# Gerçek SDK hata metinleri yerel dosya yolu içerebiliyor; testler bunun
# istemciye sızmadığını da doğruluyor.
SDK_HATASI = (
    "OSError: [WinError 126] modül bulunamadı: "
    r"C:\Users\berat\.cybersec-rag-assistant\site-packages\foundry\onnx.dll"
)


class SahteAyarlar:
    """SDK'nın `settings` nesnesi: `_apply_settings` bunun alanlarını yazar."""

    max_tokens = None
    temperature = None
    top_p = None
    frequency_penalty = None
    presence_penalty = None


def _parca(metin):
    """SDK'nın akış parçası biçimini taklit eder: `chunk.choices[0].delta.content`."""
    delta = type("Delta", (), {"content": metin})()
    choice = type("Choice", (), {"delta": delta})()
    return type("Chunk", (), {"choices": [choice]})()


class PatlayanIstemci:
    """`patlama_indeksi` parçasından sonra SDK hatası fırlatan sahte istemci."""

    def __init__(self, parcalar=(), patlama_indeksi=0, hata=None):
        self.settings = SahteAyarlar()
        self._parcalar = list(parcalar)
        self._patlama_indeksi = patlama_indeksi
        self._hata = hata or RuntimeError(SDK_HATASI)

    def complete_streaming_chat(self, messages):
        for i, metin in enumerate(self._parcalar):
            if i == self._patlama_indeksi:
                raise self._hata
            yield _parca(metin)
        if self._patlama_indeksi >= len(self._parcalar):
            raise self._hata


MESAJLAR = [{"role": "user", "content": "Lazarus grubu hangi teknikleri kullanıyor?"}]


def _tuket(istemci):
    """Akışı sonuna kadar tüketir; toplanan parçaları döndürür."""
    return list(
        stream_completion(MESAJLAR, chat_client=istemci, model_name="qwen3-4b")
    )


# ── Tipli hata ───────────────────────────────────────────────────
def test_uretim_hatasi_tipli_olarak_yukselir():
    with pytest.raises(GenerationFailedError):
        _tuket(PatlayanIstemci())


def test_uretim_hatasi_metne_cevrilmez():
    """Asıl regresyon: hata açıklaması cevabın içine token olarak akıyordu."""
    parcalar = []

    with pytest.raises(GenerationFailedError):
        for parca in stream_completion(
            MESAJLAR, chat_client=PatlayanIstemci(), model_name="qwen3-4b"
        ):
            parcalar.append(parca)

    assert parcalar == [], f"hata metne çevrilip akışa yazıldı: {parcalar}"


def test_kismi_uretimden_sonraki_hata_da_yukselir():
    """Model birkaç token verip sonra patlarsa da başarılı sayılmamalı.

    Akmış token'lar kullanıcıya ulaşmış olabilir; test onların korunduğunu ama
    akışın yine de hatayla bittiğini doğruluyor.
    """
    istemci = PatlayanIstemci(parcalar=["Lazarus ", "grubu "], patlama_indeksi=2)
    parcalar = []

    with pytest.raises(GenerationFailedError):
        for parca in stream_completion(
            MESAJLAR, chat_client=istemci, model_name="qwen3-4b"
        ):
            parcalar.append(parca)

    assert parcalar == ["Lazarus ", "grubu "]


def test_orijinal_istisna_korunur():
    """Sunucu log'u gerçek sebebi yazabilmeli."""
    kok = ValueError("model çöktü")

    with pytest.raises(GenerationFailedError) as hata:
        _tuket(PatlayanIstemci(hata=kok))

    assert hata.value.original is kok
    assert hata.value.__cause__ is kok


def test_dusunme_modeli_yolunda_da_tipli_hata_gelir():
    """`/no_think` ve `<think>` ayıklaması ayrı bir sarmalayıcı; orayı da geçmeli."""
    with pytest.raises(GenerationFailedError):
        _tuket(PatlayanIstemci())

    # Düşünme modu olmayan model adıyla da aynı davranış.
    with pytest.raises(GenerationFailedError):
        list(
            stream_completion(
                MESAJLAR, chat_client=PatlayanIstemci(), model_name="qwen2.5-1.5b"
            )
        )


# ── Genel mesaj yerel yol sızdırmaz ──────────────────────────────
def test_genel_mesaj_sdk_ayrintisini_tasimaz():
    """İstemciye giden metin sabit; SDK hatası yerel yol içerebiliyor."""
    with pytest.raises(GenerationFailedError) as hata:
        _tuket(PatlayanIstemci())

    genel = hata.value.public_message
    assert genel == "Model yanıt üretemedi."
    for kalip in ("C:\\", "site-packages", "onnx.dll", "WinError"):
        assert kalip not in genel, f"genel mesaj yerel ayrıntı sızdırıyor: {kalip}"


def test_basarili_uretim_etkilenmez():
    """Düzeltme normal yolu değiştirmemeli: hatasız akış aynen geçmeli."""

    class SorunsuzIstemci(PatlayanIstemci):
        def complete_streaming_chat(self, messages):
            for metin in ("Lazarus ", "phishing."):
                yield _parca(metin)

    assert _tuket(SorunsuzIstemci()) == ["Lazarus ", "phishing."]


# ── `answer_query` (yerel/toplu kullanım) ────────────────────────
def test_answer_query_basarisiz_uretimi_isaretler(monkeypatch):
    """Toplu kullanım da başarısızlığı cevap gibi döndürmemeli."""
    monkeypatch.setattr(
        rag_core,
        "prepare_query",
        lambda *a, **k: {
            "ready": True,
            "messages": MESAJLAR,
            "sources": [{"source": "nvd", "id": "CVE-1"}],
            "chunks": [],
            "below_threshold": False,
            "used_embedding": True,
        },
    )
    monkeypatch.setattr(
        rag_core,
        "stream_completion",
        lambda *a, **k: _tuket(PatlayanIstemci()),
    )

    sonuc = answer_query("Lazarus grubu hangi teknikleri kullanıyor?")

    assert sonuc["generation_failed"] is True
    # Başarısız cevaba kaynak iliştirilmemeli: o kaynaklara dayanan bir cevap yok.
    assert sonuc["sources"] == []


def test_answer_query_basarili_uretimde_isaret_koymaz(monkeypatch):
    monkeypatch.setattr(
        rag_core,
        "prepare_query",
        lambda *a, **k: {
            "ready": True,
            "messages": MESAJLAR,
            "sources": [{"source": "nvd", "id": "CVE-1"}],
            "chunks": [],
            "below_threshold": False,
            "used_embedding": True,
        },
    )
    monkeypatch.setattr(rag_core, "stream_completion", lambda *a, **k: iter(["cevap"]))

    sonuc = answer_query("Lazarus grubu hangi teknikleri kullanıyor?")

    assert sonuc["generation_failed"] is False
    assert sonuc["answer"] == "cevap"
    assert sonuc["sources"] == [{"source": "nvd", "id": "CVE-1"}]
