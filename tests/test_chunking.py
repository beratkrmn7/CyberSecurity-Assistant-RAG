"""Parçalama (chunking) testleri — model ya da veritabanı gerektirmez.

Buradaki asıl konu bir **gerçek kurulum hatası**: `data/reports` altındaki 11
raporun 8'i, noktalama içermeyen IOC/hash tabloları yüzünden tek parçada
6122 karaktere kadar çıkan chunk üretiyordu. Ölçümde 3062 karakterlik bir chunk
3.0 saniyede vektörleniyor, 5108 karakterlik 18.1, 6122 karakterlik 40.8
saniyede; yük altında Foundry Local isteği "Operation was cancelled" ile iptal
ediyor ve ingest tamamen düşüyordu.

Sebep `smart_chunk_text`'teydi: kelime limitini **tek başına** aşan bir cümle
hiç bölünmüyor, olduğu gibi parçaya konuyordu.
"""

from pathlib import Path

import pytest

from src.chunking import (
    DEFAULT_MAX_WORDS,
    MAX_CHUNK_CHARS,
    MIN_CHUNK_CHARS,
    chunk_pdf,
    smart_chunk_text,
)

FIXTURE_PDF = Path(__file__).parent / "fixtures" / "sample-report.pdf"


def _words(text):
    return len(text.split())


# ── Kök neden: bölünmeyen dev "cümle" ────────────────────────────
def test_kelime_limitini_asan_tek_cumle_bolunur():
    """Noktalama içermeyen uzun metin tek chunk olarak kalmamalı."""
    sentence = " ".join(f"token{i}" for i in range(DEFAULT_MAX_WORDS * 4))

    chunks = smart_chunk_text(sentence)

    assert len(chunks) > 1
    assert all(_words(c) <= DEFAULT_MAX_WORDS for c in chunks)


def test_ioc_tablosu_karakter_sinirini_asmaz():
    """Asıl kurulumu düşüren şekil: noktalama yok, sözcükler çok uzun (hash'ler)."""
    hashes = " ".join("a" * 64 for _ in range(200))

    chunks = smart_chunk_text(hashes)

    assert chunks
    assert all(len(c) <= MAX_CHUNK_CHARS for c in chunks)


def test_hicbir_chunk_karakter_sinirini_asmaz_noktalama_varken():
    """Cümleler kısa ama toplamı büyükse de sınır korunmalı."""
    text = " ".join(f"{'x' * 200} bir cumle {i}." for i in range(80))

    chunks = smart_chunk_text(text)

    assert chunks
    assert all(len(c) <= MAX_CHUNK_CHARS for c in chunks)


def test_tek_bir_uzun_sozcuk_kendi_parcasinda_kalir():
    """Bölünemeyen tek sözcük diğer içeriği de sınırın üstüne taşımamalı."""
    blob = "b" * (MAX_CHUNK_CHARS * 2)
    text = f"kisa bir cumle. {blob} sonra devam eder."

    chunks = smart_chunk_text(text)

    # Bölünemeyen sözcüğün kendisi hariç her parça sınırın altında olmalı.
    assert [len(c) for c in chunks if blob not in c and len(c) > MAX_CHUNK_CHARS] == []


# ── Var olan davranış korunuyor mu ───────────────────────────────
def test_normal_duz_metin_cumle_butunlugunu_korur():
    text = "Birinci cumle burada. Ikinci cumle burada. Ucuncu cumle burada."

    chunks = smart_chunk_text(text)

    assert chunks == [text]


def test_ardisik_parcalar_ortusur():
    """Örtüşme parça sınırına denk gelen bilginin kaybolmasını engelliyor."""
    text = " ".join(f"cumle numarasi {i} burada duruyor." for i in range(120))

    chunks = smart_chunk_text(text, max_words=50, overlap_words=10)

    assert len(chunks) > 2
    for earlier, later in zip(chunks, chunks[1:]):
        tail = " ".join(earlier.split()[-5:])
        assert tail in later


def test_kelime_limiti_asilmaz():
    text = " ".join(f"cumle {i} burada." for i in range(200))

    chunks = smart_chunk_text(text, max_words=40, overlap_words=8)

    assert all(_words(c) <= 40 for c in chunks)


# ── PDF yolu ─────────────────────────────────────────────────────
@pytest.mark.skipif(not FIXTURE_PDF.exists(), reason="örnek PDF yok")
def test_fixture_pdf_chunklari_sinirlarin_altinda():
    chunks = chunk_pdf(str(FIXTURE_PDF))

    assert chunks
    assert all(len(c) <= MAX_CHUNK_CHARS for c in chunks)
    assert all(_words(c) <= DEFAULT_MAX_WORDS for c in chunks)
    assert all(len(c) >= MIN_CHUNK_CHARS for c in chunks)
