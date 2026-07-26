# Model karşılaştırması

Aynı RAG bağlamı üzerinde farklı sohbet modellerinin üretim kalitesi ve hızı.

- Üretilen: `scripts/eval_models.py`  
- Ayarlar: `MAX_TOKENS=400`, `TEMPERATURE=0.3`, `TOP_K=3`  
- Soru sayısı: 5  
- Toplam süre: 9.0 dk

Prompt'lar tüm modellere **birebir aynı** gönderildi; retrieval bir kez yapıldı. Ölçülen tek değişken üretim.

> **Not:** Qwen3 ailesi hibrit reasoning modeli ve varsayılan olarak `<think>` bloğu üretiyor. Ölçüldü — varsayılan modda `qwen3-1.7b` 400 token'lık bütçenin tamamını düşünmeye harcayıp `</think>`'i hiç kapatmadı, yani 35 saniyede **sıfır karakter** cevap verdi. Adil karşılaştırma için bu modellerde `/no_think` işareti kullanıldı ve artakalan `<think>` blokları temizlendi. Üretime alınırsa aynı düzenlemenin `rag_core` içinde de yapılması gerekir.

## Özet

| Model | Yükleme | Ort. süre | Ort. ilk token | Ort. uzunluk | distinct-3 | En kötü tekrar | Kırpılan |
|---|---|---|---|---|---|---|---|
| `qwen2.5-1.5b` (mevcut) | 8 sn | 8.9 sn | 5.3 sn | 379 kr | 0.959 | 5 | 1/5 |
| `qwen3-1.7b` `/no_think` | 7 sn | 16.0 sn | 8.5 sn | 365 kr | 0.735 | 5 | 1/5 |
| `phi-3.5-mini` | 13 sn | 39.3 sn | 19.9 sn | 523 kr | 0.852 | 5 | 1/5 |
| `qwen3-4b` `/no_think` | 16 sn | 33.0 sn | 23.3 sn | 217 kr | 0.955 | 2 | 0/5 |

`distinct-3` = benzersiz 3-gram / toplam 3-gram. 1.0'a yakın = tekrar yok.
`Kırpılan` = `RepetitionGuard`'ın döngü tespit edip üretimi kestiği cevap sayısı.

## Cevaplar

> Türkçe kalitesine insan karar vermeli — otomatik ölçüt yok. Bozuk terim çevirisi, uydurma kelime ve anlam kaymasına bakın.

### 1. Lazarus grubu hangi teknikleri kullanıyor?

*Kaynaklar: `Lazarus-Threat-Report.pdf/chunk_12` (0.579), `Lazarus-Threat-Report.pdf/chunk_8` (0.551), `Lazarus-Threat-Report.pdf/chunk_15` (0.544)*

**`qwen2.5-1.5b`** — 9.3 sn, 270 karakter

> Lazarus grubu temel olarak XSS, manipülasyon via sosyal engeller ve phishing gibi teknikleri kullanır. Bu teknikler, web tarzında veya web tarzında çalıştırılan yazılımlara yönelik yollar sunar. Ayrıca, kompomiş siteleri kullanarak non-exploitation türleri de elde eder.

**`qwen3-1.7b`** — 13.9 sn, 137 karakter

> Lazarus grubu, web tarayıcıları ve sitesi üzerinden, **cross-site scripting (XSS)** ve **social engineering** gibi teknikleri kullanıyor.

**`phi-3.5-mini`** — 40.6 sn, 377 karakter

> Lazarus grubu, zararlı bağlantılar için web surreyyle ve uzaktan erişilebilirlikle kullanılan malwar teknikleri kullanır. Ayrıca, hiçbir yeri esenlikle uygulayan geçit köşemi teknikleri kullanır, bu da uzaktan erişilebilirlik için kullanılan yerel web sitelerini ele geçirer. Bu teknikler, erişilebilirliği korumak için uygulanan cihaz erişilebilirlik kartını bulma yöntemidir.

**`qwen3-4b`** — 55.0 sn, 226 karakter

> Lazarus grubu, hedef sistemlere erişmek amacıyla **Zero-Day açığı** ve **sosyal mühendislik** tekniklerini kullanır. Grup, ayrıca **sitenin kötüye dönüşümü** ve **uygulama erişim token'ı elde etme** gibi teknikleri de uygular.

### 2. Apache'yi etkileyen kritik zafiyetler neler?

*Kaynaklar: `nvd/CVE-2001-0766` (0.488)*

**`qwen2.5-1.5b`** — 5.9 sn, 303 karakter

> Apache'nin MacOS X client sürümünde HFS+ sisteminden kaynaklı bir zafiyet var. Bu zafiyet, adresleri, hangi karakterlerin case match edilmez şekilde bir URL içermesi durumunda, tamamen anonim olarak erişilebilir. Zafiyetin seviyesi CRITICAL ve bu zafiyet, MacOS X üzerindeki Apache ile ilişkilendirildi.

**`qwen3-1.7b`** — 12.7 sn, 318 karakter

> Apache'yi etkileyen kritik zafiyetler, özellikle **CVE-2001-0766** kapsamında, **Apache HTTP Server**'in **hfs+** dosya sistemi ile ilgili **URL'lerin** **kullanımında** **hatalar** mevcuttur. Bu zafiyet, **Apache HTTP Server**'in **hfs+** dosya sistemi ile ilgili **URL'lerin** **kullanımında** **hatalar** mevcuttur.

**`phi-3.5-mini`** — 24.8 sn, 306 karakter

> Apache'nin etkileyen kritik zararlı yönetimi, HFS+ sistemdeki erişilebilirlik kontrollü URL'lerde karakter sayısının bağlı düz metin durumuna uyduğu nedenle ele geçirilmesi gerekmektedir. Bu, erişilebilirliği zaten sistemdeki ayarlanan erişilebilirlik kontrollü ile aynısından daha fazla zararlılık sağlar.

**`qwen3-4b`** — 31.2 sn, 264 karakter

> Apache, macOS X Client 10.0.3 ile HFS+ dosya sistemi kullanıyorsa, kritik bir zafiyetle etkilenebilir. Bu zafiyet, Apache filtrelerinin bazı karakterlerin büyük küçük durumunu doğru şekilde karşılaymadığını kullanarak erişim kısıtlamalarını geçirmesine izin verir.

### 3. buffer overflow zafiyetleri neler?

*Kaynaklar: `nvd/CVE-2005-0102` (0.629), `nvd/CVE-2005-1141` (0.615), `nvd/CVE-2001-0248` (0.612)*

**`qwen2.5-1.5b`** — 9.0 sn, 400 karakter

> Buffer overflow zafiyeti, belirli bir alanın tamamen dolu veya eksili hale getirdiği durumda, bu alanın tamamen boşaltılışından sonra eklenmesi veya silinmesi sonucu oluşan bir zafiyet türüdür. Bu zafiyetler genellikle kodunuzun çalıştırılmasını engeller, ancak zafiyetlerin tamamen tam olmasına rağmen, bu zafiyetlerin tamamen tam olup olmadığını kontrol ederek kodların çalıştırılması mümkün kılar.

**`qwen3-1.7b`** — 14.8 sn, 313 karakter

> Buffer overflow zafiyetleri, özellikle sistemlerde ve kendi içine giren uygulamalar içinde, **sistem kaynaklarını ele geçirmek, kendi içine giren uygulamalar içindeki kritik noktaları ele geçirmek, ve **kullanıcıların kendi içine giren uygulamalar içindeki kritik noktaları ele geçirmek** gibi zafiyetleri içerir.

**`phi-3.5-mini`** — 49.6 sn, 837 karakter · **kırpıldı**

> Zafiyetler, yönetileştikçe yönetileştikçe yalnızlık zedelerini ele geçirme yeteneği nedeniyle zararlı uygulamaları çalıştırmadan korur, bu da buffer overflow zedelerini sınırlayabilir.
> 
> Cevabını yazdığımızda:
> 
> Ekran yöneticileri ve sistem, yönetileştikçe yönetileştikçe buffer overflow zedelerini ele geçirme yeteneği azaltarak zararlı uygulamaların çalışmasını engeller.
> 
> Malware veya zararlı uygulamalar, yönetileştikçe yönetileştikçe yalnızlık zedelerini ele geçirme yeteneği azaltarak, buffer overflow zedelerini sınırlayabilir.
> 
> PNM göreve uygulamaların yönetileştikçe yönetileştikçe yalnızlık zedelerini ele geçirme yeteneği azaltarak, buffer overflow zedelerini sınırlayabilir.
> 
> HPUX FTP serveri, yönetileştikçe yönetileştikçe yalnızlık zedelerini ele geçirme yet
> 
> _(Cevap, model kendini tekrar etmeye başladığı için kısaltıldı.)_

**`qwen3-4b`** — 26.3 sn, 261 karakter

> Buffer overflow zafiyetleri, programın bellek alanını yanlış şekilde yönetmesiyle oluşur. Bu tür zafiyetler, programın bellek alanına daha fazla veri yerleştirmesine neden olabilir. Bu da, programın bellek alanına daha fazla veri yerleştirmesine neden olabilir.

### 4. kimlik doğrulamayı atlatan güvenlik açıkları

*Kaynaklar: `nvd/CVE-2001-1496` (0.498), `nvd/CVE-2005-0102` (0.493), `nvd/CVE-2001-1125` (0.485)*

**`qwen2.5-1.5b`** — 10.4 sn, 573 karakter · **kırpıldı**

> Acme Labs'ta thttpd 1.95 ile 2.20 sürümü arasındaki kaynak dosyasına erişimi kısıtlayan bir güvenlik açıklaması bulunmaktadır. Bu açıklama, off-by-one bugunun dahilindedir ve bu da sistem üzerinde çalışan tüm kullanıcıların güvenliğini azaltabilir. Ayrıca, bir sonraki güvenlik açıklamasında, Evolution'de kullanılan camel-lock-helper kodunu çalmadan, uzun bir değer alarak bir sonucu vermesi yoluyla, bir sonucu vermesi yoluyla, bir sonucu vermesi yoluyla, bir sonucu vermesi yoluyla, bir sonucu vermesi y
> 
> _(Cevap, model kendini tekrar etmeye başladığı için kısaltıldı.)_

**`qwen3-1.7b`** — 24.9 sn, 845 karakter · **kırpıldı**

> Kimlik doğrulamasını atlatan güvenlik açıkları, verilen bağlam belgelerine dayanarak, aşağıdaki gibi özetlenebilir:
> 
> 1. **CVE-2001-1496** ve **CVE-2001-1125** gibi güvenlik açıklarında, kimlik doğrulamasını atlatan güvenlik açıkları, verilen bağlam belgelerine dayanarak, aşağıdaki gibi özetlenebilir:
> 
> - **CVE-2001-1496** ve **CVE-2001-1125** gibi güvenlik açıklarında, kimlik doğrulamasını atlatan güvenlik açıkları, verilen bağlam belgelerine dayanarak, aşağıdaki gibi özetlenebilir:
> 
> - **CVE-2001-1496** ve **CVE-2001-1125** gibi güvenlik açıklarında, kimlik doğrulamasını atlatan güvenlik açıkları, verilen bağlam belgelerine dayanarak, aşağıdaki gibi özetlenebilir:
> 
> - **CVE-2001-1496** ve **CVE-2001-1125** gibi güvenlik açıklarında, kimlik doğrulamasını atlatan güvenlik
> 
> _(Cevap, model kendini tekrar etmeye başladığı için kısaltıldı.)_

**`phi-3.5-mini`** — 58.5 sn, 823 karakter

> Acme Labs thttpd süredir 1.95'den 2.20'e kadar, Basic Authentication sistemde off-by-one bir alan yarıskoruyu zararlı bir çözünme ile ele geçirilir, bu da deneyimi sağlayabilir ve uzak istemci veya pozitif kararlı bir POP3 sunucuyu, belirli bir süreç ile zararlı kodları uygulayabilir.
> 
> Evolution 2.0.2 ve düşük sürümler için camel-lock-helper, integer yarıskorunu zararlı bir çözüme yönlendirerek, uzak istemci veya pozitif kararlı bir sunucuyu, belirli bir süreç ile harici kodları uygulayabilir.
> 
> Symantec LiveUpdate 1.6'ünün başlangıçta, update.symantec.com sitesinden gelen dosyaların güvenli olup olmadığını kontrol etmek için kriptografik sürüm değildir, bu da uzak istemci veya pozitif kararlı bir sunucuyu, DNS yövesi zararlı kodları uygulayabilir.
> 
> Tüm bu zararlılıklar, kimlik doğrulama sistemlerini atlatabilir.

**`qwen3-4b`** — 24.6 sn, 184 karakter

> Siber güvenliği açısından, kimlik doğrulamayı atlatan güvenlik açıkları, genellikle sıfır gün (Zero-Day) veya sıfır boy (Off-by-one) gibi özel türden güvenlik açıklarına işaret edilir.

### 5. Apache zafiyetleri neler?

*Kaynaklar: `nvd/CVE-2001-0766` (0.462)*

**`qwen2.5-1.5b`** — 9.9 sn, 349 karakter

> Apache'nin MacOS X üzerinde çalıştırıldığında, HFS+ sisteminden kaynaklı dosyaların adları veya içeriği ile ilgili zafiyetler, özellikle büyük harflerle yazılmış veya küçük harflerle yazılmış dosya adlarına göre kısıtlamasına erişimi engellebilir. Bu zafiyetler, HTTP adreslerinin bazı karakterlerinin hatalı biçimindeki durumunu ortaya çıkarabilir.

**`qwen3-1.7b`** — 13.7 sn, 213 karakter

> Apache zafiyetleri, sistemdeki erişim kontrolüne zarar verir. Bu zafiyet, kullanıcıların belirli URL'lerine erişimini artırır. Bu nedenle, Apache sistemlerinde bu zafiyet, sistemdeki erişim kontrolüne zarar verir.

**`phi-3.5-mini`** — 23.2 sn, 273 karakter

> Apache zafiyetleri, belirli karakterler arasında hata ayırarak, belirli URL'leriyle zaten MacOS X clienta ele geçirilir.
> 
> Kısa bir döküm: Apache zafiyetleri, belirli karakterler arasında hata ayırarak, belirli URL'leriyle zaten MacOS X clienta zararlı olarak ele geçirilir.

**`qwen3-4b`** — 27.7 sn, 150 karakter

> Apache, macOS X Client 10.0.3 ile HFS+ dosya sistemi kullanıldığında, URL içinde bazı karakterlerin büyük küçük durumuyla ilgili zafiyetler mevcuttur.
