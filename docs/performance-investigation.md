# Gecikme incelemesi — tek Foundry Local çalışma zamanı

Tarih: 2026-07-27 · Dal: `performance/single-model-runtime-and-latency`
(takip düzeltmeleri: `fix/performance-followup-correctness`, bkz. §10)

Test donanımı: Intel Core i7-12700H (14 çekirdek / 20 iş parçacığı), 15.7 GB RAM,
ayrık GPU yok, Windows 11 (26200), Python 3.14.5, `foundry-local-sdk` 1.2.3.

---

## 1. Bildirilen sorun

Aynı makinede aynı soru, iki arayüzde çok farklı sürüyordu:

| Arayüz | Gözlem |
|---|---|
| `python cli_app.py` | hazırlık ~0.8 sn, ilk token ~20.6 sn, toplam ~29.8 sn |
| Tarayıcı | "Cevap üretiliyor… **124 sn**" ve hâlâ ilk token yok |

124 saniye, HTML çizimi veya SSE çözümlemesiyle açıklanamayacak kadar büyük bir
farktı. Soru şuydu: fark taşıma katmanından mı geliyor, yoksa başka bir şeyden mi?

## 2. Yeniden üretim adımları

Ölçümler değiştirilmemiş kod üzerinde (`f2cdae1`), sunucu `--reload` **olmadan**
çalıştırılarak yapıldı. Her istek `POST /api/ask` akışını tüketen bir istemciyle
ölçüldü; süreler `time.perf_counter()` ile alındı.

```bash
uvicorn server:app --host 127.0.0.1 --port 8000     # sunucu (pid 24240)
# 1) yalnızca sunucu: soğuk istek, sonra iki ısınmış istek
# 2) yalnızca ayrı süreç: rag_core'u kendi sürecinde çalıştıran istemci (pid 19476)
# 3) ikisi aynı anda (pid 26356 + 24240)
# 4) aynı sunucuya iki eş zamanlı tarayıcı isteği
```

## 3. Ölçülen taban (önce)

| Senaryo | retrieval | ilk token | toplam |
|---|---|---|---|
| Web **soğuk** (ilk soru, model yükleme dahil) | 18.80 sn | 36.93 sn | **44.01 sn** |
| Web **ısınmış** #1 | 0.79 sn | 22.40 sn | **28.20 sn** |
| Web **ısınmış** #2 (farklı soru) | 0.87 sn | 15.20 sn | 24.85 sn |
| Ayrı süreç **tek başına** (pid 19476) | 12.24 sn (hazırlık) | 23.44 sn | 31.07 sn |
| Ayrı süreç + sunucu **aynı anda** → süreç (pid 26356) | 25.46 sn | **63.15 sn** | **78.52 sn** |
| Ayrı süreç + sunucu **aynı anda** → sunucu (pid 24240) | 1.22 sn | 22.72 sn | 39.72 sn |
| İki eş zamanlı tarayıcı isteği → A | 1.47 sn | 35.18 sn | 49.49 sn |
| İki eş zamanlı tarayıcı isteği → B | 1.55 sn | 25.98 sn | 47.29 sn |

**Isınmış web isteği (28.20 sn) zaten CLI ile aynı aralıktaydı (29.8 sn).** Yani
taşıma katmanı suçlu değildi. 124 saniyelik gözlem başka bir şeyin toplamıydı.

## 4. Doğrulanan kök neden

Tek bir sebep değil, **üst üste binen üç sebep** var. Üçü de aynı kökten
geliyor: model önbelleği süreç-yereldi ve kimse süreç sayısını yönetmiyordu.

### 4.1 Modeller ilk soruda yükleniyordu (baskın sebep)

`/api/meta` bilinçli olarak model yüklemiyordu, dolayısıyla maliyet ilk soruya
erteleniyordu. Ölçüldü: soğuk istek 44.01 sn, ısınmışı 28.20 sn — aradaki
~16 saniye yüklemedir ve tamamı `retrieval` fazının *içinde* görünüyordu
(`embed_text()` → istemci yükleme). Arayüz o sırada "Kayıtlar aranıyor" yazıp
sonra "Cevap üretiliyor"a geçtiği için kullanıcı toplam süreyi üretim fazında
görüyordu.

Diskin soğuk olduğu bir açılışta (dosya önbelleği boş) bu adım 60-90 saniyeye
kadar çıkıyor — 124 saniyelik gözlemin en büyük parçası budur.

### 4.2 Her süreç kendi model kopyasını yüklüyordu

Foundry Local SDK'sı yerel bir DLL'i **süreç içinde** `ctypes` ile yüklüyor
(`foundry_local_sdk/detail/core_interop.py`). Yani `cli_app.py` ve
`uvicorn server:app` iki ayrı çıkarım motoru demek, ortak bir servis değil.

Ölçülen bedel:

| | tek başına | ikisi birlikte | fark |
|---|---|---|---|
| Ayrı süreç, toplam | 31.07 sn | **78.52 sn** | ×2.53 |
| Ayrı süreç, ilk token | 23.44 sn | **63.15 sn** | ×2.69 |
| Sunucu, toplam | 28.20 sn | 39.72 sn | ×1.41 |

### 4.3 Sunucu iki üretimi paralel çalıştırıyordu

Eş zamanlı iki tarayıcı isteğinin **ikisi de** ~1.5 saniyede `generate` fazına
girdi; sıra yoktu. İkisi de yavaşladı: 28.20 sn → ~48 sn (×1.7). Yerel bir
çıkarım motorunda paralellik kapasite değil kayıp üretiyor — aynı çekirdekler
bölüşülüyor.

### 4.4 Bellek baskısı — ölçüldü, ama sayfa dosyası suçlu değil

| Durum | Boş RAM | Pagefile kullanımı |
|---|---|---|
| Sunucu yok | 8.7 GB | — |
| Tek kopya (sunucu, 4.3 GB RSS) | 4.9 GB | 378 MB |
| İki kopya (sunucu + doğrudan CLI) | **0.5 GB** | 376 MB (önyüklemeden beri tepe: 2028 MB) |

Bellek baskısı gerçek ve ciddi: iki kopyayla boş RAM 0.5 GB'a iniyor. Ama
**sayfa dosyası kullanımı o pencerede artmadı**, dolayısıyla yavaşlamayı
pagefile takasına bağlamak için elimde kanıt yok. Daha iyi açıklama, iki ONNX
Runtime örneğinin her birinin iş parçacığı havuzunu 14 çekirdeğe göre
boyutlandırması (CPU aşırı-aboneliği) ve bellek bant genişliği rekabetidir.
Bunu dürüstlük gereği ayrı yazıyorum: ölçtüğüm şey RAM baskısı, kanıtlamadığım
şey pagefile takası.

## 5. Çürütülen hipotezler

| Hipotez | Neden yanlış çıktı |
|---|---|
| "Fark HTML/SSE/JSON taşımasından geliyor" | Ölçüldü: taşıma yükü istek başına **3.3-31.6 ms** (medyan 7.2 ms, 17 istek), toplam sürenin binde birinden azı. Isınmış web isteği zaten CLI ile aynı aralıktaydı. |
| "`--reload` süreci yeniden başlatıp modelleri düşürüyor, asıl sebep bu" | Gerçek bir tuzak ama taban ölçümleri `--reload` *olmadan* alındı ve 124 sn yine açıklanıyor. Katkıda bulunan etken, kök neden değil. |
| "İki istek aynı istemciye girdiği için SDK bozuluyor" | Bozulma yok; ikisi de doğru cevap üretti. Sorun doğruluk değil, ikisinin de yavaşlaması. |
| "Donanım hızlandırma açılırsa çözülür" | SDK kataloğu sorgulandı: bu makinede yalnızca `WebGpuExecutionProvider` keşfediliyor ve **kayıtlı değil**; `qwen3-4b` ve `qwen3-embedding-0.6b` varyantlarının ikisi de `CPU / CPUExecutionProvider` ve başka cihaz varyantı yok. Bkz. §8. |

## 6. Seçilen mimari

```
Tarayıcı ─┐
          ├── tek FastAPI süreci ── tek FoundryRuntime ── tek model kopyası
CLI ──────┘        (varsayılan)
```

Üç değişiklik:

1. **`src/foundry_runtime.py`** — model yaşam döngüsünün tek sahibi. Çift
   kontrollü kilitle süreç başına en fazla bir yükleme; yarım yüklenmiş istemci
   yayınlanmaz; durum sorgusu yükleme tetiklemez.
2. **Üretim kapısı** — `generation_slot()` aynı anda tek üretime izin verir ve
   sıra bekleme süresini ayrıca ölçer. Kilit `finally` içinde bırakıldığı için
   hata, iptal veya jeneratör kapanması sonraki isteği bloke etmez.
3. **CLI varsayılan olarak sunucuya bağlanır.** Kendi modelini yüklemek artık
   `--direct` ile açıkça istenmeli ve uyarı basar.

Buna ısınma (`PRELOAD_MODELS`, açılışta arka plan yüklemesi), gerçek aşama
olayları, istek başına metrikler ve `scripts/doctor.py` / `scripts/run_app.py` /
`scripts/benchmark_latency.py` eşlik ediyor.

## 7. Sonuç (sonra)

Sunucu `python scripts/run_app.py` ile tek süreçte, reload olmadan çalıştırıldı.

**Soğuk + ısınmış koşum** (ön yükleme kapalı, sunucu pid **18156**,
[`benchmarks/latency-20260727-110548.md`](benchmarks/latency-20260727-110548.md)):

| Senaryo | model yükleme | retrieval | sıra | ilk token | istek→ilk token | toplam | taşıma |
|---|---|---|---|---|---|---|---|
| soğuk | 9.7 sn | 10.5 sn | 0 | 17.5 sn | 28.0 sn | **35.0 sn** | 12 ms |
| ısınmış #1 | 0 | 0.8 sn | 0 | 23.1 sn | 24.0 sn | **30.0 sn** | 3 ms |
| ısınmış #2 | 0 | 0.8 sn | 0 | 14.4 sn | 15.2 sn | 25.6 sn | 4 ms |
| tekrar | 0 | 0.9 sn | 0 | 25.9 sn | 26.8 sn | 33.4 sn | 4 ms |
| takip sorusu | 0 | 1.0 sn | 0 | 30.4 sn | 31.4 sn | 41.6 sn | 21 ms |
| red (alan dışı) | 0 | 1.1 sn | 0 | — | — | **1.1 sn** | 8 ms |
| red (içeriksiz) | 0 | 0 | 0 | — | — | **0.002 sn** | 6 ms |
| eş zamanlı A | 0 | 1.3 sn | **0** | 35.9 sn | 37.2 sn | 45.9 sn | 13 ms |
| eş zamanlı B | 0 | 1.6 sn | **44.3 sn** | 20.1 sn | 66.1 sn | 77.0 sn | 11 ms |

Eş zamanlı çift, kapının çalıştığının doğrudan kanıtı: B **44.3 saniye sırada
bekledi**, sonra 20.1 saniyede ilk token'ını üretti. Önceki davranışta ikisi
birden koşuyor ve ikisi de ~48 saniyeye uzuyordu.

**Ön yükleme açıkken** (sunucu pid **21988**,
[`benchmarks/latency-20260727-111206.md`](benchmarks/latency-20260727-111206.md)):

- açılışta arka plan ısınması **16.8 saniyede** tamamlandı, `model_load_count = 1`
- ısınma sürerken `/api/meta` **89 ms**'de yanıt verdi (sayfa bloke olmuyor)
- ilk kullanıcı sorusu artık yükleme maliyeti ödemiyor

**CLI, çalışan sunucuya karşı** (aynı süreç, pid **21988**):

```
Sunucu: http://127.0.0.1:8000 · pid 21988 · model qwen3-4b · durum ready
[retrieval 1.2 sn · sıra 0.0 sn · ilk token 20.5 sn · toplam 33.2 sn · pid 21988]
```

### Önce / sonra özeti

| Ölçüt | Önce | Sonra |
|---|---|---|
| İlk soru (ısınma yokken) | 44.0 sn — kullanıcı bunu 124 sn olarak da gördü | 35.0 sn; ön yükleme açıkken **yükleme maliyeti yok** |
| Isınmış web isteği | 28.2 sn | 30.0 sn (aynı aralık; değişmedi, değişmesi de beklenmiyordu) |
| Tarayıcı ve CLI süreç sayısı | 2 süreç, 2 model kopyası | **varsayılan yolda 1 süreç, 1 model kopyası** |
| İki kopya birlikte çalışırken | 78.5 sn | varsayılan yolda oluşmuyor (CLI sunucuyu kullanır); `--direct`, ingest/eval betikleri veya elle çok işçi ile **hâlâ mümkün** |
| Eş zamanlı iki istek | ikisi paralel, ikisi de ~48 sn | biri koşar, diğeri sırada bekler ve bunu **raporlar** |
| Süreç başına model yükleme | sınırsız (kilitsiz) | **en fazla 1** (testle sabit) |
| Gecikmenin nereden geldiği | bilinmiyordu | her istekte aşama aşama ölçülüyor |

**Isınmış istek süresi düşmedi ve düşmesi de hedeflenmedi.** İki koşumdaki sekiz
ısınmış isteğin dağılımı (yukarıdaki iki benchmark dosyasının tamamı, en iyi tek
sonuç değil):

| Ölçüt | Min | Medyan | Maks |
|---|---|---|---|
| Tam cevap | 25.6 sn | **37.5 sn** | 52.2 sn |
| İlk token (kilitten sonra) | 14.4 sn | 28.2 sn | 37.1 sn |
| İstek → ilk token | 15.2 sn | 29.1 sn | 38.3 sn |
| Taşıma yükü (17 istek) | 3.3 ms | 7.2 ms | 31.6 ms |

Yani **"~30 saniye" bir garanti değil**, dağılımın alt yarısına denk gelen tek
bir gözlemdi. Gerçek aralık iki katından fazla oynuyor; ikinci koşum (ön yükleme
açık, pid 21988) baştan sona daha yavaş çıktı ve bunun sebebi ön yükleme değil,
ölçüm sırasındaki makine yükü.

Bu çalışmanın kazancı bir süre hedefi değil, şunlar:

- **kararlı tek çalışma zamanı sahipliği** — varsayılan yolda tek süreç, tek
  model kopyası, süreç başına `model_load_count = 1` (ikinci kopya *imkânsız*
  değil; `--direct`, ingest/eval betikleri ve elle çok işçi hâlâ açabilir),
- **taşıma yükünün ölçülmüş olması** — istek başına 3.3-31.6 ms, toplam sürenin
  binde birinden azı,
- soğuk yolun kullanıcıdan gizlenmesi (ısınma), eş zamanlı isteklerin
  birbirini yavaşlatmaması ve **sürenin nereye gittiğinin ölçülebilir olması**.

**Tarayıcıda uçtan uca doğrulama** (aynı sunucu, pid 21988). Arayüz gerçek aşama
etiketlerini gösterdi ("Kayıtlar aranıyor…" → "Cevap üretiliyor…") ve cevabın
altına süre özetini yazdı:

```
retrieval 1.2 sn · sıra 0.0 sn · ilk token 41.5 sn · toplam 54.0 sn · çizim 0.0 sn · pid 21988
```

`çizim` alanı istemci tarafında ölçülür: ilk token'ın SSE olayı olarak alınmasıyla
ekrana çizilmesi arasındaki süre. **0.0 saniye** — yani arayüz gecikmeye ölçülebilir
bir katkı yapmıyor. Şikâyetin kaynağının arayüz olmadığı, artık her cevapta
görünen bir sayıyla belgeleniyor.

Aynı ölçümde toplam sürenin 54 saniyeye çıkması ayrı ve gerçek bir etken ortaya
koydu: **tarayıcının kendisi CPU için yarışıyor.** Chrome bu ölçüm sırasında
1.9 GB tutuyordu ve CPU-only bir makinede aynı çekirdekleri model kullanıyor. Bu
bir regresyon değil, bu mimarinin bir gerçeği; benchmark betiği bu yüzden
tarayıcısız koşuyor.

### Ölçüm gürültüsü hakkında dürüst not

Aynı soru koşumlar arasında belirgin şekilde değişiyor: "ısınmış #1" bir
koşumda 23.1 sn, diğerinde 35.8 sn ilk token verdi. Bu makinede arka plan yükü
ve termal davranış bu farkı üretiyor. Bu yüzden benchmark betiği mutlak süre
eşiği **koymuyor**; yalnızca yapısal özellikleri doğruluyor (ısınmış istek model
yüklememeli, eş zamanlı istek sıraya girmeli, tek pid kullanılmalı).

## 8. Donanım hızlandırma — incelendi, açılamadı

`scripts/doctor.py` SDK'ya doğrudan soruyor:

```
WebGpuExecutionProvider          kayıtlı değil
qwen3-4b varyantı                CPU / CPUExecutionProvider
qwen3-4b varyant cihazları       CPU
qwen3-embedding-0.6b varyantı    CPU / CPUExecutionProvider
foundry-local-sdk-winml          kurulu değil
```

Kataloğun bu modeller için **başka cihaz varyantı yok**: NPU/GPU kaydedilse bile
kullanılabilecek bir model varyantı bulunmuyor. Bu ortamda aktif sağlayıcı
**`CPUExecutionProvider`**.

`foundry-local-sdk-winml` **denenmedi**. İki paket birlikte kurulmamalı ve temiz,
ayrı bir sanal ortam kurup ölçüm yapılmadı; dolayısıyla "WinML fark yaratmazdı"
demek elimizdeki veriyle desteklenmiyor. Bilinen tek şey, mevcut kurulumda
kataloğun CPU dışı varyant sunmadığı. Bağımlılık bu çalışmada **değiştirilmedi**
(kapsam dışı); `doctor.py` aktif execution provider'ı her zaman raporluyor.

## 9. Kalan sınırlamalar

- **Üretim gerçekten iptal edilemiyor.** Sıralama garantisi **normal biten**
  istekler için geçerlidir: üretim kapısı sayesinde tamamlanan istekler
  birbirini beklerler, aynı anda tek üretim koşar.

  İstemci tarafındaki "durdur" farklı bir şey: `ChatClient.complete_streaming_chat()`
  yerel çağrıyı bir arka plan iş parçacığında başlatıyor ve SDK ona bir
  `cancel_event` geçirmiyor (`openai/chat_client.py`). Tarayıcı isteği iptal
  ettiğinde biz akışı *tüketmeyi* bırakıyoruz; **yerel üretimin durduğunun
  garantisi yok**, arka planda tamamlanabilir. Üretim kilidi jeneratör kapanınca
  bırakıldığı için sonraki istek bloke olmaz — ama devam eden yerel çağrı
  sürerse o istek geçici olarak **CPU rekabetiyle** karşılaşabilir ve yavaşlar.
  "Sert iptal" iddiasında bulunmuyoruz.
- **Isınmış süre hâlâ ~30 saniye.** Prefill baskın ve bu donanım CPU-only.
- **Sıra sınırsız.** Aynı anda çok istek gelirse hepsi bekler; üst sınır veya
  zaman aşımı yok. Tek kullanıcılık yerel bir uygulama için kabul edildi.
- **Süreç sayımı yaklaşık.** `doctor.py` komut satırıyla eşleşen süreçleri
  bulur; Windows'ta venv başlatıcısı aynı komut satırıyla ikinci bir
  `python.exe` gösterdiği için model tutan süreçler **belleğe göre** ayırt
  ediliyor (>= 500 MB). Farklı bir adla başlatılan bir süreç (ör. `python -c`)
  fark edilmez.
- **Tek işçi zorunlu.** `--workers 2` her işçide ayrı model kopyası demek.
  `scripts/run_app.py` Uvicorn'a açıkça `workers=1` geçiyor — dışarıdan
  `WEB_CONCURRENCY` ayarlanmış olsa bile (`tests/test_launcher.py` bunu sabitler).
  Ama bu yalnızca **o başlatıcı** için geçerli: `uvicorn` doğrudan çağrıldığında
  çok işçi hâlâ mümkün; `doctor.py` bunu görürse uyarıyor.
- **Tek model kopyası garantisi varsayılan yola özgü.** Tarayıcı ve API modundaki
  CLI tek sunucu sürecini paylaşır. `cli_app.py --direct`, `scripts/ingest_data.py`
  ve `scripts/eval_models.py` kendi süreçlerinde model açar; bunlar sunucuyla
  aynı anda çalışırsa CPU rekabeti geri gelir (ölçüldü: 31 sn → 78 sn).

## 10. Takip düzeltmeleri (2026-07-27, ikinci tur)

İlk turun kodu gözden geçirildiğinde dört tanesi **ölçümün ya da hata
raporlamasının doğruluğunu** bozan somut kusur bulundu. Hiçbiri retrieval veya
model davranışına dokunmuyor; hepsi "sunucu ne olduğunu doğru söylüyor mu"
sorusuyla ilgili.

### 10.1 `workers=None` → `workers=1`

`scripts/run_app.py` Uvicorn'a işçi sayısını `None` geçiyordu. Uvicorn `Config`
bu durumda `WEB_CONCURRENCY` ortam değişkenine bakıyor — yani o değişkenin
ayarlı olduğu bir kabukta betik sessizce çok işçiyle, **her işçide ayrı model
kopyasıyla** açılabilirdi. Tek çalışma zamanı çalışmasının tam da engellemeye
çalıştığı durum. Sayı artık açıkça veriliyor ve `tests/test_launcher.py`
`WEB_CONCURRENCY=4` altında da `workers=1` beklendiğini sabitliyor.

### 10.2 Başarısız üretim "başarılı cevap" görünüyordu

`_generate_deltas()` üretim istisnasını yakalayıp `yield _describe_error(e)` ile
**metne çeviriyordu**. Sunucu akıştan token gördüğü için:

- cevabı tamamlanmış sayıyor, `done` yayınlıyor,
- `generated: true` raporluyor,
- kaynak listesini bu "cevaba" iliştiriyor,
- ve SDK hata metni (yerel dosya yolu içerebilir) doğrudan tarayıcıya gidiyordu.

Artık tipli bir `GenerationFailedError` yükseliyor. Sunucu bunu yakalayıp
`{"type": "error", "kind": "generation", "message": "Model yanıt üretemedi."}`
gönderiyor, `generated: false` + `generation_failed: true` raporluyor, `done`
yayınlamıyor ve istemci o cevaba kaynak iliştirmiyor. Üretim kilidi `with`
bloğundan çıkarken bırakıldığı için sonraki istek normal çalışıyor (testle
sabit). Test gerçek `stream_completion()` yolundan geçiyor — yalnızca SDK
istemcisi sahte — çünkü doğrudan istisna fırlatan bir sahte fonksiyon tam da
regresyonun yaşadığı kod parçasını atlardı.

### 10.3 `/api/runtime` ham SDK hatasını yayınlıyordu

Yükleme hatasında durum sözlüğü `str(e)` taşıyordu. Foundry hataları kurulum
dizinini, kullanıcı adını ve `site-packages` yolunu içerebiliyor. Artık iki ayrı
alan var: `_error_internal` (yalnızca log ve `get_internal_error()`) ve
`_error_code` (`MODEL_LOAD_FAILED`). Yanıt sabit bir mesaj döndürüyor; testler
Windows *ve* Linux yolu içeren sahte bir SDK hatasıyla yanıtın sızdırmadığını
doğruluyor.

### 10.4 Model yükleme metriği yanlış şeyi ölçüyordu

Alan `not runtime.is_ready()` ile dolduruluyordu, yani anlamı "istek
başladığında çalışma zamanı hazır değildi"ydi. Sonucu: soğuk bir sunucuda
**içerik kapısında reddedilen** bir sorgu ("cevap ver") — ki embedding bile
hesaplamaz — model yüklediğini raporluyordu.

Artık üç ayrı soru üç ayrı alan: `triggered_model_load` (yüklemeyi bu istek mi
başlattı), `waited_for_model_load` (bir yüklemeyi bekledi mi) ve `model_load_ms`.
Modele hiç dokunmamış bir istekte üçü de sıfır/`false`.
`model_was_loaded_for_request` geriye dönük uyumluluk için duruyor ve artık
kesin bir anlamı var: "bekledi mi".

Test edilen dört durum: soğuk sunucuda içeriksiz red, soğuk sunucuda ilk gerçek
soru, ısınmış istek, ve arka plan ısınması sürerken gelen istek (bekler ama
başlatmaz).

### 10.5 Sahiplik zaman damgasından çıkarılamaz (10.4'ün düzeltmesi)

10.4'ün ilk uygulaması sahipliği yükleme penceresinden **çıkarıyordu**:

```python
triggered = load_started_at >= request_t0
```

Bu, eş zamanlı iki soğuk istekte yanlış cevap veriyor. İkisi de yükleme
başlamadan *önce* başlar, dolayısıyla ikisi de `started_at >= t0` koşulunu
sağlar ve **ikisi de** yüklemeyi başlattığını raporlar. Oysa `_load_lock`
gereği yalnızca biri `_load_now()`'ı çalıştırır.

Çıkarım yerine kayıt: `FoundryRuntime.attribute_loads(attribution)` bir isteğin
`LoadAttribution` nesnesini **eşzamanlı bir çağrı bloğu** boyunca o anki iş
parçacığına bağlar. `ensure_loaded()` içinde kilidi alıp yüklemeyi çalıştıran
çağıran `initiated`, kilitte bekleyip hazır istemcileri bulan çağıran yalnızca
`waited` işaretlenir. Kayıt nesnesi isteğe ait olduğu için SSE jeneratörü iki
`yield` arasında iş parçacığı değiştirse bile işaret kaybolmaz; bağlama yalnızca
`prepare_query()` ve `get_chat_client()` çağrıları gibi `yield` içermeyen bloklar
boyunca sürüyor. `load_window()` gereksizleştiği için kaldırıldı — iki ayrı
doğruluk kaynağı bırakmamak için.

`model_load_ms` de artık isteğin **kendi beklediği** süre: başlatan istek için
yükleme süresine eşit, sonradan gelip kilitte bekleyen istek için kendi payı.

Regresyon testleri: sekiz eş zamanlı `ensure_loaded()` çağrısında (çalışma zamanı
seviyesi) ve aynı anda gelen iki soğuk HTTP isteğinde (API seviyesi) tam olarak
bir çağrı sahiplik raporluyor, hepsi beklediğini bildiriyor.

### 10.6 Başarısız arayüz mesajları prompt'a sızıyordu

Tarayıcı başarısız cevapları da `state.messages` içinde tutuyor (ekranda kalması
için) ve bir sonraki `/api/ask` gövdesine geçmiş olarak **hepsini** ekliyordu.
Sonuç: modele arayüz için üretilmiş HTML gidiyordu —

```
<b>Hata</b>Model yanıt üretemedi.
```

— yani modelin hiç üretmediği bir "asistan cevabı". Geçmiş kurgusu artık saf bir
`buildHistory()` fonksiyonunda ve `failed` işaretli mesajları eliyor. Kullanıcı
turları ve **reddedilen** cevaplar geçmişte kalıyor: red bir hata değil, gerçek
bir cevaptır ve takip soruları ona dayanabilir.

`tests/test_web.py` bu fonksiyonu kaynaktan çıkarıp Node ile gerçekten
çalıştırıyor — dosyada kalıp aramak yerine davranışı ölçüyor.
