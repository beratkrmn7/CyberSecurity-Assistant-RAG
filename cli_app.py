"""Terminal arayüzü — RAG hattını arayüz olmadan hızlıca test etmek için."""

import sys

from src.rag_core import ModelNotReadyError, answer_query


def main():
    print("Siber Güvenlik RAG Asistanı (CLI)")
    print("Çıkmak için 'q' yaz.\n")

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
