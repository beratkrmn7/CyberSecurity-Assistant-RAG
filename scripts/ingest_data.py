"""İndirilen verileri vektörleyip SQLite bilgi tabanına yazar.

## İki mod

* **Artımlı (varsayılan).** Var olan satırlara dokunmadan yalnızca *yeni*
  kayıtları ekler. Aynı girdiyle ikinci kez çalıştırmak satır sayısını
  değiştirmez.
* **`--reset`.** Tam yeniden kurulum. Önce mevcut veritabanının yedeğini alır
  (`knowledge_base.backup-<zaman>.db`), sonra **geçici bir dosyaya** kurar ve
  ancak her şey bittiğinde hedefin üzerine atomik olarak taşır. Kurulum ortada
  koparsa elde yarım bir veritabanı kalmaz — eski dosya yerinde durur.

Eski sürüm her çalıştırmada `DELETE FROM chunks` yapıyordu: arayüzden yüklenen
PDF'ler dâhil her şey uçuyordu ve tek bir başarısız embedding çağrısı bilgi
tabanını boş bırakabiliyordu.

## Tekilleştirme

Kimlik üretimi ve UNIQUE kısıtı `src/knowledge_base.py` içinde. Burada asıl
kazanç, embedding hesaplamadan **önce** var olan kimlikleri elemek: değişmemiş
bir kaynağı yeniden ingest etmek saniyeler sürüyor, dakikalar değil.
"""

import argparse
import json
import os
import sys
import time

# Betik `python scripts/ingest_data.py` ile çalıştırıldığında sys.path[0]
# scripts/ klasörü olur; `src` paketini bulabilmek için proje kökünü ekliyoruz.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv

from scripts.fetch_nvd import normalize_cve
from src import knowledge_base as kb
from src.chunking import PdfExtractionError, chunk_pdf
from src.http_fetch import log
from src.knowledge_chunks import attack_chunks, kev_chunks, nvd_chunks

load_dotenv()

DB_PATH = os.getenv("DB_PATH", "knowledge_base.db")
EMBED_MODEL = os.getenv("EMBED_MODEL", "qwen3-embedding-0.6b")
APP_NAME = os.getenv("APP_NAME", "cybersec-rag-assistant")

REPORTS_DIR = os.path.join("data", "reports")
CVE_PATH = os.path.join("data", "cve_sample.json")
KEV_PATH = os.path.join("data", "cisa_kev.json")
ATTACK_PATH = os.path.join("data", "mitre_attack.json")

# Embedding isteği başına kaç metin gönderilecek. Tek tek göndermek her chunk
# için ayrı bir yerel model çağrısı demek; toplu gönderim aynı işi tek çağrıda
# yapıyor. Parti çok büyük olursa bellek ve zaman aşımı riski artıyor.
DEFAULT_BATCH_SIZE = 16

# PDF başına chunk üst sınırı. Hedef bilgi tabanı 1500-3000 chunk; 10 raporun
# tamamı sınırsız işlenirse tek başına 2000'i geçiyor ve yapısal kayıtları
# (CVE, KEV, ATT&CK) gürültüde bırakıyor. 0 = sınırsız.
DEFAULT_MAX_CHUNKS_PER_PDF = 90


# Tek bir metin için kaç kez denenecek. Ölçümde Foundry Local uzun metinlerde
# isteği "Operation was cancelled" ile iptal ediyor ve **aynı metin** sonraki
# denemede başarılı oluyor (6122 karakter: 132 sn iptal, 134 sn iptal, 94 sn
# tamam). Geçici bir arıza için 45 dakikalık ingest'i çöpe atmanın anlamı yok.
DEFAULT_EMBED_ATTEMPTS = 3
# Arıza bir zaman aşımı, hız sınırı değil; uzun beklemenin faydası yok.
DEFAULT_RETRY_DELAY = 0.5


class DryRunViolation(RuntimeError):
    """`--dry-run` sırasında vektör istendi.

    Ayrı bir tip: bu bir **program hatası**, geçici bir servis arızası değil.
    Yeniden denenmemeli, yutulmamalı — doğrudan yukarı çıkmalı.
    """


# ── Embedding ────────────────────────────────────────────────────
class Embedder:
    """Embedding istemcisini toplu çağrı yapabilen bir arayüze sarar.

    Foundry SDK'sında `generate_embeddings(list)` var; olmayan ya da başarısız
    olan kurulumlarda tek tek çağrıya düşülür. Sonuçlar `index` alanına göre
    sıralanıyor: sıra bozulursa vektörler yanlış chunk'lara yazılırdı.

    Tek tek çağrı yolunda **hata toleransı var**: her metin en fazla `attempts`
    kez denenir, hepsi başarısız olursa o chunk atlanır ve `failures` listesine
    yazılır. Eski sürümde bu yolda hiç hata yakalama yoktu; tek bir geçici SDK
    iptali bütün kurulumu düşürüyordu. Atlanan chunk **sessizce** kaybolmuyor:
    özet raporunda sayısıyla listeleniyor ve çıkış kodunu sıfırdan farklı yapıyor.
    """

    def __init__(
        self,
        client,
        batch_size=DEFAULT_BATCH_SIZE,
        attempts=DEFAULT_EMBED_ATTEMPTS,
        retry_delay=DEFAULT_RETRY_DELAY,
    ):
        self.client = client
        self.batch_size = max(1, batch_size)
        self.attempts = max(1, attempts)
        self.retry_delay = retry_delay
        self.failures = []
        self.last_error = None
        self._batch_supported = hasattr(client, "generate_embeddings")

    def embed_many(self, texts):
        """Metinleri vektörler. Vektörlenemeyen metnin yerinde `None` durur."""
        out = []
        for i in range(0, len(texts), self.batch_size):
            out.extend(self._embed_batch(texts[i : i + self.batch_size]))
        return out

    def _embed_batch(self, texts):
        if self._batch_supported:
            try:
                response = self.client.generate_embeddings(list(texts))
            except DryRunViolation:
                raise
            except Exception as e:  # noqa: BLE001 - SDK istisna tipi kuruluma bağlı
                log(f"  toplu embedding başarısız ({type(e).__name__}), teke düşülüyor: {e}")
                self._batch_supported = False
            else:
                items = sorted(response.data, key=lambda d: getattr(d, "index", 0))
                if len(items) == len(texts):
                    return [item.embedding for item in items]
                log("  toplu embedding eksik sonuç döndürdü, teke düşülüyor.")
                self._batch_supported = False

        return [self._embed_one(text) for text in texts]

    def _embed_one(self, text):
        """Tek metni vektörler; denemeler tükenirse `None` döner ve kaydeder."""
        for attempt in range(1, self.attempts + 1):
            try:
                return self.client.generate_embedding(text).data[0].embedding
            except DryRunViolation:
                raise
            except Exception as e:  # noqa: BLE001 - SDK istisna tipi kuruluma bağlı
                self.last_error = f"{type(e).__name__}: {e}"
                log(f"  embedding başarısız (deneme {attempt}/{self.attempts}, "
                    f"{len(text)} karakter): {self.last_error}")
                if attempt < self.attempts and self.retry_delay:
                    time.sleep(self.retry_delay * attempt)

        self.failures.append(text[:120].replace("\n", " "))
        log(f"  {self.attempts} deneme de başarısız; bu chunk ATLANIYOR.", sys.stderr)
        return None


class NullEmbeddingClient:
    """`--dry-run` için sahte istemci: vektör üretilmemeli, istenirse hata verir."""

    def generate_embedding(self, text):
        raise DryRunViolation("--dry-run sırasında embedding üretilmemeli")


# ── Veri dosyalarını okuma ───────────────────────────────────────
def _read_json(path):
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_cve_records(path=None):
    """CVE kayıtlarını okur. Hem normalize hem ham NVD biçimini kabul eder.

    Ham biçim desteği geriye dönük uyumluluk için: eski `fetch_nvd.py` NVD'nin
    kendi JSON'unu olduğu gibi yazıyordu ve elinde o dosya olan biri yeniden
    indirmek zorunda kalmamalı.

    Varsayılan yol çağrı anında okunuyor (imzada sabitlenmiyor) ki testler
    modül sabitini yönlendirebilsin.
    """
    data = _read_json(path or CVE_PATH)
    if not data:
        return []

    if isinstance(data, dict) and data.get("cves") is not None:
        return data["cves"]

    raw = data.get("vulnerabilities", []) if isinstance(data, dict) else data
    records = []
    for item in raw:
        # Normalize kayıtta `cve_id` var; ham NVD kaydında `cve`/`id` bulunur.
        if isinstance(item, dict) and "cve_id" in item:
            records.append(item)
        else:
            record = normalize_cve(item)
            if record:
                records.append(record)
    return records


def load_kev_records(path=None):
    data = _read_json(path or KEV_PATH)
    return data.get("vulnerabilities", []) if isinstance(data, dict) else []


def load_attack_data(path=None):
    data = _read_json(path or ATTACK_PATH)
    return data if isinstance(data, dict) else {}


# ── Yapısal kayıtların ingest'i ──────────────────────────────────
def ingest_chunks(conn, embedder, chunks, label, dry_run=False):
    """Chunk listesini ekler. {total, inserted, duplicates} döndürür.

    Var olan kimlikler embedding hesaplanmadan **önce** eleniyor; tekrarlanan
    çalıştırmanın maliyetini sıfıra indiren adım bu.
    """
    stats = {"total": len(chunks), "inserted": 0, "duplicates": 0, "failed": 0}
    if not chunks:
        log(f"{label}: kayıt yok, atlanıyor.")
        return stats

    known = kb.existing_uids(conn, [c["uid"] for c in chunks])
    pending = [c for c in chunks if c["uid"] not in known]
    stats["duplicates"] = len(chunks) - len(pending)

    log(f"{label}: {len(chunks)} chunk, {stats['duplicates']} zaten var, {len(pending)} yeni")
    if not pending or dry_run:
        return stats

    batch_size = embedder.batch_size
    for start in range(0, len(pending), batch_size):
        batch = pending[start : start + batch_size]
        vectors = embedder.embed_many([c["text"] for c in batch])

        for chunk, vector in zip(batch, vectors):
            if vector is None:
                # Embedding üretilemedi; vektörsüz satır aramada ölü ağırlık
                # olurdu. Sayılıyor ve özet raporunda görünüyor.
                stats["failed"] += 1
                continue
            if kb.insert_chunk(
                conn,
                chunk["source"],
                chunk["source_id"],
                chunk["severity"],
                chunk["text"],
                vector,
                chunk["uid"],
                source_type=chunk["source_type"],
                metadata=chunk["metadata"],
            ):
                stats["inserted"] += 1
            else:
                # UNIQUE kısıtı devreye girdi: aynı çalıştırma içinde ya da
                # paralel bir süreçte eklenmiş.
                stats["duplicates"] += 1

        conn.commit()
        log(f"  {min(start + batch_size, len(pending))}/{len(pending)} işlendi")

    return stats


# ── PDF ingest'i ─────────────────────────────────────────────────
def ingest_pdf_file(conn, embedder, path, max_chunks=0, dry_run=False):
    """Tek bir PDF'i ekler. {total, inserted, duplicates, document_seen, sha256} döndürür.

    Belge daha önce ingest edildiyse (aynı SHA-256) PDF hiç ayrıştırılmıyor:
    parçalama ve embedding maliyeti tamamen atlanıyor.
    """
    name = os.path.basename(path)
    digest = kb.file_sha256(path)
    stats = {
        "total": 0,
        "inserted": 0,
        "duplicates": 0,
        "failed": 0,
        "removed_stale": 0,
        "unreadable": False,
        "document_seen": False,
        "sha256": digest,
    }

    previous = kb.document_row(conn, digest)
    if previous:
        # Atlanan chunk sayısı belge kaydından okunuyor: "0 tekrar" demek
        # tekilleştirmenin ne kadar iş kurtardığını gizlerdi.
        skipped = previous[3] or 0
        stats.update(document_seen=True, duplicates=skipped, total=skipped)
        log(
            f"{name}: aynı belge zaten ingest edilmiş "
            f"(sha256 {digest[:16]}..., {skipped} chunk), atlanıyor."
        )
        return stats

    try:
        chunks = chunk_pdf(path)
    except PdfExtractionError as e:
        # Tek bir bozuk dosya bütün kurulumu düşürmemeli: vektörleme 45 dakika
        # sürüyor ve `data/reports/` klasörüne elle ya da arayüzden dosya
        # konabiliyor. Atlanan dosya sessizce geçilmiyor — sayılıyor, özette
        # görünüyor ve çıkış kodunu etkiliyor.
        log(f"{name}: {e}", sys.stderr)
        log(f"{name}: okunamadı, ATLANIYOR.", sys.stderr)
        stats["unreadable"] = True
        return stats

    if max_chunks and len(chunks) > max_chunks:
        log(f"{name}: {len(chunks)} chunk -> ilk {max_chunks} tanesi alınıyor (sınır).")
        chunks = chunks[:max_chunks]
    stats["total"] = len(chunks)

    if not chunks:
        log(f"{name}: metin çıkarılamadı (taranmış PDF olabilir), atlanıyor.")
        return stats

    # Sıra numarası kimliğe girmiyor ama `source_id` olarak saklanıyor; okuyan
    # insan için chunk'ın belgedeki yerini gösteriyor.
    entries = [
        (kb.pdf_chunk_uid(digest, text), f"chunk_{index}", text)
        for index, text in enumerate(chunks)
    ]
    # Belge kaydı yokken satır varsa, bu satırlar yarıda kalmış bir ingest'ten
    # kalmıştır. Parçalama o zamandan beri değiştiyse artık hiçbir güncel
    # kimlikle eşleşmezler: tekilleştirme onları görmez, kimse silmez ve arama
    # sonuçlarını eski metinlerle kirletirler. Karşılığı olmayanları atıyoruz.
    if not dry_run:
        stats["removed_stale"] = kb.delete_stale_document_chunks(
            conn, digest, [uid for uid, _, _ in entries]
        )
        if stats["removed_stale"]:
            log(f"{name}: yarım kalmış kurulumdan {stats['removed_stale']} eski satır silindi.")
            conn.commit()

    known = kb.existing_uids(conn, [uid for uid, _, _ in entries])
    pending = [entry for entry in entries if entry[0] not in known]
    stats["duplicates"] = len(entries) - len(pending)

    log(f"{name}: {len(chunks)} chunk, {stats['duplicates']} zaten var, {len(pending)} yeni")
    if dry_run:
        return stats

    batch_size = embedder.batch_size
    for start in range(0, len(pending), batch_size):
        batch = pending[start : start + batch_size]
        vectors = embedder.embed_many([text for _, _, text in batch])

        for (uid, source_id, text), vector in zip(batch, vectors):
            if vector is None:
                stats["failed"] += 1
                continue
            if kb.insert_chunk(
                conn,
                name,
                source_id,
                None,
                text,
                vector,
                uid,
                source_type=kb.SOURCE_TYPE_REPORT,
                metadata={"document": name, "sha256": digest},
                doc_sha256=digest,
            ):
                stats["inserted"] += 1
            else:
                stats["duplicates"] += 1

        conn.commit()

    # Belge kaydına **veritabanındaki gerçek satır sayısı** yazılıyor, bu
    # çalıştırmada eklenen değil. Yarıda kalmış bir kurulum sürdürüldüğünde
    # "eklenen" gerçek toplamın altında kalıyor ve bir sonraki çalıştırma
    # "atlanan chunk" sayısını olduğundan az raporluyordu.
    kb.register_document(
        conn, digest, name, kb.SOURCE_TYPE_REPORT, kb.document_chunk_count(conn, digest)
    )
    conn.commit()
    return stats


def _empty_pdf_totals(files=0):
    return {
        "total": 0,
        "inserted": 0,
        "duplicates": 0,
        "failed": 0,
        "removed_stale": 0,
        "unreadable": 0,
        "files": files,
    }


def ingest_pdfs(conn, embedder, reports_dir=REPORTS_DIR, max_chunks=0, dry_run=False):
    if not os.path.isdir(reports_dir):
        log(f"'{reports_dir}' klasörü yok, PDF ingest'i atlanıyor.")
        return _empty_pdf_totals()

    pdf_files = sorted(f for f in os.listdir(reports_dir) if f.lower().endswith(".pdf"))
    if not pdf_files:
        log(f"'{reports_dir}' klasöründe PDF yok.")
        return _empty_pdf_totals()

    totals = _empty_pdf_totals(len(pdf_files))
    for pdf_file in pdf_files:
        stats = ingest_pdf_file(
            conn, embedder, os.path.join(reports_dir, pdf_file), max_chunks, dry_run
        )
        for key in ("total", "inserted", "duplicates", "failed", "removed_stale"):
            totals[key] += stats[key]
        totals["unreadable"] += 1 if stats.get("unreadable") else 0
    return totals


# ── Model ────────────────────────────────────────────────────────
def load_embedding_client():
    """Embedding istemcisini yükler.

    İçeride import ediliyor: `--dry-run` ya da yardım çıktısı için 600 MB'lık
    modeli belleğe almanın anlamı yok, ve testler bu modülü SDK kurulu olmadan
    da import edebilmeli.
    """
    from foundry_local_sdk import Configuration, FoundryLocalManager

    config = Configuration(app_name=APP_NAME)
    try:
        FoundryLocalManager.initialize(config)
    except Exception:
        # Zaten başlatılmışsa SDK istisna atıyor; tekrar başlatmak yerine
        # mevcut örnekle devam ediyoruz.
        pass

    manager = FoundryLocalManager.instance
    model = manager.catalog.get_model(EMBED_MODEL)
    model.load()
    return model.get_embedding_client()


# ── Ana akış ─────────────────────────────────────────────────────
def build_parser():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--reset", action="store_true",
        help="Tam yeniden kurulum. Önce yedek alınır, sonra veritabanı sıfırdan kurulur.",
    )
    parser.add_argument("--skip-nvd", action="store_true", help="NVD kayıtlarını atla.")
    parser.add_argument("--skip-kev", action="store_true", help="CISA KEV kayıtlarını atla.")
    parser.add_argument("--skip-attack", action="store_true", help="MITRE ATT&CK kayıtlarını atla.")
    parser.add_argument("--skip-pdfs", action="store_true", help="PDF raporlarını atla.")
    parser.add_argument(
        "--max-chunks-per-pdf", type=int, default=DEFAULT_MAX_CHUNKS_PER_PDF,
        help="PDF başına chunk üst sınırı; 0 = sınırsız "
             f"(varsayılan: {DEFAULT_MAX_CHUNKS_PER_PDF}).",
    )
    parser.add_argument(
        "--batch-size", type=int, default=DEFAULT_BATCH_SIZE,
        help=f"Embedding parti boyutu (varsayılan: {DEFAULT_BATCH_SIZE}).",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Model yüklemeden yalnızca kaç chunk üretileceğini ve kaçının yeni olduğunu göster.",
    )
    parser.add_argument("--db", default=DB_PATH, help=f"Veritabanı yolu (varsayılan: {DB_PATH}).")
    parser.add_argument("--reports-dir", default=REPORTS_DIR, help="PDF klasörü.")
    return parser


def collect_chunks(args):
    """Etkin kaynaklardan chunk listelerini üretir: [(etiket, chunk listesi)]."""
    cve_records = [] if args.skip_nvd else load_cve_records()
    groups = []

    if not args.skip_nvd:
        groups.append(("NVD CVE", nvd_chunks(cve_records)))

    if not args.skip_kev:
        # KEV kayıtları NVD ile zenginleştiriliyor (severity/CVSS) ama NVD
        # atlanmış olsa bile bağımsız olarak ingest ediliyor.
        enrichment = cve_records or load_cve_records()
        groups.append(("CISA KEV", kev_chunks(load_kev_records(), enrichment)))

    if not args.skip_attack:
        groups.append(("MITRE ATT&CK", attack_chunks(load_attack_data())))

    return groups


def run_ingest(conn, args, embedder):
    """Tüm kaynakları ingest eder ve özet döndürür."""
    summary = {"sources": {}, "pdfs": None}

    for label, chunks in collect_chunks(args):
        summary["sources"][label] = ingest_chunks(conn, embedder, chunks, label, args.dry_run)

    if not args.skip_pdfs:
        summary["pdfs"] = ingest_pdfs(
            conn, embedder, args.reports_dir, args.max_chunks_per_pdf, args.dry_run
        )
    return summary


def _inserted_total(summary):
    """Bu çalıştırmada gerçekten eklenen chunk sayısı."""
    total = sum(stats["inserted"] for stats in summary["sources"].values())
    if summary.get("pdfs"):
        total += summary["pdfs"]["inserted"]
    return total


def print_summary(conn, summary, elapsed):
    log("\n" + "=" * 62)
    log("INGEST ÖZETİ")
    log("=" * 62)

    inserted = duplicates = failed = 0
    for label, stats in summary["sources"].items():
        log(f"{label:<16} üretilen {stats['total']:>5}  eklenen {stats['inserted']:>5}  "
            f"tekrar {stats['duplicates']:>5}  başarısız {stats.get('failed', 0):>4}")
        inserted += stats["inserted"]
        duplicates += stats["duplicates"]
        failed += stats.get("failed", 0)

    if summary["pdfs"]:
        pdfs = summary["pdfs"]
        log(f"{'PDF raporları':<16} üretilen {pdfs['total']:>5}  eklenen {pdfs['inserted']:>5}  "
            f"tekrar {pdfs['duplicates']:>5}  başarısız {pdfs.get('failed', 0):>4}  "
            f"({pdfs['files']} dosya)")
        inserted += pdfs["inserted"]
        duplicates += pdfs["duplicates"]
        failed += pdfs.get("failed", 0)
        if pdfs.get("removed_stale"):
            log(f"{'':<16} yarım kalmış kurulumdan silinen eski satır: "
                f"{pdfs['removed_stale']}")
        if pdfs.get("unreadable"):
            log(f"{'':<16} okunamadığı için atlanan PDF: {pdfs['unreadable']}",
                sys.stderr)

    log(f"\nToplam eklenen: {inserted}, tekrar (atlanan): {duplicates}, "
        f"vektörlenemeyen: {failed}")

    # Atlanan chunk sessizce geçilmiyor: bilgi tabanı eksik ve **neyin** eksik
    # olduğu görünür.
    if failed:
        log(f"\nUYARI: {failed} chunk vektörlenemediği için eklenmedi.", sys.stderr)
        for preview in summary.get("embedding_failures", [])[:10]:
            log(f"  - {preview}", sys.stderr)

    log("\nKaynak sayıları:")
    for source, count in kb.counts_by_source(conn).items():
        log(f"  {source:<48} {count:>5}")

    log("\nSeverity sayıları:")
    for severity, count in kb.counts_by_severity(conn).items():
        log(f"  {severity:<48} {count:>5}")

    log(f"\nToplam chunk: {kb.chunk_count(conn)}")
    log(f"Süre: {elapsed:.1f} sn")


def _remove_db_files(path):
    """Veritabanını ve WAL yan dosyalarını siler."""
    for candidate in (path, path + "-wal", path + "-shm"):
        if os.path.exists(candidate):
            os.remove(candidate)


def execute(args):
    """Ingest'i çalıştırır ve özet sözlüğü döndürür.

    `main()`'den ayrı: `scripts/build_knowledge_base.py` çıktıyı ayrıştırmak
    yerine sayıları doğrudan alabilsin diye.
    """
    started = time.monotonic()

    target_db = args.db
    working_db = target_db
    backup_path = None

    if args.reset:
        backup_path = kb.backup_database(target_db)
        if backup_path:
            log(f"Yedek alındı: {backup_path}")
        else:
            log("Yedeklenecek mevcut veritabanı yok.")
        # Geçici dosyaya kurup sonunda taşıyoruz: kurulum yarıda kalırsa hedef
        # dosya eski (çalışan) hâliyle yerinde kalır.
        working_db = f"{target_db}.building-{os.getpid()}"
        _remove_db_files(working_db)
        log(f"Sıfırdan kuruluyor: {working_db}")
    else:
        log(f"Artımlı ingest: {target_db}")

    if args.dry_run:
        log("--dry-run: model yüklenmiyor, yalnızca sayım yapılıyor.")
        embedder = Embedder(NullEmbeddingClient(), args.batch_size)
    else:
        log(f"Embedding modeli yükleniyor ({EMBED_MODEL})...")
        # Deneme sayısı/bekleme modül düzeyinden *çağrı anında* okunuyor ki
        # testler beklemeyi sıfırlayabilsin.
        embedder = Embedder(
            load_embedding_client(),
            args.batch_size,
            attempts=DEFAULT_EMBED_ATTEMPTS,
            retry_delay=DEFAULT_RETRY_DELAY,
        )

    conn = kb.connect(working_db)
    try:
        migration = kb.init_db(conn, reports_dir=args.reports_dir)
        if migration["added_columns"]:
            log(f"Şema göçü: eklenen sütunlar {', '.join(migration['added_columns'])}")
        if migration["backfilled"]:
            log(f"Şema göçü: {migration['backfilled']} eski satıra kimlik atandı")
        if migration["removed_duplicates"]:
            log(f"Şema göçü: {migration['removed_duplicates']} tekrarlı satır temizlendi")

        summary = run_ingest(conn, args, embedder)

        # Tolerans "birkaç chunk atlandı" içindir. Denenen her metin
        # başarısızsa bu bir servis arızasıdır, kısmi sonuç değil: `--reset`
        # yolunda çalışan bir bilgi tabanını boş bir dosyayla değiştirmek
        # yapılabilecek en kötü şey olurdu. Burada hata fırlatmak aşağıdaki
        # temizliği tetikler ve hedef dosyaya hiç dokunulmaz.
        if embedder.failures and not _inserted_total(summary):
            raise RuntimeError(
                f"hiçbir chunk vektörlenemedi ({len(embedder.failures)} deneme); "
                f"embedding servisi çalışmıyor — son hata: {embedder.last_error}"
            )

        summary["counts"] = {
            "total": kb.chunk_count(conn),
            "by_source": kb.counts_by_source(conn),
            "by_source_type": kb.counts_by_source_type(conn),
            "by_severity": kb.counts_by_severity(conn),
        }
        summary["backup"] = backup_path
        summary["embedding_failures"] = list(embedder.failures)
        summary["elapsed"] = time.monotonic() - started
        print_summary(conn, summary, summary["elapsed"])
    except BaseException:
        conn.close()
        if args.reset:
            # Yarım kalan geçici veritabanı bırakılmıyor; hedef dosyaya hiç
            # dokunulmadığı için eski bilgi tabanı olduğu gibi duruyor.
            _remove_db_files(working_db)
            log("\nKurulum başarısız oldu; mevcut veritabanına dokunulmadı.", sys.stderr)
        raise
    else:
        conn.close()

    if args.reset:
        if args.dry_run:
            _remove_db_files(working_db)
        else:
            # Hedefin WAL yan dosyaları kalırsa yeni dosyayla eşleşmez.
            for suffix in ("-wal", "-shm"):
                leftover = target_db + suffix
                if os.path.exists(leftover):
                    os.remove(leftover)
            os.replace(working_db, target_db)
            log(f"\nYeni veritabanı yerine taşındı: {target_db}")

    return summary


def main(argv=None):
    summary = execute(build_parser().parse_args(argv))
    # Vektörlenemeyen chunk ya da okunamayan PDF varsa bilgi tabanı eksik
    # kuruldu; çıkış kodu bunu söylemezse betiği çağıran bir iş akışı eksikliği
    # hiç fark etmez.
    incomplete = bool(summary.get("embedding_failures")) or bool(
        (summary.get("pdfs") or {}).get("unreadable")
    )
    return 1 if incomplete else 0


if __name__ == "__main__":
    sys.exit(main())
