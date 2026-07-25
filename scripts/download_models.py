"""Foundry Local modellerini önceden indirir.

Uygulamayı ilk kez çalıştırdığında modeller (toplam ~2.3 GB) otomatik iner,
ama bu indirme uygulamanın içinde olduğu için arayüz uzun süre bekler ve
indirme yarımken soru sorarsan "Model path does not exist" hatası alırsın.
Bu betik indirmeyi ayrı ve görünür bir adıma çeker.
"""

import os
import sys
import time

from dotenv import load_dotenv
from foundry_local_sdk import Configuration, FoundryLocalManager

load_dotenv()

APP_NAME = os.getenv("APP_NAME", "cybersec-rag-assistant")
MODEL_NAME = os.getenv("MODEL_NAME", "qwen2.5-1.5b")
EMBED_MODEL = os.getenv("EMBED_MODEL", "qwen3-embedding-0.6b")


def download(model, alias):
    state = {"last": -10.0, "t0": time.time()}

    def on_progress(pct):
        if pct - state["last"] >= 10.0 or pct >= 100.0:
            state["last"] = pct
            print(f"  {alias}: %{pct:.1f}  ({time.time() - state['t0']:.0f}s)", flush=True)

    model.download(progress_callback=on_progress)


def main():
    config = Configuration(app_name=APP_NAME)
    try:
        FoundryLocalManager.initialize(config)
    except Exception:
        pass
    manager = FoundryLocalManager.instance

    failed = []
    for alias in (EMBED_MODEL, MODEL_NAME):
        model = manager.catalog.get_model(alias)
        print(f"\n=== {alias} ({model.info.file_size_mb} MB) ===")

        if model.is_cached:
            print("  zaten diskte, atlanıyor")
        else:
            try:
                download(model, alias)
            except Exception as e:
                print(f"  INDIRME HATASI: {type(e).__name__}: {e}", file=sys.stderr)
                failed.append(alias)
                continue

        print(f"  konum: {model.get_path()}")

    if failed:
        print(f"\nBaşarısız: {', '.join(failed)}", file=sys.stderr)
        return 1

    print("\nTüm modeller hazır.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
