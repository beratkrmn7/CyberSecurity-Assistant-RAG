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
Kullanıcı  ──►  app.py / cli_app.py        (arayüz katmanı)
                      │
                      ▼
                src/rag_core.py            (pipeline: retrieval + generation)
                   │        │
        ┌──────────┘        └──────────┐
        ▼                              ▼
  knowledge_base.db              Foundry Local
  (SQLite: chunk + vektör)       (embedding + chat modeli, on-device)
```

`src/rag_core.py` arayüzden tamamen bağımsızdır — Streamlit import etmez. Aynı pipeline
hem web arayüzü hem terminal tarafından kullanılır.

## Kullanılan teknolojiler

| Bileşen | Teknoloji |
|---|---|
| On-device LLM runtime | Microsoft Foundry Local SDK |
| Chat modeli | `qwen2.5-1.5b-instruct-generic-cpu` (1822 MB, ONNX, CPU) |
| Embedding modeli | `qwen3-embedding-0.6b-generic-cpu` (495 MB, ONNX, CPU, 1024 boyut) |
| Vektör deposu | SQLite (embedding'ler JSON string olarak) |
| Benzerlik hesabı | NumPy (normalize edilmiş vektörlerde iç çarpım) |
| Web arayüzü | Streamlit |
| PDF metin çıkarma | PyPDF2 |

LangChain veya ChromaDB kullanılmadı; retrieval katmanı doğrudan Foundry Local SDK ve
SQLite üzerine yazıldı.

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
streamlit run app.py     # web arayüzü
python cli_app.py        # terminal
```

## Nasıl çalışıyor

1. **Ingestion** — PDF'ler cümle bütünlüğü korunarak ~150 kelimelik, 30 kelime örtüşmeli
   parçalara bölünür (`src/chunking.py`). Her parça embedding'e çevrilip SQLite'a yazılır.
2. **Retrieval** — Soru embed edilir. Tüm vektörler başlangıçta RAM'e alınıp normalize
   edildiği için benzerlik tek bir matris çarpımına indirgenir. En iyi `TOP_K` parça alınır.
3. **Eşik** — `MIN_SCORE` altındaki parçalar atılır. Hiçbiri geçemezse LLM **hiç
   çağrılmaz**, "bilgi bulunamadı" cevabı döner.
4. **Generation** — Seçilen parçalar kaynak etiketleriyle prompt'a eklenir; system prompt
   modele yalnızca bağlamı kullanmasını ve bilmediğinde bunu söylemesini talimatlar.
5. **Kaynak gösterimi** — Her cevabın altında kullanılan kaynak, chunk id, severity ve
   benzerlik skoru listelenir.

### Sohbet belleği

Takip soruları ("bu teknikleri açıkla") için arama sorgusu, önceki **kullanıcı sorusunun**
ilk 40 kelimesiyle zenginleştirilir. Önceki *asistan cevabını* eklemek konuyu taşır ama
600 token'a kadar uzayabildiği için sorgu vektörünü seyreltip retrieval'i bozuyordu.

### Metadata filtreleri

Saf semantik arama "severity'si CRITICAL olanlar" gibi kategorik kısıtları uygulayamaz.
Kenar çubuğundaki **Severity** ve **Kaynak** filtreleri, benzerlik hesabından önce aday
kümesini daraltır.

## Değerlendirme

### Benzerlik eşiği kalibrasyonu

`MIN_SCORE` tahminle değil ölçümle seçildi. 14 soruluk probe seti (7 alakalı, 7 alakasız),
mevcut 76 chunk'lık veritabanına karşı:

| Grup | En düşük | En yüksek | Ortalama |
|---|---|---|---|
| Alakalı sorular | 0.406 | 0.604 | 0.516 |
| Alakasız sorular | 0.209 | 0.414 | 0.318 |

| Eşik | Geçen alakalı | Reddedilen alakasız |
|---|---|---|
| 0.38 | 7/7 | 5/7 |
| **0.40** | **7/7** | **6/7** |
| 0.42 | 6/7 | 7/7 |

Dağılımlar hafifçe çakışıyor, yani kusursuz bir eşik yok. **0.40** recall'ı öncelemek için
seçildi: gerçek bir soruyu reddetmek, zayıf bağlamla cevap vermekten daha rahatsız edici
ve system prompt ikinci savunma hattı olarak duruyor.

**Eşik kaba bir filtredir, kesin bir sınıflandırıcı değil.** Kısa ve belirsiz sorgular
daha az spesifik bir vektör ürettiği için her şeye daha yakın çıkar. Ölçülen örnek:

| Sorgu | En yüksek skor | Sonuç |
|---|---|---|
| "mercimek çorbası tarifi nasıl yapılır" | 0.341 | eşiğin altında, reddedilir |
| "mercimek çorbası tarifi" | 0.427 | eşiği **geçer** |

Bu yüzden eşik tek savunma hattı değil: geçen ama alakasız bağlamlarda system prompt'un
"bilgi bağlamda yoksa uydurma" talimatı ikinci hat olarak çalışır. Daha sağlam bir çözüm
sorgu uzunluğuna göre normalize etmek veya bir reranker eklemek olurdu; mevcut ölçekte
yapılmadı.

Veritabanı değiştiğinde yeniden kalibre etmek için:

```
python cli_app.py
Soru: /skor Lazarus grubu hangi teknikleri kullanıyor?
```

Bu komut LLM'i çağırmadan skorları ve hangi parçaların eşiği geçtiğini gösterir.

### Tekrar (repetition) sorunu

Model, İngilizce bağlamdan Türkçe cevap üretirken zaman zaman aynı cümleyi token limiti
dolana kadar tekrarlıyordu. Üç soru üzerinde ölçüm (döngü ölçütü: bir 3-gram'ın 5 veya
daha fazla kez tekrarlanması):

| Konfigürasyon | Felaket döngü | distinct-3 | En kötü tekrar |
|---|---|---|---|
| `MAX_TOKENS=600`, `TOP_K=2` (eski) | 3/3 | 0.668 | 10 |
| `MAX_TOKENS=400`, `TOP_K=3` (yeni) | 1/3 | 0.690 | 7 |

Daha fazla bağlam + daha az üretim payı döngü sıklığını düşürdü ama **bitirmedi**.
`frequency_penalty` / `presence_penalty` denendi ve tutarlı bir kazanç vermedi (0.6/0.3
bir örnekte durumu belirgin şekilde kötüleştirdi), bu yüzden varsayılan olarak kapalı —
`.env` üzerinden açılabilir.

Kalan vakalar için `trim_repetition()` bir güvenlik ağı olarak çalışıyor: her cümlenin
ilk 6 kelimesi imza olarak alınır, aynı imza ikinci kez göründüğünde cevap orada
bitirilir ve kısaltıldığı belirtilir. Bu, kök nedeni değil kullanıcıya ulaşan semptomu
çözer; kök çözüm daha büyük bir model.

### Yanıt süresi

Ölçümler bu makinede (CPU, GPU yok) yapıldı:

| Aşama | Süre |
|---|---|
| Model yükleme (ilk soru, bir kez) | ~60-120 sn |
| Embedding + vektör arama | < 1 sn |
| Cevap üretimi (`MAX_TOKENS=400`) | ~10-30 sn |
| Eşiğin altındaki sorular | < 1 sn (LLM atlanır) |

Proje planındaki hedef soru başına 1-3 saniyeydi; CPU üzerinde 1.5B parametreli bir
modelle bu hedefe ulaşılamıyor. Süreyi kısaltan seçenekler: `MAX_TOKENS` düşürmek,
`TOP_K` azaltmak, daha küçük bir model kullanmak veya GPU/NPU varyantına geçmek.

## Bilinen sınırlamalar

- **Vektör arama O(N)**: tüm vektörler RAM'e alınıp her sorguda taranır. Mevcut ölçekte
  (76 chunk) milisaniyeler sürüyor, ama on binlerce chunk için gerçek bir vektör
  veritabanı (veya bir SQLite vektör eklentisi) gerekir.
- **Sayısal sorgular desteklenmiyor**: "CVSS skoru 9 üzeri" gibi aralık sorguları
  çalışmaz. Filtreleme yalnızca kategorik (severity, kaynak) düzeyde.
- **Eşik kısa sorgularda zayıf**: alakasız ama kısa bir sorgu `MIN_SCORE`'u geçebilir
  (bkz. Değerlendirme). Bu durumda doğru davranış system prompt'a kalıyor.
- **Türkçe üretim kalitesi**: 1.5B parametreli model İngilizce kaynaklardan Türkçe cevap
  üretirken bozuk terim çevirileri üretiyor ve kendini tekrar etme eğiliminde. Parametre
  ayarı sıklığı azalttı, `trim_repetition()` semptomu kesiyor, ama kök neden model
  kapasitesi — daha büyük bir model (örn. Phi-3.5 Mini) belirgin iyileşme sağlar.
- **PDF metin katmanı gerekli**: taranmış (görsel) PDF'lerden metin çıkarılamaz; bu tür
  sayfalar sessizce atlanır. OCR yok.
- **CVE severity kaynağı**: severity, NVD'nin CVSS v3.1/3.0/2.0 metriklerinden ilk
  bulunana göre alınır; bazı eski kayıtlarda severity boş kalabilir.

## Proje yapısı

```
.
├── app.py                    # Streamlit web arayüzü
├── cli_app.py                # Terminal arayüzü (+ /skor tanılama komutu)
├── src/
│   ├── rag_core.py           # Retrieval + generation (arayüzden bağımsız)
│   └── chunking.py           # Metin çıkarma ve parçalama
├── scripts/
│   ├── download_models.py    # Foundry Local modellerini önden indirir
│   ├── fetch_nvd.py          # NVD API'sinden CVE çeker
│   └── ingest_data.py        # CVE + PDF verilerini vektörleyip SQLite'a yazar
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
