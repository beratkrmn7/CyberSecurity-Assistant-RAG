"""Tanılama: ortam, modeller, veritabanı ve çalışan süreçler hakkında rapor.

Amaç, "neden yavaş / neden çalışmıyor" sorusunu tahminle değil kanıtla
cevaplamak. Betik varsayılan olarak **model yüklemez** — yükleme bu donanımda
18-90 saniye sürüyor ve tanılama bunu beklemek zorunda kalmamalı.

    python scripts/doctor.py                 # hızlı rapor (model yüklemez)
    python scripts/doctor.py --load-models   # gerçekten yükleyip süreyi ölçer

Gizli bilgi basılmaz: sır içeren ortam değişkenlerinin değerleri maskelenir,
doküman metni ve embedding hiç okunmaz.
"""

from __future__ import annotations

import argparse
import os
import platform
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import requests  # noqa: E402

# Adında bu kelimelerden biri *tam bir parça olarak* geçen ortam değişkeninin
# değeri asla basılmaz. Parça sınırı önemli: alt dize araması `MAX_TOKENS`'ı da
# sır sanıp maskeliyordu ("TOKEN" ⊂ "TOKENS"), oysa o bir üretim ayarı.
_SECRET_PATTERN = re.compile(
    r"(^|_)(API_?KEY|KEY|SECRET|PASSWORD|PASSWD|CREDENTIALS?|TOKEN|AUTH)(_|$)",
    re.IGNORECASE,
)

# Raporlanan yapılandırma anahtarları. Beyaz liste kullanılıyor ki ileride
# eklenen bir sır yanlışlıkla rapora sızmasın.
_CONFIG_KEYS = (
    "APP_NAME",
    "MODEL_NAME",
    "EMBED_MODEL",
    "DB_PATH",
    "TOP_K",
    "MIN_SCORE",
    "HYBRID_BETA",
    "MAX_TOKENS",
    "TEMPERATURE",
    "FREQUENCY_PENALTY",
    "PRESENCE_PENALTY",
    "STREAM_BATCH_CHARS",
    "STREAM_BATCH_SECONDS",
    "PRELOAD_MODELS",
    "RAG_SERVER_URL",
    "LOG_LEVEL",
)

warnings = []

# Windows konsolu varsayılan olarak cp1254 kullanıyor ve kutu çizgisi (─) gibi
# karakterleri kodlayamıyor: tanılama betiği bu yüzden çökmemeli. Başlıklarda
# ASCII kullanıyoruz, ayrıca kodlanamayan bir karakter kalırsa çıktının
# düşmemesi için akış yeniden yapılandırılıyor.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")


def warn(message: str) -> None:
    warnings.append(message)


def section(title: str) -> None:
    print(f"\n-- {title} " + "-" * max(0, 62 - len(title)))


def row(label: str, value) -> None:
    print(f"  {label:<26} {value}")


# ── Ortam ────────────────────────────────────────────────────────
def report_environment() -> None:
    from importlib.metadata import version

    section("Ortam")
    row("Python", platform.python_version())
    row("Yorumlayıcı", sys.executable)
    row("İşletim sistemi", platform.platform())
    row("Süreç kimliği (pid)", os.getpid())

    try:
        row("foundry-local-sdk", version("foundry-local-sdk"))
    except Exception as e:  # noqa: BLE001 - paket kurulu değilse rapora yaz
        row("foundry-local-sdk", f"okunamadı ({type(e).__name__})")
        warn("foundry-local-sdk sürümü okunamadı; paket kurulu mu?")

    for package in ("foundry-local-sdk-winml", "onnxruntime", "onnxruntime-genai"):
        try:
            row(package, version(package))
        except Exception:  # noqa: BLE001 - kurulu olmaması normal
            row(package, "kurulu değil")


def report_config() -> None:
    section("Yapılandırma")
    for key in _CONFIG_KEYS:
        value = os.getenv(key)
        if value is None:
            continue
        if _SECRET_PATTERN.search(key):
            value = "***"
        row(key, value or "(boş)")

    secret_names = [k for k in os.environ if _SECRET_PATTERN.search(k)]
    if secret_names:
        row("(maskelenen değişken)", f"{len(secret_names)} adet — değerleri basılmadı")


# ── Modeller ─────────────────────────────────────────────────────
def report_models(runtime) -> None:
    section("Modeller")
    row("Sohbet modeli", runtime.chat_model)
    row("Embedding modeli", runtime.embed_model)
    row("Çalışma zamanı durumu", runtime.state)

    all_cached, missing = runtime.missing_models()
    if missing is None:
        row("Diskte mi", "katalog okunamadı")
        warn("Foundry Local kataloğuna ulaşılamadı — SDK kurulu ve çalışır durumda mı?")
        return

    row("Diskte mi", "evet" if all_cached else f"HAYIR — eksik: {', '.join(missing)}")
    if not all_cached:
        warn(
            "Modeller diskte değil. İndir: python scripts/download_models.py "
            f"({', '.join(missing)})"
        )


def report_execution_providers(runtime) -> None:
    """Hangi execution provider (EP) kullanılıyor — donanım hızlandırma var mı?

    İki ayrı soru var ve karıştırılmamalı:
      * makinede hangi EP'ler *kayıtlı* (`discover_eps`)
      * seçilen modelin varyantı hangi EP için *derlenmiş* (`model.info.runtime`)

    İkincisi belirleyici: NPU kayıtlı olsa bile modelin NPU varyantı yoksa
    hızlandırma kullanılamaz.
    """
    section("Execution provider (donanım hızlandırma)")

    from src.foundry_runtime import default_manager_factory

    try:
        manager = default_manager_factory(runtime.app_name)
    except Exception as e:  # noqa: BLE001
        row("Katalog", f"açılamadı ({type(e).__name__})")
        return

    try:
        eps = manager.discover_eps()
        if eps:
            for ep in eps:
                row(ep.name, "kayıtlı" if ep.is_registered else "kayıtlı değil")
        else:
            row("Bulunan EP", "yok")
    except Exception as e:  # noqa: BLE001 - SDK sürümü desteklemiyor olabilir
        row("discover_eps()", f"kullanılamadı ({type(e).__name__})")

    for alias in (runtime.chat_model, runtime.embed_model):
        try:
            model = manager.catalog.get_model(alias)
            runtime_info = getattr(model.info, "runtime", None)
            if runtime_info is None:
                row(f"{alias} varyantı", "runtime bilgisi yok")
            else:
                row(
                    f"{alias} varyantı",
                    f"{runtime_info.device_type} / {runtime_info.execution_provider}",
                )

            variants = getattr(model, "variants", None) or []
            devices = sorted(
                {
                    str(v.info.runtime.device_type)
                    for v in variants
                    if getattr(v.info, "runtime", None) is not None
                }
            )
            if devices:
                row(f"{alias} varyant cihazları", ", ".join(devices))
        except Exception as e:  # noqa: BLE001
            row(f"{alias} varyantı", f"okunamadı ({type(e).__name__})")


def report_model_load(runtime) -> None:
    """`--load-models` ile: gerçekten yükleyip süreyi ölçer."""
    section("Model yükleme ölçümü")
    print("  Modeller yükleniyor — bu adım dakikalar sürebilir…")
    started = time.perf_counter()
    try:
        runtime.ensure_loaded()
    except Exception as e:  # noqa: BLE001 - tanılama betiği patlamamalı
        row("Sonuç", f"BAŞARISIZ ({type(e).__name__})")
        row("Hata", str(e)[:300])
        warn("Model yüklenemedi; yukarıdaki hataya bak.")
        return
    row("Sonuç", "başarılı")
    row("Süre", f"{time.perf_counter() - started:.1f} sn")
    row("Durum", runtime.state)


# ── Veritabanı ───────────────────────────────────────────────────
def report_database(db_path: str) -> None:
    section("Veritabanı")
    row("Yol", db_path)

    if not os.path.exists(db_path):
        row("Durum", "YOK")
        warn(f"{db_path} bulunamadı. Oluştur: python scripts/ingest_data.py")
        return

    row("Boyut", f"{os.path.getsize(db_path) / 1024 / 1024:.1f} MB")
    try:
        conn = sqlite3.connect(db_path)
        try:
            # Yalnızca sayım ve kaynak adları okunuyor; chunk metni ve
            # embedding'e hiç dokunulmuyor.
            chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            sources = [r[0] for r in conn.execute("SELECT DISTINCT source FROM chunks")]
            severities = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT severity FROM chunks WHERE severity IS NOT NULL"
                )
            ]
        finally:
            conn.close()
    except sqlite3.Error as e:
        row("Durum", f"okunamadı ({e})")
        warn("Veritabanı okunamadı; bozuk olabilir.")
        return

    row("Chunk sayısı", chunks)
    row("Kaynak sayısı", f"{len(sources)} ({', '.join(sorted(sources)) or '-'})")
    row("Severity değerleri", ", ".join(sorted(severities)) or "-")

    if chunks == 0:
        warn(
            "Veritabanı boş. Doldur: python scripts/build_knowledge_base.py "
            "--fetch-all --reset"
        )
    if len(severities) < 2:
        warn(
            "Veritabanında tek severity var — severity filtresi işlevsiz kalır. "
            "Çözüm: python scripts/fetch_nvd.py (varsayılan CRITICAL HIGH MEDIUM) "
            "ve ardından python scripts/ingest_data.py"
        )


# ── Çalışan süreçler ─────────────────────────────────────────────
def probe_server(base_url: str):
    """Sunucu ayakta mı? Model yüklemeyen uç noktayı kullanır."""
    try:
        response = requests.get(f"{base_url.rstrip('/')}/api/runtime", timeout=3)
        response.raise_for_status()
        return response.json()
    except requests.RequestException:
        return None


# Bir sürecin gerçekten model tutup tutmadığını ayırt etme eşiği (MB).
# Yüklü qwen3-4b + embedding modeli bu süreçte ~4.4 GB tutuyor; boş bir Python
# süreci 5-60 MB. Aradaki fark o kadar büyük ki eşiğin yeri hassas değil.
_MODEL_RSS_MB = 500


def _python_processes():
    """Çalışan Python süreçleri: (rss_mb, komut satırı). Alınamazsa None.

    `psutil` eklemek yerine standart araçlar kullanılıyor: Windows'ta
    PowerShell'in CIM sorgusu, diğerlerinde `ps`. Komut satırı okunamayan bir
    ortamda "bilmiyorum" demek, yanlış saymaktan iyidir.

    Bellek de okunuyor çünkü **süreç saymak tek başına yanıltıcı**: Windows'ta
    `venv\\Scripts\\python.exe` bir başlatıcı saplamasıdır ve gerçek yorumlayıcıyı
    *aynı komut satırıyla* alt süreç olarak açar. Komut satırına bakan bir sayım
    tek sunucuyu iki sanır. Modeli hangisinin tuttuğunu bellek söyler.
    """
    try:
        if os.name == "nt":
            result = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" "
                    "| ForEach-Object { "
                    "'{0}|{1}' -f [int]($_.WorkingSetSize/1MB), $_.CommandLine }",
                ],
                capture_output=True,
                text=True,
                timeout=25,
            )
        else:
            result = subprocess.run(
                ["ps", "-eo", "rss=,args="], capture_output=True, text=True, timeout=25
            )
    except (OSError, subprocess.SubprocessError):
        return None

    if result.returncode != 0:
        return None

    processes = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        if os.name == "nt":
            rss_text, _, command = line.partition("|")
        else:
            rss_text, _, command = line.partition(" ")
            # `ps` kilobayt raporlar.
            rss_text = str(int(rss_text) // 1024) if rss_text.isdigit() else ""
        if not command.strip():
            continue
        try:
            processes.append((int(rss_text), command.strip()))
        except ValueError:
            processes.append((0, command.strip()))
    return processes


_PROJECT_MARKERS = (
    "server:app",
    "run_app.py",
    "cli_app.py",
    "ingest_data.py",
    "eval_models.py",
    "benchmark_latency.py",
)


def report_processes(base_url: str, direct_requested: bool = False) -> None:
    section("Çalışan süreçler")

    status = probe_server(base_url)
    if status:
        row("Sunucu", f"çalışıyor — {base_url}")
        row("Sunucu pid", status.get("process_id"))
        row("Sunucu model durumu", status.get("model_state"))
        row("Süreçte yüklü mü", status.get("models_loaded_in_process"))
        row("Üretim meşgul mü", status.get("generation_busy"))
        row("Sırada", status.get("queued_requests"))
        if status.get("model_load_duration_ms"):
            row(
                "Model yükleme süresi",
                f"{status['model_load_duration_ms'] / 1000:.1f} sn",
            )
        if direct_requested:
            warn(
                "Sunucu çalışırken doğrudan mod istendi. İkisi birlikte iki model "
                "kopyası yükler ve ikisini de yavaşlatır (ölçüm: 31 sn → 78 sn)."
            )
    else:
        row("Sunucu", f"çalışmıyor ({base_url})")

    processes = _python_processes()
    if processes is None:
        row("Python süreçleri", "okunamadı — sayım yapılmadı")
        return

    project = [(rss, cmd) for rss, cmd in processes if any(m in cmd for m in _PROJECT_MARKERS)]
    model_holders = [(rss, cmd) for rss, cmd in project if rss >= _MODEL_RSS_MB]

    row("Python süreci (toplam)", len(processes))
    row("Proje süreci", len(project))
    row("Model tutan süreç", f"{len(model_holders)} (>= {_MODEL_RSS_MB} MB)")

    for rss, command in project:
        # Komut satırı yerel yol içerebilir; yalnızca tanınan işaret gösteriliyor.
        marker = next((m for m in _PROJECT_MARKERS if m in command), "?")
        has_reload = "--reload" in command
        workers = re.search(r"--workers\s+(\d+)", command)
        note = " [model yüklü]" if rss >= _MODEL_RSS_MB else " [başlatıcı/boş]"
        row(
            "  ->",
            f"{marker} {rss} MB{note}"
            + (" [--reload]" if has_reload else "")
            + (f" [--workers {workers.group(1)}]" if workers else ""),
        )

        if has_reload:
            warn(
                "Çalışan bir sunucuda --reload görüldü. Dosya değişiminde süreç "
                "yeniden başlar ve yüklü modeller bellekten düşer. Demo için: "
                "python scripts/run_app.py"
            )
        if workers and int(workers.group(1)) > 1:
            warn(
                f"--workers {workers.group(1)} görüldü. Her işçi ayrı bir model "
                "kopyası yükler; bu mimaride tek işçi kullanılmalı."
            )

    # Süreç *sayısı* değil, model tutan süreç sayısı önemli: Windows'ta venv
    # başlatıcısı aynı komut satırıyla ikinci bir python.exe gösterir ama model
    # tutmaz.
    if len(model_holders) > 1:
        warn(
            f"{len(model_holders)} süreç aynı anda model tutuyor. Ölçülen etki: "
            "iki kopya birlikte çalışırken cevap süresi 31 sn'den 78 sn'ye çıktı. "
            "Performans ölçümü sırasında yalnızca sunucu çalışmalı."
        )


# ── Ana akış ─────────────────────────────────────────────────────
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Ortam, model, veritabanı ve süreç tanılaması."
    )
    parser.add_argument(
        "--load-models",
        action="store_true",
        help="Modelleri gerçekten yükleyip süreyi ölçer (dakikalar sürebilir).",
    )
    parser.add_argument(
        "--server-url",
        default=os.getenv("RAG_SERVER_URL", "http://127.0.0.1:8000"),
        help="Yoklanacak sunucu adresi.",
    )
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)

    # Import burada: `--help` çıktısı için SDK'yı yüklemeye gerek yok.
    from src.rag_core import DB_PATH, runtime

    print("Siber Güvenlik RAG Asistanı — tanılama")

    report_environment()
    report_config()
    report_models(runtime)
    report_execution_providers(runtime)
    report_database(DB_PATH)
    report_processes(args.server_url, direct_requested=args.load_models)

    if args.load_models:
        report_model_load(runtime)

    section("Uyarılar")
    if warnings:
        for message in warnings:
            print(f"  ! {message}")
    else:
        print("  (yok)")
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
