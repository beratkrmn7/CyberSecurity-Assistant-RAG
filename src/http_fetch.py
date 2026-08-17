"""Dış kaynaklardan veri çekmek için ortak HTTP ve dosya yazma yardımcıları.

Dört indirici (NVD, CISA KEV, MITRE ATT&CK, PDF raporları) aynı üç sorunu
paylaşıyor:

1. **Geçici hatalar.** Kamuya açık API'ler 429/503 döndürüyor; tek denemede
   pes etmek veriyi eksik bırakır.
2. **Hız sınırı.** NVD anahtarsız 30 saniyelik pencerede 5 istek, anahtarla 50
   istek kabul ediyor ve betiklerin istekler arasında beklemesini öneriyor.
3. **Yarım yazılmış dosya.** Doğrudan hedefin üzerine yazmak, indirme ortada
   koparsa elimizdeki geçerli veriyi bozulmuş bir dosyayla değiştirir.

Üçü de burada tek yerde çözülüyor.
"""

import json
import os
import random
import sys
import time

import requests

# Kamuya açık servislere kendimizi tanıtıyoruz. Varsayılan `python-requests/x`
# kimliği bazı CDN'ler tarafından doğrudan reddediliyor (media.defense.gov 403
# dönüyor), dürüst bir ürün adı ise kabul ediliyor.
#
# İçine URL koymayın: parantezli `(+https://...)` biçimi aynı sunucuda yine 403
# tetikliyor (ölçüldü). Tarayıcı taklidi de yapmıyoruz — kim olduğumuzu
# saklamak değil, ayırt edilebilir olmak istiyoruz.
USER_AGENT = "cybersec-rag-assistant/1.0"

DEFAULT_TIMEOUT = 60
DEFAULT_RETRIES = 4

# Yeniden denemeye değer durum kodları: sunucu "şimdi olmaz" diyor.
# 403/404 gibi kodlar tekrar denemekle düzelmez, hemen hata sayılır.
RETRYABLE_STATUS = (408, 425, 429, 500, 502, 503, 504)


class FetchError(RuntimeError):
    """İndirme kalıcı olarak başarısız oldu (denemeler tükendi ya da kalıcı hata kodu)."""


def log(message, stream=None):
    """İlerleme çıktısı. Tampon boşaltılıyor ki uzun indirmelerde canlı görünsün.

    Yazılamayan karakter çıktıyı **düşürmemeli**. Windows konsolu varsayılan
    olarak cp1254 ile kodluyor ve CTI raporlarından gelen metin özel-kullanım
    glifleri içeriyor (ör. Wingdings madde imi `\\uf0a7`). Ölçülen vaka:
    `scripts/eval_knowledge_retrieval.py` ilk sorunun önizlemesini basarken
    `UnicodeEncodeError` ile çöküyor ve değerlendirme hiç tamamlanmıyordu —
    yani bir kodlama ayrıntısı ölçümün tamamını engelliyordu.

    Bu yüzden yazılamayan karakterler yerine `?` konur ve satır yine basılır.
    Kodlanabilir çıktı **hiç değişmez**: yedek yol yalnızca istisna hâlinde
    çalışır.
    """
    out = stream or sys.stdout
    try:
        print(message, file=out, flush=True)
    except UnicodeEncodeError:
        encoding = getattr(out, "encoding", None) or "utf-8"
        safe = message.encode(encoding, errors="replace").decode(encoding, errors="replace")
        print(safe, file=out, flush=True)


def _backoff_delay(attempt, base, cap=60.0):
    """Üstel geri çekilme + jitter.

    Jitter olmadan paralel çalışan istemciler aynı anda uyanıp aynı anda tekrar
    denerdi; üst sınır ise beklemenin dakikalara çıkmasını engeller.
    """
    delay = min(base * (2**attempt), cap)
    return delay + random.uniform(0, base)


def _retry_after_seconds(response):
    raw = response.headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        # Tarih biçimli Retry-After da geçerli; ayrıştırmak yerine normal
        # geri çekilmeye düşüyoruz — yanlış ayrıştırmaktan iyi.
        return None


def get(
    url,
    params=None,
    headers=None,
    timeout=DEFAULT_TIMEOUT,
    retries=DEFAULT_RETRIES,
    backoff_base=2.0,
    session=None,
    sleep=time.sleep,
    stream=False,
):
    """Yeniden denemeli GET. Başarılı `requests.Response` döner, yoksa `FetchError`.

    `sleep` parametreye bağlandı: testler gerçek zamanda beklemeden geri çekilme
    davranışını doğrulayabilsin diye.
    """
    request_headers = {"User-Agent": USER_AGENT}
    if headers:
        request_headers.update(headers)

    caller = session or requests
    last_error = None

    for attempt in range(retries + 1):
        try:
            response = caller.get(
                url,
                params=params,
                headers=request_headers,
                timeout=timeout,
                stream=stream,
            )
        except requests.RequestException as e:
            last_error = f"{type(e).__name__}: {e}"
        else:
            if response.status_code == 200:
                return response

            last_error = f"HTTP {response.status_code}"
            if response.status_code not in RETRYABLE_STATUS:
                raise FetchError(f"{url} -> {last_error}")

            # Sunucu ne kadar bekleyeceğimizi söylediyse ona uyulur.
            retry_after = _retry_after_seconds(response)
            if retry_after is not None and attempt < retries:
                log(f"  {last_error}; sunucu {retry_after:.0f} sn bekle diyor...")
                sleep(retry_after)
                continue

        if attempt >= retries:
            break

        delay = _backoff_delay(attempt, backoff_base)
        log(f"  {last_error}; {delay:.1f} sn sonra tekrar ({attempt + 1}/{retries})...")
        sleep(delay)

    raise FetchError(f"{url} -> {retries + 1} denemenin hepsi başarısız ({last_error})")


def get_json(url, **kwargs):
    """GET + JSON ayrıştırma. Gövde JSON değilse `FetchError`."""
    response = get(url, **kwargs)
    try:
        return response.json()
    except ValueError as e:
        raise FetchError(f"{url} -> yanıt JSON değil ({e})") from e


# ── Atomik yazma ─────────────────────────────────────────────────
def write_json_atomic(path, payload, indent=2):
    """JSON'u önce geçici dosyaya yazar, sonra hedefin üzerine atomik olarak taşır.

    Doğrudan hedefe yazmak, süreç ortada ölürse geçerli veriyi yarım bir
    dosyayla değiştirir. `os.replace` aynı dosya sistemi içinde atomiktir:
    hedef ya eski ya yeni içeriktir, arada bir hâl yok.
    """
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)

    tmp_path = f"{path}.tmp-{os.getpid()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=indent)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
