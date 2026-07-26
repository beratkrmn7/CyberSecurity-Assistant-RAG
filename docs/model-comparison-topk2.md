# Model karşılaştırması

Aynı RAG bağlamı üzerinde farklı sohbet modellerinin üretim kalitesi ve hızı.

- Üretilen: `scripts/eval_models.py`  
- Ayarlar: `MAX_TOKENS=400`, `TEMPERATURE=0.3`, `TOP_K=2`  
- Soru sayısı: 5  
- Ortalama prompt uzunluğu: 1664 karakter  
- Toplam süre: 2.9 dk

Prompt'lar tüm modellere **birebir aynı** gönderildi; retrieval bir kez yapıldı. Ölçülen tek değişken üretim.

> **Not:** Qwen3 ailesi hibrit reasoning modeli ve varsayılan olarak `<think>` bloğu üretiyor. Ölçüldü — varsayılan modda `qwen3-1.7b` 400 token'lık bütçenin tamamını düşünmeye harcayıp `</think>`'i hiç kapatmadı, yani 35 saniyede **sıfır karakter** cevap verdi. Adil karşılaştırma için bu modellerde `/no_think` işareti kullanıldı ve artakalan `<think>` blokları temizlendi. Üretime alınırsa aynı düzenlemenin `rag_core` içinde de yapılması gerekir.

## Özet

| Model | Yükleme | Ort. süre | Ort. ilk token | Ort. uzunluk | distinct-3 | En kötü tekrar | Kırpılan |
|---|---|---|---|---|---|---|---|
| `qwen3-4b` `/no_think` | 11 sn | 31.7 sn | 22.4 sn | 196 kr | 1.000 | 1 | 0/5 |

`distinct-3` = benzersiz 3-gram / toplam 3-gram. 1.0'a yakın = tekrar yok.
`Kırpılan` = `RepetitionGuard`'ın döngü tespit edip üretimi kestiği cevap sayısı.

## Cevaplar

> Türkçe kalitesine insan karar vermeli — otomatik ölçüt yok. Bozuk terim çevirisi, uydurma kelime ve anlam kaymasına bakın.

### 1. Lazarus grubu hangi teknikleri kullanıyor?

*Kaynaklar: `Lazarus-Threat-Report.pdf/chunk_12` (0.579), `Lazarus-Threat-Report.pdf/chunk_8` (0.551)*

**`qwen3-4b`** — 42.1 sn, 183 karakter

> Lazarus grubu, hedeflerine ulaşmak için çeşitli teknikler kullanır. Bu teknikler arasında zero-day açığı kullanımı, sosyal mühendislik, ve kötü amaçlı e-posta saldırıları sayılabilir.

### 2. Apache'yi etkileyen kritik zafiyetler neler?

*Kaynaklar: `nvd/CVE-2001-0766` (0.488)*

**`qwen3-4b`** — 31.1 sn, 261 karakter

> Apache, macOS X Client 10.0.3 ile HFS+ dosya sistemi kullanıyorsa, kritik bir zafiyetle etkilenebilir. Bu zafiyet, Apache filtrelerinin bazı karakterlerin büyük küçük durumuna göre filtrelenmesini engelleyerek, erişim kısıtlamalarını geçirmeyi mümkün kılabilir.

### 3. buffer overflow zafiyetleri neler?

*Kaynaklar: `nvd/CVE-2005-0102` (0.629), `nvd/CVE-2005-1141` (0.615)*

**`qwen3-4b`** — 31.7 sn, 199 karakter

> Buffer overflow zafiyetleri, bellek alanının aşırı boyutlu verilerle doldurulmasıyla meydana gelir. Bu tür zafiyetler, kötü niyetli kullanıcıların sistemde aratılarak çalıştırılmasına neden olabilir.

### 4. kimlik doğrulamayı atlatan güvenlik açıkları

*Kaynaklar: `nvd/CVE-2001-1496` (0.498), `nvd/CVE-2005-0102` (0.493)*

**`qwen3-4b`** — 28.9 sn, 183 karakter

> Verilen bağlamda yer alan güvenlik açıkları, özellikle kimlik doğrulamasını atlatmak için kullanılır. Bu tür açıklar, özellikle sıfır gün (Zero-Day) saldırıları için yararlı olabilir.

### 5. Apache zafiyetleri neler?

*Kaynaklar: `nvd/CVE-2001-0766` (0.462)*

**`qwen3-4b`** — 24.8 sn, 153 karakter

> Apache, macOS X Client 10.0.3 sürümünde HFS+ dosya sistemiyle birlikte çalışırken, bazı karakterlerin büyük küçük durumlarıyla ilgili bir zafiyet mevcut.
