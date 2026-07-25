"""Terminal arayüzü — RAG hattını arayüz olmadan hızlıca test etmek için."""

import sys

from src.rag_core import MIN_SCORE, ModelNotReadyError, answer_query, get_top_chunks


def show_scores(query):
    """LLM'i hiç çağırmadan retrieval skorlarını gösterir.

    MIN_SCORE eşiğini kalibre etmek için: alakalı ve alakasız sorular sorup
    skorların nerede ayrıştığına bakılır.
    """
    if not query:
        print("  kullanım: /skor <soru>")
        return

    chunks = get_top_chunks(query, top_k=5)
    if not chunks:
        print("  (veritabanı boş)")
        return
    print(f"  eşik = {MIN_SCORE:.2f}")
    for score, source, source_id, severity, _ in chunks:
        mark = "GECER" if score >= MIN_SCORE else "eler "
        print(f"  [{mark}] {score:.3f} | {source} | {source_id} | {severity or '-'}")


def main():
    print("Siber Güvenlik RAG Asistanı (CLI)")
    print("Çıkmak için 'q' yaz.")
    print("Sadece retrieval skorlarını görmek için: /skor <soru>\n")

    while True:
        try:
            query = input("Soru: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break

        if query.lower() == "q":
            break
        if not query:
            continue

        try:
            if query.startswith("/skor"):
                show_scores(query[len("/skor"):].strip())
                print()
                continue
            result = answer_query(query)
        except ModelNotReadyError as e:
            print(f"\nHATA: {e}\n", file=sys.stderr)
            return 1

        print(f"\nCevap:\n{result['answer']}")
        if result["sources"]:
            print("\nKaynaklar:")
            for src in result["sources"]:
                sev = src["severity"] or "-"
                print(f"  - {src['source']} | {src['id']} | {sev} | skor: {src['score']}")
        print()

    return 0


if __name__ == "__main__":
    sys.exit(main())
