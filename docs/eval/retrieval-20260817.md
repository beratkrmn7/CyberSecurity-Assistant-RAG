# Retrieval değerlendirmesi — 2026-08-17 (güncel korpus)

Bu koşum, README'deki değerlendirme bölümünün **tarihsel** olma sorununu
kapatıyor: önceki ölçümler (2026-07-27) bilgi tabanı NVD + birkaç PDF ile
76 chunk'ken alınmıştı. Aşağıdaki sayılar bugünkü kurulumun tamamına aittir.

| | |
|---|---|
| Bilgi tabanı | `knowledge_base.db`, **2.871 chunk** (nvd-cve 1.100 · mitre-attack 749 · report-pdf 622 · cisa-kev 400) |
| Sohbet modeli | `qwen3-4b` (bu ölçümde **kullanılmadı** — retrieval ölçümü LLM çağırmaz) |
| Embedding modeli | `qwen3-embedding-0.6b` (1024 boyut, CPU) |
| Ayarlar | `TOP_K=2`, `MIN_SCORE=0.42`, `HYBRID_BETA=0.30` — betikler bunları `src/rag_core.py`'den okur, kendileri tanımlamaz |
| Donanım | Intel Core i7-12700H, 15.7 GB RAM, GPU yok (CPUExecutionProvider) |

Tekrar üretmek için:

```bash
python scripts/eval_retrieval.py                                   # sinyal karşılaştırması
python scripts/eval_hybrid.py                                      # beta × eşik ızgarası
python scripts/eval_knowledge_retrieval.py --json docs/eval/knowledge-retrieval-<tarih>.json
```

---

## 1. Kabul ölçümü: kapı doğru kararı veriyor mu?

29 soruluk etiketli probe seti (`scripts/eval_retrieval.py` içindeki `PROBES`):
12 alakalı (cevaplanmalı), 7 alakasız-ama-anlamlı ve 10 içeriksiz (reddedilmeli).

**Uygulamanın gerçek kuralıyla — `içerik_kelimesi ≥ 1 VE kosinüs + 0.30 × sözcüksel ≥ 0.42` — sonuç hatasız:**

| Ölçüt | Sonuç |
|---|---|
| Cevaplanan (12 alakalı içinde) | **12 / 12** |
| Reddedilen (17 alakasız + içeriksiz içinde) | **17 / 17** |
| Kaçan (yanlış negatif) | **0** |
| Yanlış geçen (uydurma cevap riski) | **0** |

Bu, 2026-07-27 koşumundan **daha iyi**: o gün aynı konfigürasyon 2 meşru soruyu
kaçırıyordu ("Kritik seviyeli Windows zafiyetleri neler?" 0.362 ve "uzaktan kod
çalıştırmaya izin veren açıklar" 0.403). Korpus büyüdükçe ikisi de eşiği geçti.

## 2. Eşik hâlâ doğru yerde mi? (beta × eşik ızgarası)

`scripts/eval_hybrid.py` 6 beta × 8 eşik = 48 konfigürasyonu aynı probe setinde
tarıyor. Sıralama önce toplam hataya, sonra yanlış geçene bakıyor:

| beta | eşik | Geçen (12) | Reddedilen (17) | Kaçan | Yanlış geçen |
|---|---|---|---|---|---|
| **0.30** | **0.42** | **12** | **17** | **0** | **0** | ← mevcut varsayılan, birinci |
| 0.50 | 0.42 | 12 | 17 | 0 | 0 |
| 0.50 | 0.44 | 12 | 17 | 0 | 0 |
| 0.50 | 0.46 | 12 | 17 | 0 | 0 |
| 0.00 | 0.42 | 11 | 17 | 1 | 0 |
| 0.10 | 0.42 | 11 | 17 | 1 | 0 |

**Sonuç: hiçbir ayar değiştirilmedi.** Mevcut yapılandırma tarama sonucunda
birinci sırada; eşiği ya da beta'yı değiştirmek için ölçülmüş bir gerekçe yok.
`beta=0` satırı (saf semantik) hâlâ bir soru kaçırıyor, yani hibrit skorun
katkısı bu korpusta da sürüyor.

## 3. Kalıcı bulgular güncel korpusta da geçerli

**Saf kosinüs tek başına yetmiyor — üç grubun aralıkları hâlâ iç içe:**

| Grup | n | En düşük | En yüksek |
|---|---|---|---|
| Alakalı | 12 | 0.399 | 0.592 |
| Alakasız | 7 | 0.278 | 0.413 |
| İçeriksiz | 10 | 0.383 | **0.476** |

İçeriksiz grubun en yükseği (`test` → 0.476) alakalı grubun en düşüğünün
(`SOC nedir ve ne işe yarar?` → 0.399) **üstünde**. Yani hiçbir saf kosinüs
eşiği bu iki grubu ayırmıyor; ayrımı yapan şey içerik kelimesi kapısı.

**z-skoru hipotezi bu korpusta tamamen çöktü.** Eskiden gruplar z ekseninde
çakışıyordu; şimdi tüm sorguların z değeri ≥ 3.27, dolayısıyla `z ≥ 2.0` kuralı
**17 alakasız sorgunun hepsini** geçiriyor. Korpus büyüdükçe skor dağılımı
düzleşiyor ve tepe her sorguda dağılımdan ayrışıyor. Terk edilen hipotezin
terk edilmiş kalması gerektiği doğrulandı.

**Sözcüksel skor hâlâ tek yönlü bir kanıt:**

| Grup | En düşük | Ortalama | En yüksek |
|---|---|---|---|
| Alakalı | 0.000 | 0.170 | 0.351 |
| Alakasız | **0.000** | **0.000** | **0.000** |
| İçeriksiz | **0.000** | **0.000** | **0.000** |

2.871 chunk'ta da alakasız ve içeriksiz sorguların **hepsi tam sıfır**: sözcüksel
katkı yanlış alarm üretmiyor. 12 alakalı sorgunun 10'unda pozitif; sıfır kalan
ikisi tamamen Türkçe ifade edilmiş sorgular ("uzaktan kod çalıştırmaya izin veren
açıklar", "kimlik doğrulamayı atlatan güvenlik açıkları") — çapraz-dilli sınır
duruyor, ama artık ikisi de semantik skorla eşiği geçiyor.

## 4. Kaynak kategorisi ölçümü: 6/6

`scripts/eval_knowledge_retrieval.py` her sorunun **beklenen kaynak türüne**
düşmesini sınıyor; ham çıktı: [`knowledge-retrieval-20260817.json`](knowledge-retrieval-20260817.json).

| Soru | Beklenen kategori | Sonuç | En iyi iki skor |
|---|---|---|---|
| Apache'yi etkileyen kritik zafiyetler | nvd-cve / cisa-kev / report-pdf | GEÇTİ | 0.511 · 0.475 |
| Bilinen şekilde istismar edilen Windows zafiyetleri | cisa-kev / report-pdf / nvd-cve | GEÇTİ | 0.504 · 0.442 |
| Fidye yazılımı kampanyalarında kullanılan CVE'ler | **yalnızca** cisa-kev + `known_ransomware=true` | GEÇTİ | 0.761 · 0.760 |
| Lazarus Group hangi ATT&CK tekniklerini kullanıyor | mitre-attack / report-pdf + `G0032` | GEÇTİ | 0.826 · 0.811 |
| Belgelenmiş zero-day istismarı örnekleri | report-pdf / cisa-kev / nvd-cve | GEÇTİ | 0.600 · 0.581 |
| Tehdit aktörleri hangi phishing tekniklerini kullanıyor | mitre-attack / report-pdf | GEÇTİ | 0.556 · 0.492 |

**6/6**, 14.6 saniyede (modelin yüklenmesi dahil değil). Geçme koşulu
uygulamanın gerçekten kullandığı küme üzerinden değerlendiriliyor: ilk `TOP_K=2`
sonuç ve `MIN_SCORE=0.42`.

Fidye yazılımı sorusu özellikle anlamlı: yalnızca CISA KEV kayıtlarında bulunan
`known_ransomware` işaretini arıyor, yani "doğru kategoriden geldi" demek yetmiyor.

## 5. Bu ölçümün kapsamadığı şeyler

- **Cevap kalitesi ölçülmedi.** Bu koşumların hiçbiri sohbet modelini çağırmıyor;
  ölçülen şey retrieval kapısı. Üretim kalitesi için `docs/model-comparison.md`.
- **Probe seti küçük ve elle etiketli** (29 soru). Bir güven aralığı değil, bir
  regresyon ölçütü: eşik ya da korpus değiştiğinde neyin bozulduğunu gösterir.
- **Sorular Türkçe, korpus ağırlıklı İngilizce.** Tamamen Türkçe ifade edilmiş
  sorgular sözcüksel destek alamıyor (bkz. §3).
- **Retrieval süresi bu koşumda ayrıca ölçülmedi**; uçtan uca gecikme için
  `python scripts/benchmark_latency.py` ve `docs/benchmarks/`.
