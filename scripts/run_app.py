"""Normal kullanım / demo başlatıcısı: tek süreç, reload yok.

Neden ayrı bir betik var: `uvicorn server:app --reload` uzun süre önerilen komut
olarak belgelenmişti ve iki sessiz tuzağı vardı.

  * `--reload` bir dosya değiştiğinde **Python sürecini yeniden başlatır**.
    Modeller süreç belleğinde tutulduğu için her yeniden başlatma yüklemeyi
    sıfırlar ve bir sonraki soru yükleme maliyetini yeniden öder (bu donanımda
    18-90 saniye).
  * `--workers 2` her işçi için ayrı bir model kopyası demektir. 2.7 GB'lık
    sohbet modeli + 0.5 GB'lık embedding modeliyle iki işçi ~9 GB ister; 15.7 GB
    RAM'de bu, sayfa dosyasına (pagefile) taşma anlamına gelir.

Bu betik ikisini de imkânsız kılar. Geliştirme sırasında yeniden yükleme hâlâ
mümkün — ama açıkça istenmesi gerekiyor:

    uvicorn server:app --reload        # geliştirme
    python scripts/run_app.py          # normal kullanım / demo
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def preload_setting() -> bool:
    return os.getenv("PRELOAD_MODELS", "true").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Siber Güvenlik RAG Asistanı'nı tek süreçte başlatır (reload yok)."
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--no-preload",
        action="store_true",
        help="Modelleri açılışta ısıtma; ilk soru yükleme maliyetini öder.",
    )
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)

    if args.no_preload:
        os.environ["PRELOAD_MODELS"] = "false"

    # Import burada: `--no-preload` ayarının `server` modülü okunmadan önce
    # ortama yazılmış olması gerekiyor.
    import uvicorn

    url = f"http://{args.host}:{args.port}"
    preload = preload_setting()

    print("Siber Güvenlik RAG Asistanı")
    print(f"  süreç      : pid {os.getpid()} (tek süreç, reload kapalı)")
    print(f"  adres      : {url}")
    print(f"  python     : {sys.executable}")
    print(
        f"  ön yükleme : "
        f"{'açık — modeller arka planda ısıtılıyor' if preload else 'kapalı'}"
    )
    print()
    print("  Bu süreç modellerin tek sahibidir. `python cli_app.py` buraya bağlanır;")
    print("  `--direct` ile çalıştırılırsa ikinci bir model kopyası yükler.")
    print()

    # `workers=1` açıkça veriliyor. Önceki `workers=None` yanıltıcıydı:
    # Uvicorn'un `Config` sınıfı işçi sayısı None ise `WEB_CONCURRENCY` ortam
    # değişkenine bakıyor (`uvicorn/config.py`: `if workers is None and
    # "WEB_CONCURRENCY" in os.environ`). Yani dışarıdan `WEB_CONCURRENCY=4`
    # ayarlanmış bir kabuk bu betiği dört işçiyle — dört ayrı model kopyasıyla —
    # başlatabilirdi. Sayı açıkça verildiğinde o dal hiç çalışmaz.
    #
    # `reload=False` de açıkça yazılıyor ki varsayılan değişse bile davranış
    # sabit kalsın: yeniden başlatma yüklü modelleri bellekten düşürür.
    uvicorn.run(
        "server:app",
        host=args.host,
        port=args.port,
        reload=False,
        workers=1,
        log_level=os.getenv("LOG_LEVEL", "info").lower(),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
