# Siber Güvenlik Asistanı (Local RAG)

Yerel bir LLM ve RAG (Retrieval-Augmented Generation) mimarisi kullanan siber güvenlik
asistanı. NVD'den çekilen CVE kayıtlarını ve `data/reports/` klasörüne eklenen APT /
Siber Tehdit İstihbarat (CTI) raporlarını sorgulayabilir.

Sorgu anında **hiçbir ağ çağrısı yapılmaz**: embedding üretimi, vektör arama ve cevap
üretimi tamamen cihaz üzerinde, Microsoft Foundry Local ile çalışır. (Tek istisna
`scripts/fetch_nvd.py` — CVE verisini toplayan, tek seferlik bir *build* adımı.)

Microsoft Yaz Stajı "Foundry Local ile Yerel RAG Uygulaması" projesi kapsamında
geliştirilmektedir.

## Mimari

```
Tarayıcı (web/)  ──HTTP+SSE──►  server.py     ┐
                                  (FastAPI)   │  arayüz katmanı
Terminal        ─────────────►  cli_app.py    ┘
                                     │
                                     ▼
                              src/rag_core.py    (pipeline: retrieval + generation)
                                 │        │
                      ┌──────────┘        └──────────┐
                      ▼                              ▼
                knowledge_base.db              Foundry Local
                (SQLite: chunk + vektör)       (embedding + chat modeli, on-device)
```

`src/rag_core.py` arayüzden tamamen bağımsızdır — hiçbir web kütüphanesi import etmez.
Aynı pipeline hem tarayıcı hem terminal tarafından kullanılır; `server.py` yalnızca HTTP
taşıması, oturum durumu ve akışın SSE'ye çevrilmesiyle ilgilenir, retrieval/üretim
mantığını tekrarlamaz.

## Kullanılan teknolojiler

| Bileşen | Teknoloji |
|---|---|
| On-device LLM runtime | Microsoft Foundry Local SDK |
| Chat modeli | `qwen3-4b` (2763 MB, ONNX, CPU) — dört aday arasından ölçümle seçildi |
| Embedding modeli | `qwen3-embedding-0.6b-generic-cpu` (495 MB, ONNX, CPU, 1024 boyut) |
| Vektör deposu | SQLite (embedding'ler JSON string olarak) |
| Benzerlik hesabı | NumPy (normalize edilmiş vektörlerde iç çarpım) |
| Retrieval | Hibrit: kosinüs + IDF ağırlıklı sözcüksel kapsama |
| Test | pytest (90 test, model gerektirenler işaretli) |
| Web sunucusu | FastAPI + Uvicorn |
| Web arayüzü | Bağımlılıksız HTML/CSS/JS (framework yok) |
| Cevap akışı | Server-Sent Events |
| PDF metin çıkarma | PyPDF2 |

LangChain veya ChromaDB kullanılmadı; retrieval katmanı doğrudan Foundry Local SDK ve
SQLite üzerine yazıldı. Arayüzde de build adımı, paket yöneticisi veya CDN yok — üç
statik dosya (`web/index.html`, `style.css`, `app.js`) doğrudan sunuluyor. Bu bir sadelik
tercihi değil, gereksinim: uygulamanın çevrimdışı çalışması gerekiyor, dolayısıyla
tarayıcının harici bir kaynağa istek atmaması gerek.

## Kurulum

```bash
git clone https://github.com/beratkrmn7/CyberSecurity-Assistant-RAG.git
cd CyberSecurity-Assistant-RAG

python -m venv venv
venv\Scripts\activate          # Linux/macOS: source venv/bin/activate
pip install -r requirements.txt

copy .env.example .env         # Linux/macOS: cp .env.example .env
```

### 1. Modelleri indir (~2.3 GB, tek seferlik)

```bash
python scripts/download_models.py
```

Bu adımı atlarsan modeller ilk soruda otomatik iner, ama indirme yarımken soru sorarsan
`Model path does not exist` hatası alırsın. Modeller `~/.cybersec-rag-assistant/cache/models/`
altına kaydedilir (yol `.env` içindeki `APP_NAME`'den türetilir).

### 2. CVE verisini çek

```bash
python scripts/fetch_nvd.py --severity CRITICAL HIGH --per-severity 50
```

Tek seviye çekersen severity filtresi işlevsiz kalır, o yüzden en az iki seviye önerilir.

### 3. (Opsiyonel) CTI raporu ekle

PDF raporlarını `data/reports/` klasörüne kopyala. Alternatif olarak uygulama
çalışırken kenar çubuğundaki yükleme kutusunu kullanabilirsin (veritabanını sıfırlamaz,
üzerine ekler).

### 4. Veritabanını oluştur

```bash
python scripts/ingest_data.py
```

Bu betik `chunks` tablosunu **sıfırdan doldurur** (mevcut kayıtları siler). Dokümanları
değiştirdiğinde çalıştır.

### 5. Çalıştır

```bash
uvicorn server:app --reload    # web arayüzü → http://127.0.0.1:8000
python cli_app.py              # terminal
```

Modeller ilk soruda tembel olarak yüklenir (sayfa açılışı bloke olmasın diye). İlk cevap
bu yüzden uzun sürer; arayüz bu sırada geçen süreyi gösterir.

## Nasıl çalışıyor

1. **Ingestion** — PDF'ler cümle bütünlüğü korunarak ~150 kelimelik, 30 kelime örtüşmeli
   parçalara bölünür (`src/chunking.py`). Her parça embedding'e çevrilip SQLite'a yazılır.
2. **İçerik kapısı** — Soru durak sözcüklerden arındırılır. Geriye hiçbir kelime kalmazsa
   ("cevap ver", "nasılsın") sorgu bir konu belirtmiyor demektir; arama bile yapılmaz.
   Bağlam varsa önceki turun kayıtlarına dönülür, yoksa kullanıcıdan konu istenir.
3. **Retrieval** — Soru embed edilir. Tüm vektörler başlangıçta RAM'e alınıp normalize
   edildiği için kosinüs benzerliği tek bir matris çarpımına indirgenir. Buna IDF ağırlıklı
   **sözcüksel kapsama** eklenir (`birleşik = kosinüs + HYBRID_BETA × sözcüksel`); Türkçe
   soru / İngilizce doküman çiftinde saf semantik tek başına yetersiz kalıyor. En iyi
   `TOP_K` parça alınır.
4. **Eşik** — `MIN_SCORE` altındaki parçalar atılır. Hiçbiri geçemezse LLM **hiç
   çağrılmaz**, "bilgi bulunamadı" cevabı döner.
5. **Generation** — Seçilen parçalar kaynak etiketleriyle prompt'a eklenir; system prompt
   modele yalnızca bağlamı kullanmasını ve bilmediğinde bunu söylemesini talimatlar.
   Cevap **akış (streaming) halinde** yazılır: kullanıcı ilk kelimeleri ~6 saniyede görür,
   tamamını beklemek ~20 saniye sürer.
6. **Tekrar denetimi** — `RepetitionGuard` akış sırasında cümle imzalarını izler; model
   kendini tekrar etmeye başlarsa üretim orada kesilir.
7. **Kaynak gösterimi** — Her cevabın altında kullanılan kaynak, chunk id, severity ve
   benzerlik skoru listelenir.

### Sohbet belleği

Takip soruları ("bu teknikleri açıkla") için arama sorgusu, önceki **kullanıcı sorusunun**
ilk 40 kelimesiyle zenginleştirilir. Önceki *asistan cevabını* eklemek konuyu taşır ama
yüzlerce token uzunlukta olabildiği için sorgu vektörünü seyreltip retrieval'i bozuyordu.

Genişletme **koşullu** yapılır: yalnızca soru bir zamirle önceki bağlama yaslanıyorsa
(`needs_context()` — "bu", "bunları", "o", "peki" ...). Konusunu kendi belirten sorular
olduğu gibi aranır, yoksa konu değişimlerinde önceki konu araya karışır.

Karar Türkçe karakterlerden bağımsız verilir: "bunları", "bunlari" ve "BUNLARI" aynı
şekilde tanınır.

Önce daha "akıllı" bir yaklaşım denendi — iki sorguyu da çalıştırıp yüksek skoru seçmek —
ve ölçümle **yanlış** olduğu görüldü. Farklı sorguların skorları kıyaslanabilir değil:

| Sorgu | En iyi skor | Dönen kaynak |
|---|---|---|
| "Apache zafiyetleri neler?" | 0.368 | CVE kayıtları |
| Lazarus sorusu + "Apache zafiyetleri neler?" | 0.560 | **Lazarus raporu** |

Yüksek skoru seçmek, Apache sorusunu Lazarus içeriğiyle cevaplamak olurdu. Skor
"tutarlı bir kümeye ne kadar benziyorum" ölçer, "kullanıcının sorusuna ne kadar
uygunum" değil.

**Önceki chunk'lara dönüş.** Genişletilmiş sorgu seyreltildiği için skoru eşiğin altına
düşebiliyor: ölçülen vaka — 0.441 alan Apache sorusuna "bunlari detaylandir" eklenince
skor 0.382'ye iniyor ve meşru bir takip sorusu reddediliyordu. Oysa "bunları detaylandır"
zaten önceki turda gösterilen kayıtları kastediyor. Bu yüzden takip sorusu eşiği
geçemezse önceki turun chunk'ları kullanılıyor. Bu geri dönüş yalnızca zamir içeren
sorularda devreye girer — konusunu kendi belirten alakasız bir soru yine reddedilir.

### Metadata filtreleri

Saf semantik arama "severity'si CRITICAL olanlar" gibi kategorik kısıtları uygulayamaz.
Kenar çubuğundaki **Severity** ve **Kaynak** filtreleri, benzerlik hesabından önce aday
kümesini daraltır.

## Arayüz

Proje planı üç arayüz seçeneği sunuyordu: CLI (Option A), Streamlit (Option B), kendi
HTML/JS arayüzün (Option C). Önce B yapıldı, sonra C'ye geçildi; A hâlâ duruyor.

**Neden Streamlit bırakıldı.** Streamlit her etkileşimde betiğin tamamını baştan
çalıştırır. Bu model iki somut soruna yol açıyordu:

- **Kaynaklar geçmişte kalmıyordu.** Sohbet geçmişi yalnızca `role`/`content` tutuyordu,
  dolayısıyla sayfa her yeniden çalıştığında önceki cevapların kaynak listeleri
  kayboluyordu. Kaynak gösterimi bu projenin ana çıktılarından biri olduğu için bu
  küçük bir kusur değildi.
- **Akış sunucu tarafında yeniden çiziliyordu** (bkz. "Yanıt süresi"), bunu telafi etmek
  için `batch_stream()` yazmak gerekmişti.

Şimdi kaynaklar mesaj nesnesinin *içinde* saklanıyor, dolayısıyla geçmişte kalıcı.

**Neden SSE, neden EventSource değil.** Cevap token token akıyor. Tarayıcının yerleşik
`EventSource` API'si yalnızca GET destekler; oysa soru + sohbet geçmişi + filtreler bir
POST gövdesinde gidiyor. Bu yüzden akış `fetch` + `ReadableStream` ile alınıp SSE
biçimi elle çözülüyor.

**Sunucu neden `async def` değil.** Foundry Local SDK çağrıları senkron ve uzun sürer
(model yükleme dakikalar, üretim ~12 sn). `async def` içinde çalışsalardı event loop'u
kilitler, tek bir soru tüm sunucuyu dondururdu. Uç noktalar bilinçli olarak `def`
tanımlandı; FastAPI bunları thread havuzunda çalıştırır.

**Tanılama modu.** Kenar çubuğundaki "Yalnızca retrieval" anahtarı `/api/score` uç
noktasını çağırır: LLM hiç çalıştırılmadan, sorgunun her chunk'a benzerlik skoru ve
eşiği geçip geçmediği gösterilir (<1 sn). CLI'daki `/skor` komutunun karşılığıdır ve
eşiğin nasıl çalıştığını demo sırasında göstermek için kullanışlıdır.

**Eski Streamlit arayüzü** (`app.py`) silinmedi ama artık bakımı yapılmıyor ve
`requirements.txt` içinde `streamlit` yok. Çalıştırmak istersen ayrıca kurman gerekir.

## Değerlendirme

### Retrieval kapısının kalibrasyonu

Kapı iki farklı hata türüne karşı savunma yapmak zorunda ve bunlar **aynı araçla**
çözülmüyor. Ölçüm 29 soruluk etiketli bir probe setiyle yapıldı (`scripts/eval_retrieval.py`):

| Grup | n | Ne olmalı | Örnek |
|---|---|---|---|
| Alakalı | 12 | Cevaplanmalı | "Apache zafiyetleri neler?" |
| Alakasız | 7 | Reddedilmeli | "mercimek çorbası tarifi" |
| İçeriksiz | 10 | Reddedilmeli | "cevap ver", "nasılsın" |

#### Bulgu 1: Saf kosinüs bu üç grubu ayıramıyor

76 chunk'lık veritabanına karşı, en yüksek kosinüs benzerliği:

| Grup | En düşük | En yüksek |
|---|---|---|
| Alakalı | 0.325 | 0.557 |
| Alakasız | 0.200 | 0.407 |
| İçeriksiz | 0.326 | 0.409 |

**Aralıklar iç içe.** Hiçbir eşik değeri iyi çalışmıyor: 0.40'ta 4 meşru soru kaçıyor ve
3 alakasız sorgu geçiyor; 0.42'ye çıkarınca yanlış geçen sıfırlanıyor ama kaçan 5'e
yükseliyor. Bu, projenin ilk sürümünde canlıda görülen hatanın kaynağı — **"cevap ver"
sorgusu 0.409 alıp eşiği sıyırıyor ve model alakasız CVE'lerle cevap uyduruyordu.**

#### Bulgu 2: z-skoru hipotezi yanlış çıktı

İlk hipotez şuydu: spesifik bir sorgunun skor dağılımı *tepeli*, belirsiz bir sorgununki
*düz* olmalı; öyleyse `z = (top1 − ortalama) / standart sapma` grupları ayırır. Ölçüm bunu
çürüttü:

| Grup | z en düşük | z en yüksek |
|---|---|---|
| Alakalı | 1.95 | 3.64 |
| Alakasız | 1.96 | 2.74 |
| İçeriksiz | 1.38 | 2.17 |

Çakışma ham skordakinden farksız. `z >= 2.0` kuralı 11 alakasız sorgunun geçmesine izin
veriyor. Hipotez terk edildi.

#### Bulgu 3: İçerik kelimesi sayısı, içeriksiz grubu tam olarak ayırıyor

Durak sözcükler ("cevap", "ver", "anlat", "nasıl", "peki" ...) atıldığında geriye kalan
kelime sayısı:

| Grup | İçerik kelimesi |
|---|---|
| Alakalı | **hepsi ≥ 3** |
| Alakasız | hepsi ≥ 3 |
| İçeriksiz | **hepsi = 0** |

Çakışma yok. Bu, **skorla çözülemeyen** bir problemin skor dışı bir sinyalle çözülmesi:
"cevap ver" sorgusu düşük skor aldığı için değil, *hiçbir konu belirtmediği* için
reddedilmeli. Ayrı bir hata sınıfı olduğu için mesajı da farklı — kullanıcıya eşik değeri
değil, ne yazması gerektiği söyleniyor.

Bu kapı alakasız-ama-anlamlı sorguları (mercimek çorbası) elemez; onlar için hâlâ eşik
gerekiyor.

#### Bulgu 4: Sözcüksel örtüşme, yanlış alarm üretmeyen tek yönlü bir kanıt

Sorular Türkçe, CVE metinleri İngilizce. Ama dil farkına **rağmen** birebir eşleşen
kelimeler var: özel adlar ve teknik terimler iki dilde de aynı yazılıyor (Apache, Windows,
Lazarus, phishing, SOC, buffer overflow, CVE). "Mercimek" ise hiçbir chunk'ta geçmiyor.

IDF ağırlıklı sözcüksel kapsama (`scripts/eval_hybrid.py`):

| Grup | En düşük | Ortalama | En yüksek |
|---|---|---|---|
| Alakalı | 0.000 | 0.172 | 0.388 |
| Alakasız | **0.000** | **0.000** | **0.000** |
| İçeriksiz | **0.000** | **0.000** | **0.000** |

Alakasız ve içeriksiz grupların **hepsinde tam sıfır**. Yani sözcüksel skor asla yanlış
alarm vermiyor: pozitifse sorgu gerçekten korpustaki bir terimden bahsediyordur. 12
alakalı sorgunun 10'unda pozitif; kalan 2'si tamamen Türkçe ifade edilmiş
("uzaktan kod çalıştırmaya izin veren açıklar").

#### Sonuç: hibrit skor + içerik kapısı

```
birleşik = kosinüs + HYBRID_BETA × sözcüksel_kapsama
cevapla  ⟺  içerik_kelimesi ≥ 1  VE  birleşik ≥ MIN_SCORE
```

| Konfigürasyon | Geçen (12) | Reddedilen (17) | Kaçan | Yanlış geçen | Toplam hata |
|---|---|---|---|---|---|
| Saf kosinüs, eşik 0.40 (eski) | 8 | 14 | 4 | 3 | **7** |
| β=0.3, eşik 0.40 | 11 | 16 | 1 | 1 | **2** |
| **β=0.3, eşik 0.42 (seçilen)** | **10** | **17** | **2** | **0** | **2** |
| β=0.5, eşik 0.44 | 10 | 17 | 2 | 0 | 2 |

Toplam hata 7'den 2'ye indi. 0.40 ve 0.42 arasındaki seçim bir **değer yargısı**, ölçüm
ikisini eşit gösteriyor:

- **0.42** yanlış geçeni sıfırlar, karşılığında 2 meşru soru kaçırır
- **0.40** bir soru daha kurtarır, karşılığında 1 alakasız sorgunun geçmesine izin verir

**0.42 seçildi.** Gerekçe, projenin ilk sürümünün önceki tercihini (recall önceliği)
tersine çevirdi: canlı kullanımda yanlış geçen bir sorgunun sonucu, kendinden emin tonda
uydurulmuş bir cevap ve **sahte kaynak listesi** oldu. Bir güvenlik asistanında bu,
reddedilmekten daha zararlı — red mesajı en azından skoru ve ne yapılacağını söylüyor.
`MIN_SCORE=0.40` ile `.env` üzerinden geri alınabilir.

Kalan 2 kaçan soru, ikisi de yeniden ifade edilince geçiyor:

| Kaçan sorgu | Birleşik skor |
|---|---|
| "Kritik seviyeli Windows zafiyetleri neler?" | 0.362 |
| "uzaktan kod çalıştırmaya izin veren açıklar" | 0.403 |

Hibrit skorun yan faydası: README'nin önceki sürümünde belgelenen **yanlış negatif
düzeldi.** "Apache zafiyetleri neler?" saf kosinüsle 0.368 alıp reddediliyordu; sözcüksel
katkıyla 0.462'ye çıkıp geçiyor.

Veritabanı değiştiğinde yeniden kalibre etmek için:

```bash
python scripts/eval_retrieval.py    # hangi sinyal ayırıyor?
python scripts/eval_hybrid.py       # beta ve eşik ızgarası
```

Tek bir sorguyu incelemek için arayüzdeki "Yalnızca retrieval" anahtarı ya da:

```
python cli_app.py
Soru: /skor Lazarus grubu hangi teknikleri kullanıyor?
```

Bu komut LLM'i çağırmadan skorları ve hangi parçaların eşiği geçtiğini gösterir.

### Tekrar (repetition) sorunu

Model, aynı cümleyi token limiti dolana kadar tekrarlıyordu. Sırasıyla üç şey denendi;
**işe yarayan üçüncüsü oldu ve sebep beklenenden basitti.**

**1. Tekrar cezaları — işe yaramadı.** `frequency_penalty` / `presence_penalty`
ölçümlerde tutarlı bir kazanç vermedi; 0.6/0.3 bir örnekte durumu belirgin şekilde
kötüleştirdi. Varsayılan olarak kapalı, `.env` üzerinden açılabilir.

**2. Üretim payını kısmak — kısmen işe yaradı.** Döngü ölçütü: bir 3-gram'ın 5+ kez
tekrarlanması.

| Konfigürasyon | Felaket döngü | distinct-3 | En kötü tekrar |
|---|---|---|---|
| `MAX_TOKENS=600`, `TOP_K=2` | 3/3 | 0.668 | 10 |
| `MAX_TOKENS=400`, `TOP_K=3` | 1/3 | 0.690 | 7 |

**3. Prompt'tan "detaylı yanıt ver" talimatını kaldırmak — sorunu bitirdi.** Asıl sebep
buydu: modele "detaylı yaz" deniyordu ama bağlamda aktaracak ~450 karakterlik içerik
vardı, model de aradaki boşluğu kendini tekrar ederek dolduruyordu.

| Prompt | Süre | Üretilen token | Uzunluk | Felaket döngü |
|---|---|---|---|---|
| "detaylı bir yanıt ver" | 18.3 sn | 376 | 1342 kr | **3/3** |
| "kısa ve öz, en fazla 4-5 cümle" | **12.4 sn** | 137 | 448 kr | **0/3** |

En kötü 3-gram tekrarı 5/17/6 → 1/3/1'e indi. Yani kısalık talimatı hem tekrarı bitirdi
hem yanıt süresini %32 kısalttı. İlk teşhis ("kök neden model kapasitesi, çözüm daha
büyük model") yanlıştı — kök neden prompt'un kendisiydi.

`RepetitionGuard` yine de güvenlik ağı olarak duruyor: her cümlenin ilk 6 kelimesi imza
olarak alınır, aynı imza ikinci kez göründüğünde üretim orada kesilir. Akış sırasında
çalıştığı için kalan token'lar hiç beklenmez. Gerçek çıktı üzerinde doğrulandı: bilinen
kötü vaka 1332 → 866 karaktere indi, en kötü tekrar 7 → 4 oldu; sağlıklı cevaplar byte
düzeyinde değişmedi (aşırı kırpma yok).

**4. Cümle içi öbek döngüsü — güvenlik ağının kör noktasıydı.** Model karşılaştırma
koşumu (`scripts/eval_models.py`) yeni bir vaka ortaya çıkardı: model cümleyi *hiç
bitirmeden* aynı öbeği yineliyordu.

> ...uzun bir değer alarak **bir sonucu vermesi yoluyla, bir sonucu vermesi yoluyla,
> bir sonucu vermesi yoluyla,** ...  *(27 kez)*

Cümle imzası noktalamaya dayandığı için bu vakada hiç hesaplanmıyordu; guard tamamen kör
kaldı ve üretim 400 token limitine kadar sürdü. Ölçüm: 1139 karakter, 18.2 saniye, en
kötü 3-gram tekrarı 27.

Çözüm, cümle imzasının yanına ikinci bir ölçüt koymak oldu: akan metnin kelime
3-gram'ları sayılıyor, bir 3-gram 5 kez görülünce üretim kesiliyor. Eşik ölçümle seçildi —
sağlıklı cevaplarda en kötü 3-gram tekrarı 1-3, döngüye girenlerde 5+.

| Ölçüt | Öncesi | Sonrası |
|---|---|---|
| Kötü vakanın uzunluğu | 1139 kr | **573 kr** |
| En kötü 3-gram tekrarı | 27 | **5** |
| distinct-3 (5 soru ort.) | 0.861 | **0.959** |
| Sağlıklı 4 cevap | — | **byte düzeyinde değişmedi** |

Sağlıklı cevapların birebir aynı kalması önemli: ölçüt döngüyü kesiyor ama normal metne
dokunmuyor.

### Model seçimi

README'nin önceki sürümü "daha büyük bir model (örn. `phi-3.5-mini`) belirgin iyileşme
sağlar" diyordu. Bu **test edilmemiş bir tahmindi ve ölçüm onu çürüttü.**

Dört model aynı RAG bağlamı üzerinde karşılaştırıldı (`scripts/eval_models.py`, 5 soru).
Prompt'lar birebir aynı gönderildi, retrieval bir kez yapıldı; ölçülen tek değişken üretim.
Tam çıktılar: [`docs/model-comparison.md`](docs/model-comparison.md).

| Model | Boyut | Ort. süre | İlk token | Ort. uzunluk | distinct-3 | Kırpılan |
|---|---|---|---|---|---|---|
| `qwen2.5-1.5b` (mevcut) | 1842 MB | **8.9 sn** | **5.3 sn** | 379 kr | 0.959 | 1/5 |
| `qwen3-1.7b` | 1355 MB | 16.0 sn | 8.5 sn | 365 kr | **0.735** | 1/5 |
| `phi-3.5-mini` | 2648 MB | 39.3 sn | 19.9 sn | 523 kr | 0.852 | 1/5 |
| `qwen3-4b` | 2763 MB | 33.0 sn | 23.3 sn | **217 kr** | 0.955 | **0/5** |

**`phi-3.5-mini` en kötüsü — hem yavaş hem anlaşılmaz.** 4.4 kat yavaş çalışıp uydurma
kelimelerden oluşan metin üretiyor: *"web surreyyle"*, *"hiçbir yeri esenlikle uygulayan
geçit köşemi"*, *"yönetileştikçe yönetileştikçe yalnızlık zedelerini"*. Phi ailesi
İngilizce ağırlıklı eğitilmiş; parametre sayısı tek başına Türkçe kalitesini belirlemiyor.

**`qwen3-1.7b` en çok tekrar edeni.** Tek tek bakıldığında en iyi cevabı o veriyor
(*"**cross-site scripting (XSS)** ve **social engineering**"* — teknik terimleri system
prompt'un istediği gibi İngilizce bırakıyor), ama distinct-3 değeri 0.735 ile en düşük:
cümleleri ve liste maddelerini kelimesi kelimesine yineliyor.

**`qwen3-4b` kalitede açık ara önde.** Tek modelde hiç kırpılma yok, en kısa cevapları
üretiyor (yani "en fazla 4-5 cümle" talimatını en iyi izleyen), terimleri doğru bırakıyor.
Aynı soruda fark:

| Model | "Apache zafiyetleri neler?" |
|---|---|
| `qwen2.5-1.5b` | "...büyük harflerle yazılmış veya küçük harflerle yazılmış dosya adlarına göre kısıtlamasına erişimi engellebilir" |
| `qwen3-4b` | "Apache, macOS X Client 10.0.3 ile HFS+ dosya sistemi kullanıldığında, URL içinde bazı karakterlerin büyük küçük durumuyla ilgili zafiyetler mevcuttur." |

**Bedeli gecikme:** ilk token 5.3 → 23.3 saniye.

#### TOP_K ile prompt kısaltma — denendi, işe yaramadı

Hipotez: süre büyük ölçüde *prefill*'den (prompt okuma) geliyorsa, `TOP_K`'yi düşürüp
prompt'u kısaltmak süreyi belirgin şekilde indirmeli. qwen3-4b'nin tekrar eğilimi zaten
düşük olduğu için `TOP_K=3`'ü gerektiren orijinal gerekçe (tekrar döngüsünü azaltmak) onun
için geçerli değildi. Ölçüldü ([`docs/model-comparison-topk2.md`](docs/model-comparison-topk2.md)):

| | TOP_K=3 | TOP_K=2 | Değişim |
|---|---|---|---|
| Ortalama prompt | 1868 kr | 1664 kr | −%11 |
| Ortalama süre | 33.0 sn | 31.7 sn | **−%4** |
| İlk token | 23.3 sn | 22.4 sn | **−%4** |
| distinct-3 | 0.955 | **1.000** | tekrar tamamen bitti |
| Ortalama cevap | 217 kr | 196 kr | |

**Prompt %11 kısaldı, süre yalnızca %4 düştü** — yani prefill'in büyük bir sabit bileşeni
var ve prompt uzunluğuyla doğrusal ölçeklenmiyor. `TOP_K=1` bile prompt'u ancak %27
kısaltır (1358 kr), dolayısıyla bu kaldıraç gecikmeyi çözmüyor.

Yine de bedava bir kazanç var: qwen3-4b `TOP_K=2` ile **hiç tekrar üretmiyor**
(distinct-3 = 1.000, en kötü 3-gram tekrarı 1) ve daha kısa cevap yazıyor. Yani qwen3-4b
tercih edilirse `TOP_K=2` ile kullanılmalı.

Sonuç: **qwen3-4b bu donanımda ~32 saniyedir ve ayarla düşmüyor.** Seçim gerçek bir
kalite/gecikme takası; ara yol yok.

#### Seçilen: `qwen3-4b` + `TOP_K=2`

Kalite tarafı seçildi. Gerekçe: bu bir siber güvenlik asistanı ve *"manipülasyon via
sosyal engeller"* gibi bir cevap, kullanıcının okuyup güvenemeyeceği bir çıktı — hızlı
olması işe yaramasını sağlamıyor. Streaming zaten beklemenin bir kısmını gizliyor.

Hızı tercih edersen tek satır yeter, kod değişikliği gerekmez:

```bash
MODEL_NAME=qwen2.5-1.5b   # .env içinde
TOP_K=3
```

`rag_core` düşünme modunu model ailesine bakarak otomatik yönetiyor
(`uses_thinking()` → `/no_think` + `<think>` bloğunun akıştan ayıklanması), yani
model değiştirmek yalnızca yapılandırma işi.

#### Qwen3 düşünme modu — ölçüm tuzağı

Qwen3 ailesi hibrit reasoning modeli ve varsayılan olarak `<think>` bloğu üretiyor.
Ölçüldü: varsayılan modda `qwen3-1.7b`, 400 token'lık bütçenin **tamamını** düşünmeye
harcayıp `</think>`'i hiç kapatmadı — 35.2 saniyede **sıfır karakter** cevap.

| Mod | Süre | Cevap uzunluğu |
|---|---|---|
| Varsayılan | 35.2 sn | **0 kr** (`</think>` kapanmıyor) |
| `/no_think` | 14.9 sn | 152 kr |

Bu bir kalite göstergesi değil mod uyumsuzluğu. Ölçmeden karşılaştırılsaydı Qwen3 ailesi
"tamamen bozuk" görünürdü — yanlış sebeple. Karşılaştırma betiği bu modellerde `/no_think`
kullanıyor. **Qwen3 üretime alınırsa aynı düzenleme `rag_core` içinde de yapılmalı.**

### Yanıt süresi

Test donanımı: Intel Core i7-12700H (14 çekirdek / 20 iş parçacığı), 15.7 GB RAM,
ayrık GPU yok (Intel Iris Xe tümleşik).

**Foundry Local kataloğundaki tüm modeller bu makinede `CPUExecutionProvider` olarak
listeleniyor** — `qwen2.5-1.5b` dahil hiçbir modelin GPU/NPU varyantı yok. Yani donanım
hızlandırma bir seçenek değil; süreyi kısaltmanın tek yolu daha az token üretmek, daha
kısa prompt vermek veya daha küçük bir model seçmek.

Ölçülen değerler, çalışan sunucu üzerinden, ısınmış durumda (`qwen3-4b`, `TOP_K=2`):

| Aşama | `qwen3-4b` (seçilen) | `qwen2.5-1.5b` (eski) |
|---|---|---|
| Model yükleme (ilk soru, bir kez) | ~30-60 sn | ~20-60 sn |
| Embedding + vektör arama | ~1.2 sn | < 1 sn |
| **İlk token (streaming ile)** | **~22 sn** | **~5 sn** |
| Tam cevap | **~32 sn** | ~9 sn |
| İçeriksiz sorgular | **0.0 sn** (embedding bile yok) | 0.0 sn |
| Eşiğin altındaki sorular | ~1 sn (LLM atlanır) | < 1 sn |

Süre neredeyse tamamen *prefill*'den (prompt okuma) geliyor, üretimden değil: qwen3-4b
ortalama 196 karakter yazıyor, yani 32 saniyenin 22'si daha ilk kelime çıkmadan geçiyor.
Prompt'u kısaltmak bunu çözmüyor (bkz. "TOP_K ile prompt kısaltma").

**Bu yüzden cevaplar streaming ile yazılıyor** ve arayüz beklerken geçen süreyi sayaçla
gösteriyor. Ayrıca `RepetitionGuard` akış sırasında çalıştığı için döngüye giren
cevaplarda kalan token'lar hiç beklenmez.

**En hızlı yol yine de cevap üretmemek.** Konu belirtmeyen sorgular embedding bile
hesaplanmadan anında reddediliyor; eşiğin altında kalanlarda LLM hiç çağrılmıyor. Yani
en yavaş yol yalnızca gerçekten cevaplanacak sorular için ödeniyor.

**Token toplama artık istemci tarafında.** Streamlit sürümünde bu bir sorundu: Streamlit
her güncellemede biriken metnin tamamını sunucuda yeniden render ediyordu, dolayısıyla
400 token = 400 websocket turu + 400 render, ve metin uzadıkça her render pahalılaşıyordu
— sonuç, cevabın "harf harf sürünmesi". Çözüm `rag_core.batch_stream()` idi: parçaları
80 karaktere veya 0.2 saniyeye kadar bekletip tek seferde gönderiyordu (ölçümde 120 parça
18 güncellemeye indi, **6.7 kat az render**).

FastAPI arayüzünde bu sarmalayıcıya gerek kalmadı. Sunucu token'ları geldiği gibi SSE ile
yolluyor; birleştirmeyi tarayıcı `requestAnimationFrame` ile yapıyor, yani ekran
tazeleme hızından daha sık çizim hiç denenmiyor. Ayrıca DOM'da yalnızca cevap düğümü
güncelleniyor, sayfanın tamamı değil. `batch_stream()` fonksiyonu `rag_core` içinde
duruyor (eski Streamlit arayüzü hâlâ kullanıyor) ama web yolunda çağrılmıyor.

**Proje planındaki hedef soru başına 1-3 saniyeydi ve karşılanmadı.** Bu donanımda
(CPU-only, ayrık GPU yok) hiçbir seçenekle ulaşılabilir değil: en hızlı denenen model
`qwen2.5-1.5b` bile ~5 saniyede ilk token veriyordu ve Türkçesi kullanılabilir değildi.
Katalogdaki daha küçük modeller (`qwen3-0.6b` 593 MB, `qwen2.5-0.5b` 822 MB) süreyi biraz
daha düşürebilir ama üretim kalitesi zaten en zayıf halka olduğu için ters yöne gider.

Hedefin karşılanmaması bilinçli bir tercihin sonucu: ölçüm, hız ekseninde kazanan modelin
kalite ekseninde kullanılamaz olduğunu gösterdi (bkz. "Model seçimi"). 32 saniyelik bir
doğru cevabın, 9 saniyelik bir anlaşılmaz cevaptan daha değerli olduğuna karar verildi.

## Testler

```bash
pytest                  # tümü (koşulu sağlanmayanlar atlanır)
pytest -m "not model"   # hızlı tur — model gerektirmeyen testler
pytest -m model         # yalnızca uçtan uca retrieval
```

Testler çalışma maliyetine göre işaretlenir. `@pytest.mark.db` dolu bir veritabanı,
`@pytest.mark.model` ise indirilmiş Foundry Local modelleri ister; koşul sağlanmıyorsa
test **atlanır, başarısız olmaz**. Böylece 2.3 GB'lık modeli indirmemiş biri de birim
testlerini çalıştırabilir.

| Dosya | Kapsam | Model gerekir mi |
|---|---|---|
| `tests/test_text.py` | İçerik kelimesi tespiti, zamir tespiti, sorgu genişletme, `RepetitionGuard`, akış toplama | Hayır |
| `tests/test_api.py` | HTTP sözleşmesi, hata kodları, dosya adı temizleme, çevrimdışı varlık denetimi | Hayır |
| `tests/test_retrieval.py` | Kapı kararları (17 sorguluk fonksiyonel tablo), takip soruları, filtreler, sözcüksel skor | Evet (kapı testleri) |

`tests/test_retrieval.py` içindeki tablo proje planının Faz 3 milestone'unu karşılıyor:
cevaplanabilir sorular, cevaplanamaz sorular ve uç durumlar (boş sorgu, konu belirtmeyen
sorgu) ayrı ayrı doğrulanıyor. Testler LLM'i **çağırmaz** — cevabın üretilip
üretilmeyeceğine `prepare_query()` retrieval aşamasında karar verdiği için kapıyı sınamak
12 saniyelik üretimi beklemeyi gerektirmiyor. Tüm set ~25 saniyede koşuyor.

Ölçüm betikleri testlerden ayrı durur; bunlar bir kararı *vermek* için çalıştırılır,
regresyonu yakalamak için değil:

| Betik | Ne yapar |
|---|---|
| `scripts/eval_retrieval.py` | Etiketli probe setinde aday sinyalleri (ham skor, z, içerik, marj) karşılaştırır |
| `scripts/eval_hybrid.py` | `beta` × `eşik` ızgarasını tarayıp en az hatalı konfigürasyonu bulur |
| `scripts/eval_models.py` | Farklı sohbet modellerini aynı RAG bağlamında karşılaştırır |

## Bilinen sınırlamalar

- **Arama O(N)**: hem vektörler hem sözcüksel indeks RAM'e alınıp her sorguda taranır.
  Mevcut ölçekte (76 chunk) milisaniyeler sürüyor, ama on binlerce chunk için gerçek bir
  vektör veritabanı ve ters indeks (inverted index) gerekir.
- **Sayısal sorgular desteklenmiyor**: "CVSS skoru 9 üzeri" gibi aralık sorguları
  çalışmaz. Filtreleme yalnızca kategorik (severity, kaynak) düzeyde.
- **Çapraz-dilli retrieval hâlâ zayıf**: sorular Türkçe, CVE metinleri İngilizce. Hibrit
  skor bunu *azalttı* ("Apache zafiyetleri neler?" artık geçiyor) ama bitirmedi: sözcüksel
  katkı yalnızca iki dilde aynı yazılan terimlerde çalışır. Tamamen Türkçe ifade edilmiş
  bir soru ("uzaktan kod çalıştırmaya izin veren açıklar") sözcüksel destek alamaz ve
  ölçümde 0.403 ile eşiğin altında kalıyor. Gerçek çözüm sorguyu İngilizceye çevirip
  aramak veya çok dilli bir reranker eklemek olurdu.
- **Durak sözcük listesi elle yazıldı**: içerik kapısı, kapsamlı olmayan bir Türkçe durak
  sözcük listesine dayanıyor. Listede olmayan bir dolgu kelimesi ("hadi bakalım") sorguyu
  içerikli gösterebilir; alan terimiyle çakışan bir kelime ise tersini yapabilir
  (`açıkla` / `açıklar` ayrımı bu yüzden testle korunuyor).
- **Yanıt süresi yüksek**: seçilen `qwen3-4b` ile ilk token ~22 sn, tam cevap ~32 sn.
  Dört model ölçüldü (bkz. "Model seçimi") ve kalite ekseninde kullanılabilir olan tek
  model buydu; hız ile kalite arasında ara nokta çıkmadı. Bu donanımda (CPU-only)
  düşürülemiyor — `MODEL_NAME=qwen2.5-1.5b` ile ~9 saniyeye inilir ama Türkçe kalitesi
  belirgin şekilde düşer.
- **Türkçe üretim kalitesi hâlâ mükemmel değil**: `qwen3-4b` tutarlı ve okunabilir yazıyor
  ama zaman zaman hatalı çeviri üretiyor ("sıfır boy (Off-by-one)") ve nadiren bir cümleyi
  yineliyor. Eski `qwen2.5-1.5b`'deki uydurma kelime sorunu ("manipülasyon via sosyal
  engeller", "kompomiş siteleri") bitti.
- **PDF metin katmanı gerekli**: taranmış (görsel) PDF'lerden metin çıkarılamaz; bu tür
  sayfalar sessizce atlanır. OCR yok.
- **CVE severity kaynağı**: severity, NVD'nin CVSS v3.1/3.0/2.0 metriklerinden ilk
  bulunana göre alınır; bazı eski kayıtlarda severity boş kalabilir.

## Proje yapısı

```
.
├── server.py                 # FastAPI sunucusu (HTTP + SSE akışı)
├── web/
│   ├── index.html            # Arayüz iskeleti
│   ├── style.css             # Tema ve düzen
│   └── app.js                # SSE tüketimi, sohbet durumu, filtreler
├── cli_app.py                # Terminal arayüzü (+ /skor tanılama komutu)
├── app.py                    # Eski Streamlit arayüzü (bırakıldı, bkz. aşağıda)
├── src/
│   ├── rag_core.py           # Retrieval + generation (arayüzden bağımsız)
│   └── chunking.py           # Metin çıkarma ve parçalama
├── scripts/
│   ├── download_models.py    # Foundry Local modellerini önden indirir
│   ├── fetch_nvd.py          # NVD API'sinden CVE çeker
│   ├── ingest_data.py        # CVE + PDF verilerini vektörleyip SQLite'a yazar
│   ├── eval_retrieval.py     # Kapı sinyallerini etiketli probe setinde karşılaştırır
│   ├── eval_hybrid.py        # Hibrit skorun beta/eşik ızgarasını tarar
│   └── eval_models.py        # Sohbet modellerini aynı bağlamda karşılaştırır
├── docs/
│   └── model-comparison.md   # eval_models.py çıktısı
├── tests/
│   ├── conftest.py           # db / model işaretleri ve atlama mantığı
│   ├── test_text.py          # Saf metin fonksiyonları
│   ├── test_retrieval.py     # Kapı kararlarının fonksiyonel tablosu
│   └── test_api.py           # HTTP sözleşmesi ve güvenlik
├── data/
│   ├── cve_sample.json       # fetch_nvd.py çıktısı (gitignore)
│   └── reports/              # CTI PDF'leri (gitignore)
├── knowledge_base.db         # SQLite vektör veritabanı (gitignore)
├── .env.example
└── requirements.txt
```

## Kaynaklar

- [Foundry Local nedir?](https://learn.microsoft.com/azure/ai-foundry/foundry-local/what-is-foundry-local)
- [Tutorial: Build a RAG application with Foundry Local](https://learn.microsoft.com/azure/ai-foundry/foundry-local/tutorials/chat-application-with-open-web-ui)
- [Building Your First Local RAG Application with Foundry Local](https://techcommunity.microsoft.com/blog/azuredevcommunityblog/building-your-first-local-rag-application-with-foundry-local/4501968)
- [NVD CVE API](https://nvd.nist.gov/developers/vulnerabilities)
