"""Terminal arayüzü — RAG hattını arayüz olmadan hızlıca test etmek için."""

import sys
import time

from src.rag_core import (
    MIN_SCORE,
    ModelNotReadyError,
    get_top_chunks,
    prepare_query,
    stream_completion,
)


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

    history = []
    last_chunks = None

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

            # Hazırlık (ilk soruda model yükleme + her soruda retrieval) üretimden
            # ayrı ölçülüyor; yoksa "ilk token" süresi model yüklemeyle karışır.
            started = time.time()
            prepared = prepare_query(
                query, chat_history=history, previous_chunks=last_chunks
            )
            prep_elapsed = time.time() - started

            print("\nCevap:")
            if prepared["ready"]:
                last_chunks = prepared["chunks"]
                # Token'ları geldikçe yaz: ilk kelimeler için tüm cevabı beklemiyoruz.
                gen_started = time.time()
                first_token_at = None
                answer_parts = []
                for delta in stream_completion(prepared["messages"]):
                    if first_token_at is None:
                        first_token_at = time.time() - gen_started
                    answer_parts.append(delta)
                    print(delta, end="", flush=True)
                print()
                history.append({"role": "user", "content": query})
                history.append({"role": "assistant", "content": "".join(answer_parts)})
                parts = [f"hazırlık: {prep_elapsed:.1f}s"]
                if first_token_at is not None:
                    parts.append(f"ilk token: {first_token_at:.1f}s")
                parts.append(f"toplam: {time.time() - started:.1f}s")
                print(f"\n[{' | '.join(parts)}]")
            else:
                print(prepared["answer"])
        except ModelNotReadyError as e:
            print(f"\nHATA: {e}\n", file=sys.stderr)
            return 1

        if prepared["sources"]:
            print("\nKaynaklar:")
            for src in prepared["sources"]:
                sev = src["severity"] or "-"
                print(f"  - {src['source']} | {src['id']} | {sev} | skor: {src['score']}")
        print()

    return 0


if __name__ == "__main__":
    sys.exit(main())
