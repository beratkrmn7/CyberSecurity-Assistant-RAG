"""Metin çıkarma ve parçalama (chunking) yardımcıları.

Bu modül bilinçli olarak bağımsız tutulmuştur: ne Streamlit'e ne de Foundry
Local SDK'sına ihtiyaç duyar. Böylece hem ingestion betiği hem de çalışma
zamanı (runtime) aynı parçalama mantığını kullanır ve kod tekrarı olmaz.
"""

import re

DEFAULT_MAX_WORDS = 150
DEFAULT_OVERLAP_WORDS = 30
MIN_CHUNK_CHARS = 50


def smart_chunk_text(text, max_words=DEFAULT_MAX_WORDS, overlap_words=DEFAULT_OVERLAP_WORDS):
    """Metni cümle bütünlüğünü koruyarak parçalara böler.

    Klasik "her N kelimede bir kes" yaklaşımı cümleleri ortadan bölüp anlam
    kaybına yol açar. Burada önce cümlelere ayırıyoruz, sonra kelime limitine
    kadar cümleleri grupluyoruz. Ardışık parçalar arasında `overlap_words`
    kadar örtüşme bırakılır ki parça sınırına denk gelen bilgi kaybolmasın.
    """
    sentences = re.split(r"(?<=[.!?])\s+", text.replace("\n", " "))

    chunks = []
    current_chunk_sentences = []
    current_word_count = 0

    for sentence in sentences:
        sentence = sentence.strip()
        if not sentence:
            continue

        word_count = len(sentence.split())

        if current_word_count + word_count <= max_words:
            current_chunk_sentences.append(sentence)
            current_word_count += word_count
        else:
            if current_chunk_sentences:
                chunks.append(" ".join(current_chunk_sentences))

            # Örtüşme: sondaki cümleleri overlap_words limitine kadar sakla
            overlap_sentences = []
            overlap_count = 0
            for s in reversed(current_chunk_sentences):
                s_words = len(s.split())
                if overlap_count + s_words <= overlap_words:
                    overlap_sentences.insert(0, s)
                    overlap_count += s_words
                else:
                    break

            current_chunk_sentences = overlap_sentences + [sentence]
            current_word_count = sum(len(s.split()) for s in current_chunk_sentences)

    if current_chunk_sentences:
        chunks.append(" ".join(current_chunk_sentences))

    return chunks


def extract_pdf_text(pdf_path):
    """PDF'i düz metne çevirir. Metin katmanı olmayan sayfaları atlar."""
    import PyPDF2

    with open(pdf_path, "rb") as f:
        reader = PyPDF2.PdfReader(f)
        pages = []
        for page in reader.pages:
            # Taranmış (görsel) sayfalarda extract_text() None dönebilir
            pages.append(page.extract_text() or "")
    return "\n".join(pages)


def chunk_pdf(pdf_path, max_words=DEFAULT_MAX_WORDS, overlap_words=DEFAULT_OVERLAP_WORDS):
    """PDF'i okuyup çok kısa parçaları ayıklayarak chunk listesi döndürür."""
    text = extract_pdf_text(pdf_path)
    chunks = smart_chunk_text(text, max_words=max_words, overlap_words=overlap_words)
    return [c for c in chunks if len(c.strip()) >= MIN_CHUNK_CHARS]
