"""Arayüz iskeletinin sözleşmesi: hangi denetimlerin var **ve yok** olduğu.

Neden ayrı bir dosya: `test_api.py` HTTP sözleşmesini, `test_web.py` gönderilen
sohbet geçmişini sınıyor. Burada sınanan şey **arayüzün kendisi**.

Bu sürümde arayüz sadeleştirildi: kenar çubuğu, filtre denetimleri, tanılama ve
yalnızca-retrieval anahtarları, üç seçenekli tema denetimi ve teknik satırlar
(eşik / top-k / pid / süre) görünür arayüzden kaldırıldı. Bu yüzden testlerin
bir kısmı **yokluğu** doğruluyor: kaldırılan bir denetimin sessizce geri
sızmasını yakalamak için. Sunucu yeteneklerinin durduğu ayrıca sınanıyor —
sadeleştirme bir API kaybı olmamalı.

HTML alt dizi aramakla değil `html.parser` ile çözümleniyor: `id="diagMode"`
aramak, öğe bir yorum satırında geçse de ya da nitelik sırası değişse de yanlış
cevap verirdi. Burada gerçekten ayrıştırılmış bir ağaç üzerinde öğe aranıyor.
"""

import re
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from server import app

client = TestClient(app)

ROOT = Path(__file__).resolve().parent.parent
APP_JS = ROOT / "web" / "app.js"
STYLE = ROOT / "web" / "style.css"


class _Collector(HTMLParser):
    """Sayfadaki öğeleri id ve etikete göre toplar."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.by_id: dict[str, tuple[str, dict[str, str]]] = {}
        self.tags: list[str] = []

    def handle_starttag(self, tag, attrs):
        attributes = {k: (v or "") for k, v in attrs}
        self.tags.append(tag)
        if "id" in attributes:
            self.by_id[attributes["id"]] = (tag, attributes)


@pytest.fixture(scope="module")
def page() -> _Collector:
    response = client.get("/")
    assert response.status_code == 200
    parser = _Collector()
    parser.feed(response.text)
    return parser


@pytest.fixture(scope="module")
def app_js() -> str:
    return APP_JS.read_text(encoding="utf-8")


def _strip_js_comments(source: str) -> str:
    """Yorumları atar; geriye yalnızca çalışan kod kalır.

    "Şu değer artık çizilmiyor" iddiası kaynak metninde aranırsa, kaldırma
    kararını *anlatan* yorum satırı testi düşürür. Bu yüzden yokluk testleri
    yorumsuz kaynağa bakıyor.

    Basit bir tarayıcı yeterli: `web/app.js` içinde `//` ya da `/*` dizisi
    taşıyan bir dize veya düzenli ifade yok (harici URL yasak, bkz.
    `test_yeniden_tasarim_harici_kaynak_getirmiyor`).
    """
    without_blocks = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return re.sub(r"//[^\n]*", "", without_blocks)


@pytest.fixture(scope="module")
def app_js_code(app_js) -> str:
    return _strip_js_comments(app_js)


@pytest.fixture(scope="module")
def css() -> str:
    return STYLE.read_text(encoding="utf-8")


# ── Sayfa ve statik varlıklar ────────────────────────────────────

def test_ana_sayfa_yukleniyor():
    response = client.get("/")
    assert response.status_code == 200
    assert "<title>" in response.text


@pytest.mark.parametrize("path", ["/static/style.css", "/static/app.js"])
def test_statik_dosyalar_erisilebilir(path):
    assert client.get(path).status_code == 200


# ── Kaldırılan denetimler ────────────────────────────────────────

@pytest.mark.parametrize(
    "element_id",
    [
        # Kenar çubuğu ve mobil çekmece
        "sidebar", "menuBtn", "closeSidebarBtn", "scrim",
        # Filtreler
        "severityChips", "severityNote", "clearFilters",
        "sourceToggle", "sourcePanel", "sourceSummary", "sourceChips",
        "selectAllSources", "clearSources",
        # Geliştirici denetimleri
        "scoreMode", "diagMode", "themeSwitch", "showExamples", "modelInfo",
    ],
)
def test_kaldirilan_denetim_sayfada_yok(page, element_id):
    assert element_id not in page.by_id, f"{element_id} arayüze geri sızmış"


def test_kenar_cubugu_ogesi_yok(page):
    assert "aside" not in page.tags, "kenar çubuğu tümüyle kaldırılmalıydı"


def test_segmentli_tema_denetimi_yok():
    """Görünür "sistem" seçeneği kalmadı; tek düğme açık/koyu arasında geçiyor."""
    html = client.get("/").text
    assert "data-theme-value" not in html
    assert 'value="system"' not in html


def test_tanilama_tercihi_artik_saklanmiyor(app_js_code):
    assert "ui.diagnostics" not in app_js_code
    assert "diagMode" not in app_js_code


def test_yalnizca_retrieval_anahtari_arayuzden_kalkti(app_js_code):
    """Uç nokta duruyor (bkz. API testleri) ama arayüzde denetimi yok."""
    assert "scoreMode" not in app_js_code
    assert "runScoreProbe" not in app_js_code


def test_teknik_satirlar_arayuzde_cizilmiyor(app_js_code):
    """Eşik, top-k, pid, süre ölçümleri ve model adları artık gösterilmiyor."""
    for kalip in ("top-k", "eşik", "process_id", "metricsEl", "paint_ms",
                  "chat_model", "embed_model"):
        assert kalip not in app_js_code, f"kaldırılan gösterim geri gelmiş: {kalip}"


def test_kaldirilan_stiller_temizlendi(css):
    """Ölü CSS bırakılmadı: kaldırılan bileşenlerin kuralları da gitti."""
    for secici in (".sidebar", ".segmented", ".switch-track", ".chip",
                   ".src-option", ".disclosure", ".scrim", ".example-pop",
                   ".metrics", ".score-mark", ".side-foot"):
        assert secici + " " not in css and secici + " {" not in css, (
            f"{secici} stili hâlâ duruyor"
        )


# ── Tema: tek düğme, iki durum ───────────────────────────────────

def test_tek_tema_dugmesi_var(page):
    tag, attrs = page.by_id["themeQuick"]
    assert tag == "button"
    assert attrs.get("aria-label"), "tema düğmesinin erişilebilir adı olmalı"


def test_tema_dugmesi_gunes_ve_ay_ikonu_tasiyor():
    html = client.get("/").text
    assert "ico-sun" in html
    assert "ico-moon" in html


def test_tema_dugmesi_dogrudan_iki_tema_arasinda_geciyor(app_js):
    assert 'applyTheme(state.theme === "dark" ? "light" : "dark")' in app_js


def test_kok_ogede_tema_niteligi_var():
    """CSS'in tamamı `[data-theme]` üzerinden besleniyor."""
    assert "data-theme=" in client.get("/").text


def test_her_iki_tema_da_css_te_tanimli(css):
    assert '[data-theme="light"]' in css
    assert '[data-theme="dark"]' in css


@pytest.mark.parametrize(
    "variable",
    ["--bg-page", "--bg-header", "--bg-surface", "--bg-elevated", "--text-primary",
     "--text-secondary", "--border", "--accent", "--accent-hover", "--success",
     "--warning", "--danger", "--shadow"],
)
def test_anlamsal_tema_degiskeni_iki_temada_da_var(css, variable):
    """Değişken yalnızca bir temada tanımlıysa diğerinde o öğe bozuk görünür."""
    light = css.split('[data-theme="light"]', 1)[1].split("}", 1)[0]
    dark = css.split('[data-theme="dark"]', 1)[1].split("}", 1)[0]
    assert f"{variable}:" in dark, f"{variable} koyu temada tanımsız"
    assert f"{variable}:" in light, f"{variable} açık temada tanımsız"


def test_tema_localStorage_ta_saklaniyor(app_js):
    assert "ui.theme" in app_js
    assert "localStorage" in app_js
    assert "store.set(THEME_KEY, state.theme)" in app_js


def test_kayit_yoksa_isletim_sistemi_tercihi_baslangic_degeri(app_js):
    """Görünür bir "sistem" kipi yok; işletim sistemi yalnızca ilk açılışta okunur."""
    assert "prefers-color-scheme" in app_js
    # Satır içi önyükleme betiği de aynı tercihi okuyor.
    assert "prefers-color-scheme" in client.get("/").text


def test_tema_yanip_sonmesi_stil_dosyasindan_once_engelleniyor():
    """Tema atayan betik, stylesheet bağlantısından ÖNCE gelmeli."""
    html = client.get("/").text
    assert html.index("ui.theme") < html.index("/static/style.css")


# ── Başlık ───────────────────────────────────────────────────────

def test_baslikta_urun_kimligi_var():
    html = client.get("/").text
    header = html.split("<header", 1)[1].split("</header>", 1)[0]
    assert 'class="brand"' in header
    assert "Siber Güvenlik" in header
    assert "RAG Asistanı" in header


def test_baslikta_durum_rozetleri_var(page):
    assert "statusPills" in page.by_id


def test_rozetler_yalnizca_chunk_sayisi_ve_model_durumu(app_js):
    block = app_js.split("function renderPills(", 1)[1].split("\n}", 1)[0]
    assert "chunk" in block
    assert "runtimePill" in block
    for kalip in ("top-k", "eşik", "pid", "filtre"):
        assert kalip not in block, f"rozetlerde teknik değer kalmış: {kalip}"


@pytest.mark.parametrize("element_id", ["uploadBtn", "clearChat", "themeQuick"])
def test_baslik_eylemi_var(page, element_id):
    tag, attrs = page.by_id[element_id]
    assert tag == "button"
    assert attrs.get("aria-label"), f"{element_id} erişilebilir ad taşımıyor"


def test_yeni_sohbet_sohbeti_ve_oturumu_sifirliyor(app_js):
    block = app_js.split('$("clearChat").addEventListener', 1)[1].split("});", 1)[0]
    assert "if (state.busy) return;" in block, "üretim sürerken sıfırlama olmamalı"
    assert "resetConversation(state)" in block
    assert "closeUploadPop()" in block, "açık yükleme paneli kapanmalı"
    assert "renderThread()" in block


def test_oturum_kimligi_tek_bir_ureticiden_geliyor(app_js_code):
    """Başlangıç değeri ile sıfırlama aynı yedekli mantığı paylaşmalı.

    Ayrıştığı anda ikisinden biri (`crypto.randomUUID` yokken) sessizce farklı
    davranır; sıfırlama tarafındaki bir kusur ancak canlıda fark edilirdi.
    """
    assert "sessionId: newSessionId()" in app_js_code
    block = app_js_code.split("function resetConversation(", 1)[1].split("\n}", 1)[0]
    assert "s.messages = []" in block
    assert "s.sessionId = newSessionId()" in block


# ── PDF yükleme (başlıktaki açılır panel) ────────────────────────

def test_pdf_yukleme_baslikta_acilir_panelde(page):
    _, btn = page.by_id["uploadBtn"]
    assert btn.get("aria-controls") == "uploadPop"
    assert btn.get("aria-expanded") == "false", "panel kapalı başlamalı"
    _, pop = page.by_id["uploadPop"]
    assert "hidden" in pop
    assert pop.get("role") == "dialog"


def test_dosya_secimi_ve_surukle_birak_duruyor(page, app_js):
    assert page.by_id["fileInput"][1].get("type") == "file"
    assert "dropzone" in page.by_id
    assert 'dz.addEventListener("drop"' in app_js


def test_tekrarlanan_belge_ayrica_bildiriliyor(app_js):
    """"0 chunk eklendi" demek yüklemenin başarısız olduğu izlenimi verirdi."""
    assert "data.duplicate" in app_js
    assert "zaten bilgi tabanında" in app_js


def test_masaustunde_panel_dugmeye_gore_konumlaniyor(css):
    """Dar ekran düzeltmesi masaüstü yerleşimini değiştirmemeli."""
    block = css.split("\n.popover {", 1)[1].split("}", 1)[0]
    assert "position: absolute" in block
    assert "right: 0" in block
    assert "top: calc(100% + 8px)" in block


def test_yukleme_paneli_dar_ekranda_gorunum_alanina_sabitleniyor(css):
    """Panel 320-375 px'de sol kenardan taşıyordu.

    `right: 0` düğmeye göreliydi; düğmenin sağında iki düğme daha durduğu için
    300 px'lik panel 375 px'de 19 px, 320 px'de 66 px dışarı çıkıyor ve
    `body { overflow: hidden }` yüzünden kırpılıyordu. Dar ekranda panel
    görünüm alanına sabitleniyor.
    """
    dar = css.split("@media (max-width: 640px) {", 1)[1].split("\n}", 1)[0]
    block = dar.split(".popover {", 1)[1].split("}", 1)[0]

    assert "position: fixed" in block
    assert "left:" in block and "right:" in block, "iki kenardan da boşluk olmalı"
    assert "width: auto" in block, "genişliği kalan alan belirlemeli"
    assert "max-height:" in block and "overflow-y: auto" in block, (
        "kısa ekranda panel kaydırılabilir olmalı"
    )
    assert "var(--header-h)" in block, "panel başlığın altına yerleşmeli"


def test_baslik_yuksekligi_degiskeni_iki_kirilimda_da_tanimli(css):
    """Panelin üst konumu bu değişkene dayanıyor; eksikse panel başlığa biner."""
    assert "--header-h:" in css.split("--read-w:", 1)[1].split("}", 1)[0]
    dar = css.split("@media (max-width: 860px) {", 1)[1].split("\n}", 1)[0]
    assert "--header-h:" in dar, "dar ekranda başlık dolgusu değişiyor"


# ── Boş durum ve örnek sorular ───────────────────────────────────

def test_bos_durum_sablonu_var(page):
    assert "emptyTpl" in page.by_id
    assert "template" in page.tags


def test_bos_durumda_baslik_ve_ornek_izgarasi_var(page):
    assert "exampleGrid" in page.by_id
    assert "h1" in page.tags


def test_dort_ornek_soru_tanimli(app_js):
    block = app_js.split("const EXAMPLES = [", 1)[1].split("];", 1)[0]
    assert block.count('"') // 2 == 4, "tam dört örnek soru olmalı"


def test_ornekler_ilk_mesajdan_sonra_kayboluyor(app_js):
    """Boş durum yalnızca hiç mesaj yokken çiziliyor; örnekler onun içinde."""
    assert "if (!state.messages.length) {" in app_js
    assert "box.append(emptyStateEl());" in app_js
    block = app_js.split("function emptyStateEl(", 1)[1].split("\n}", 1)[0]
    assert "exampleGrid" in block


def test_ornek_karti_mevcut_sohbet_akisini_kullaniyor(app_js):
    block = app_js.split("function exampleCard(", 1)[1].split("\n}", 1)[0]
    assert "ask(text)" in block, "örnek kart normal soru akışını çağırmalı"


# ── Sohbet davranışı korundu ─────────────────────────────────────

def test_sse_akisi_duruyor(app_js):
    assert '"/api/ask"' in app_js
    assert 'ev.type === "token"' in app_js
    assert "requestAnimationFrame(paint)" in app_js


def test_oturum_kimligi_gonderiliyor(app_js):
    """Takip soruları sunucudaki önceki chunk'lara oturum kimliğiyle bağlanıyor."""
    block = app_js.split("function askBody(", 1)[1].split("\n}", 1)[0]
    assert "session_id: s.sessionId" in block
    assert "body: JSON.stringify(askBody(state, question))" in app_js


def test_kaynak_aciklamasi_acilir_kalmaya_devam_ediyor(app_js, css):
    assert 'document.createElement("details")' in app_js
    assert 'details.className = "sources"' in app_js
    assert "kaynak kullanıldı" in app_js
    assert ".sources-head" in css


def test_esik_alti_reddi_isaretleniyor(app_js, css):
    assert "refused = !!ev.below_threshold" in app_js
    assert ".answer.refused" in css


def test_secili_kaynak_ve_severity_alanlari_istek_govdesinde_duruyor(app_js):
    """Filtre denetimleri kalktı ama istek sözleşmesi değişmedi."""
    block = app_js.split("function askBody(", 1)[1].split("\n}", 1)[0]
    assert "sources: [...s.sources]" in block
    assert "severities: [...s.severities]" in block


# ── Giriş alanı ve erişilebilirlik ───────────────────────────────

def test_giris_alani_ve_gonder_dugmesi_var(page):
    assert page.by_id["input"][0] == "textarea"
    tag, attrs = page.by_id["sendBtn"]
    assert tag == "button"
    assert attrs.get("aria-label"), "gönder düğmesinin erişilebilir adı olmalı"


def test_enter_ve_shift_enter_davranisi_duruyor(app_js):
    assert 'e.key === "Enter" && !e.shiftKey' in app_js


def test_giris_alani_altta_sabit(css):
    block = css.split(".composer-wrap {", 1)[1].split("}", 1)[0]
    assert "position: sticky" in block
    assert "bottom: 0" in block


def test_sohbet_ortalanmis_ve_okunabilir_genislikte(css):
    for secici in (".thread {", ".composer {"):
        block = css.split(secici, 1)[1].split("}", 1)[0]
        assert "max-width: var(--read-w)" in block
        assert "margin: 0 auto" in block


def test_escape_yukleme_panelini_kapatiyor(app_js):
    assert 'e.key === "Escape"' in app_js
    assert "closeUploadPop()" in app_js


def test_hareket_tercihi_dikkate_aliniyor(css):
    assert "prefers-reduced-motion" in css


def test_odak_stili_gorunur(css):
    assert ":focus-visible" in css


def test_kaydirma_cubuklari_temali(css):
    assert "scrollbar-color" in css
    assert "::-webkit-scrollbar-thumb" in css


def test_dar_ekran_duzeni_tanimli(css):
    assert "@media (max-width: 860px)" in css
    assert "@media (max-width: 640px)" in css
    assert "@media (max-width: 560px)" in css


# ── Çevrimdışı gereksinimi ───────────────────────────────────────

def test_yeniden_tasarim_harici_kaynak_getirmiyor():
    """Yeni düzenin bir CDN ya da uzak font getirmediği doğrulanıyor."""
    varliklar = {
        "index.html": client.get("/").text,
        "style.css": client.get("/static/style.css").text,
        "app.js": client.get("/static/app.js").text,
    }
    for ad, icerik in varliklar.items():
        for kalip in ('src="http', "src='http", 'href="http', "href='http",
                      "url(http", "url('http", 'url("http', "@import"):
            assert kalip not in icerik, f"{ad} harici kaynak yüklüyor: {kalip}"


# ── Sunucu yetenekleri korundu ───────────────────────────────────
# Arayüzden kaldırılan her denetimin sunucu karşılığı yerinde duruyor.

@pytest.mark.parametrize("path", ["/api/meta", "/api/runtime"])
def test_okuma_uc_noktalari_hala_calisiyor(path):
    assert client.get(path).status_code == 200


def test_meta_alanlari_kaybolmadi():
    """Eşik, top-k ve model adları arayüzde görünmüyor ama API'de duruyor."""
    data = client.get("/api/meta").json()
    for field in ("chunks", "sources", "severities", "min_score", "top_k",
                  "chat_model", "embed_model"):
        assert field in data, f"/api/meta {field} alanını kaybetti"


def test_runtime_alanlari_kaybolmadi():
    data = client.get("/api/runtime").json()
    for field in ("model_state", "process_id"):
        assert field in data, f"/api/runtime {field} alanını kaybetti"


def test_score_uc_noktasi_hala_kayitli():
    """Yalnızca-retrieval arayüzden kalktı; uç nokta duruyor.

    Boş soruyla çağrılıyor: yönlendirme doğrulanır ama model yüklenmez.
    """
    assert client.post("/api/score", json={"question": "   "}).status_code == 400


def test_bos_soru_hala_400_doner():
    assert client.post("/api/ask", json={"question": "   "}).status_code == 400
