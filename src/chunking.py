"""Metin çıkarma ve parçalama (chunking) yardımcıları.

Bu modül bilinçli olarak bağımsız tutulmuştur: ne Streamlit'e ne de Foundry
Local SDK'sına ihtiyaç duyar. Böylece hem ingestion betiği hem de çalışma
zamanı (runtime) aynı parçalama mantığını kullanır ve kod tekrarı olmaz.
"""

import os
import re

DEFAULT_MAX_WORDS = 150
DEFAULT_OVERLAP_WORDS = 30
MIN_CHUNK_CHARS = 50

# Karakter üst sınırı. Kelime limiti tek başına yetmiyor: CTI raporlarındaki
# IOC/hash tabloları noktalama içermediği için tek bir dev "cümle" olarak
# çıkıyor ve sözcükleri de uzun (64 karakterlik SHA-256'lar).
#
# Sınır ölçümle seçildi — embedding maliyeti uzunlukla doğrusal değil:
#
#     3062 karakter ->  3.0 sn        5108 karakter -> 18.1 sn
#     6122 karakter -> 40.8 sn (yük altında "Operation was cancelled")
#
# 3000 karaktere kadar süre düz; ötesinde patlıyor ve Foundry Local isteği
# iptal edip ingest'i tamamen düşürüyor. Sınır o düz bölgenin ucunda.
MAX_CHUNK_CHARS = 3000


class PdfExtractionError(RuntimeError):
    """PDF okunamadı: bozuk, şifreli ya da aslında PDF değil.

    Ayrı bir tip olmasının somut sebebi var. PyPDF2 kendi hata sınıflarını
    (`PdfReadError`, `EmptyFileError`, `DependencyError` ...) fırlatıyor ve bu
    hata iki ayrı yerde yukarı kaçıyordu:

      * `POST /api/upload` — geçersiz bir dosya 500 (ham stack trace) veriyordu,
        oysa bu kullanıcı hatası: doğru cevap 400.
      * `scripts/ingest_data.py` — `data/reports/` içindeki **tek** okunamayan
        dosya 45 dakikalık kurulumun tamamını düşürüyordu.

    Çağıranların PyPDF2'yi import etmesi gerekmesin diye hata burada tek bir
    tipe sarmalanıyor.
    """


def _split_oversized(sentence, max_words, max_chars):
    """Tek başına sınırları aşan bir "cümleyi" kelime pencerelerine böler.

    Noktalama içermeyen tablolar cümle ayırıcısına takılmıyor; bölünmezse
    parça sınırsız büyüyor. Sözcük sınırlarında kesiyoruz: bir hash'i ya da
    alan adını ortadan bölmek onu aranamaz hâle getirirdi.

    Tek bir sözcük `max_chars`'tan uzunsa bölünmeden kendi parçasında kalır —
    uydurma bir yerde kesmektense sınırın aşıldığı görünür olsun.
    """
    parts = []
    current = []
    current_chars = 0

    for word in sentence.split():
        extra = len(word) + (1 if current else 0)
        if current and (len(current) + 1 > max_words or current_chars + extra > max_chars):
            parts.append(" ".join(current))
            current, current_chars, extra = [], 0, len(word)
        current.append(word)
        current_chars += extra

    if current:
        parts.append(" ".join(current))
    return parts


def _overlap_tail(sentences, overlap_words):
    """Sonraki parçaya taşınacak son cümleleri seçer (en fazla `overlap_words`)."""
    tail = []
    count = 0
    for sentence in reversed(sentences):
        words = len(sentence.split())
        if count + words > overlap_words:
            break
        tail.insert(0, sentence)
        count += words
    return tail


def smart_chunk_text(
    text,
    max_words=DEFAULT_MAX_WORDS,
    overlap_words=DEFAULT_OVERLAP_WORDS,
    max_chars=MAX_CHUNK_CHARS,
):
    """Metni cümle bütünlüğünü koruyarak parçalara böler.

    Klasik "her N kelimede bir kes" yaklaşımı cümleleri ortadan bölüp anlam
    kaybına yol açar. Burada önce cümlelere ayırıyoruz, sonra kelime limitine
    kadar cümleleri grupluyoruz. Ardışık parçalar arasında `overlap_words`
    kadar örtüşme bırakılır ki parça sınırına denk gelen bilgi kaybolmasın.

    Parçalar hem `max_words` hem `max_chars` sınırına uyar. Sınırları tek
    başına aşan bir cümle önce kelime pencerelerine bölünür; eski sürüm onu
    olduğu gibi parçaya koyuyor ve 6122 karakterlik chunk'lar üretiyordu.
    """
    sentences = re.split(r"(?<=[.!?])\s+", text.replace("\n", " "))

    # Hiçbir birim tek başına sınırı aşmasın: gruplama ancak o zaman sınırı
    # koruyabilir.
    units = []
    for sentence in sentences:
        sentence = sentence.strip()
        if not sentence:
            continue
        if len(sentence.split()) > max_words or len(sentence) > max_chars:
            units.extend(_split_oversized(sentence, max_words, max_chars))
        else:
            units.append(sentence)

    chunks = []
    current = []
    current_words = 0
    current_chars = 0

    for unit in units:
        unit_words = len(unit.split())
        extra = len(unit) + (1 if current else 0)

        if current and (current_words + unit_words > max_words
                        or current_chars + extra > max_chars):
            chunks.append(" ".join(current))

            current = _overlap_tail(current, overlap_words)
            # Örtüşme, sınırı zaten dolduran bir birimin önüne geçmemeli;
            # aksi hâlde "örtüşme + birim" yeniden sınırı aşardı.
            if current and len(" ".join(current)) + 1 + len(unit) > max_chars:
                current = []
            current_words = sum(len(s.split()) for s in current)
            current_chars = len(" ".join(current))
            extra = len(unit) + (1 if current else 0)

        current.append(unit)
        current_words += unit_words
        current_chars += extra

    if current:
        chunks.append(" ".join(current))

    return chunks


def extract_pdf_text(pdf_path):
    """PDF'i düz metne çevirir. Metin katmanı olmayan sayfaları atlar.

    Dosya okunamazsa `PdfExtractionError` fırlatır. Dosya sistemi hataları
    (`OSError`) bilinçli olarak sarmalanmıyor: "bu dosya bozuk" ile "bu dosya
    yok" farklı sorunlar ve farklı yerlerde ele alınmaları gerekiyor.
    """
    import PyPDF2

    with open(pdf_path, "rb") as f:
        try:
            reader = PyPDF2.PdfReader(f)
            pages = []
            for page in reader.pages:
                # Taranmış (görsel) sayfalarda extract_text() None dönebilir
                pages.append(page.extract_text() or "")
        except OSError:
            raise
        except Exception as e:  # noqa: BLE001 - PyPDF2 birçok farklı tip fırlatıyor
            raise PdfExtractionError(
                f"PDF okunamadı ({os.path.basename(pdf_path)}): {type(e).__name__}: {e}"
            ) from e
    return "\n".join(pages)


def chunk_pdf(pdf_path, max_words=DEFAULT_MAX_WORDS, overlap_words=DEFAULT_OVERLAP_WORDS):
    """PDF'i okuyup çok kısa parçaları ayıklayarak chunk listesi döndürür."""
    text = extract_pdf_text(pdf_path)
    chunks = smart_chunk_text(text, max_words=max_words, overlap_words=overlap_words)
    return [c for c in chunks if len(c.strip()) >= MIN_CHUNK_CHARS]
