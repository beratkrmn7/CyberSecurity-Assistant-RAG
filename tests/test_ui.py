"""Arayüz iskeletinin sözleşmesi: hangi denetimlerin var olması gerektiği.

Neden ayrı bir dosya: `test_api.py` HTTP sözleşmesini, `test_web.py` gönderilen
sohbet geçmişini sınıyor. Burada sınanan şey **arayüzün kendisi** — yeniden
tasarım sırasında bir denetimin sessizce düşmesini yakalamak için.

HTML alt dizi aramakla değil `html.parser` ile çözümleniyor: `id="diagMode"`
aramak, öğe bir yorum satırında geçse de ya da nitelik sırası değişse de yanlış
cevap verirdi. Burada gerçekten ayrıştırılmış bir ağaç üzerinde öğe aranıyor.
"""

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


# ── Tema sistemi ─────────────────────────────────────────────────

def test_tema_secici_var(page):
    assert "themeSwitch" in page.by_id, "tema seçici kayboldu"


def test_tema_secici_her_iki_temayi_da_sunuyor():
    """Denetim açık ve koyu durumları açıkça anlatmalı."""
    html = client.get("/").text
    for value in ("light", "dark"):
        assert f'data-theme-value="{value}"' in html, f"{value} seçeneği yok"


def test_kok_ogede_tema_niteligi_var():
    """CSS'in tamamı `[data-theme]` üzerinden besleniyor."""
    assert "data-theme=" in client.get("/").text


def test_her_iki_tema_da_css_te_tanimli(css):
    assert '[data-theme="light"]' in css
    assert '[data-theme="dark"]' in css


@pytest.mark.parametrize(
    "variable",
    ["--bg-page", "--bg-sidebar", "--bg-surface", "--bg-elevated", "--text-primary",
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


def test_kayit_yoksa_isletim_sistemi_tercihi_kullaniliyor(app_js):
    assert "prefers-color-scheme" in app_js
    # Satır içi önyükleme betiği de aynı tercihi okuyor.
    assert "prefers-color-scheme" in client.get("/").text


def test_tema_yanip_sonmesi_stil_dosyasindan_once_engelleniyor():
    """Tema atayan betik, stylesheet bağlantısından ÖNCE gelmeli."""
    html = client.get("/").text
    assert html.index("ui.theme") < html.index("/static/style.css")


# ── Tanılama modu ────────────────────────────────────────────────

def test_tanilama_anahtari_var(page):
    tag, attrs = page.by_id["diagMode"]
    assert tag == "input"
    assert attrs.get("type") == "checkbox"


def test_tanilama_varsayilan_olarak_kapali(page, app_js):
    _, attrs = page.by_id["diagMode"]
    assert "checked" not in attrs, "tanılama varsayılan olarak kapalı olmalı"
    assert 'store.get(DIAG_KEY, "0")' in app_js


def test_tanilama_tercihi_localStorage_ta_saklaniyor(app_js):
    assert "ui.diagnostics" in app_js


def test_olcumler_yalnizca_tanilama_modunda_ekleniyor(app_js):
    assert "m.metrics && state.diagnostics" in app_js, (
        "ölçüm satırı tanılama moduna bağlanmamış"
    )


def test_esik_ve_topk_tanilamaya_tasindi(app_js):
    """Değerler kaldırılmadı, yalnızca görsel önceliği düştü."""
    diagnostic_block = app_js.split("if (state.diagnostics) {", 1)[1].split("\n  }", 1)[0]
    assert "eşik" in diagnostic_block
    assert "top-k" in diagnostic_block
    assert "pid" in diagnostic_block


def test_retrieval_anahtari_tanilamadan_bagimsiz(page, app_js):
    """İki anahtar ayrı: biri açıkken diğeri etkilenmemeli."""
    assert "scoreMode" in page.by_id
    assert "diagMode" in page.by_id
    # Retrieval modu doğrudan kutunun kendisinden okunuyor, tanılamadan değil.
    assert 'if ($("scoreMode").checked) return runScoreProbe(question);' in app_js


# ── Kaynak filtresi ──────────────────────────────────────────────

def test_kaynak_filtresi_acilir_panelde(page):
    tag, attrs = page.by_id["sourceToggle"]
    assert tag == "button"
    assert attrs.get("aria-expanded") == "false", "panel kapalı başlamalı"
    assert attrs.get("aria-controls") == "sourcePanel"
    assert "sourcePanel" in page.by_id


def test_kaynak_paneli_baslangicta_gizli(page):
    _, attrs = page.by_id["sourcePanel"]
    assert "hidden" in attrs


def test_kaynak_ozeti_var(page):
    assert "sourceSummary" in page.by_id


def test_tumunu_sec_ve_temizle_var(page):
    assert "selectAllSources" in page.by_id
    assert "clearSources" in page.by_id


def test_kaynak_listesi_kaydirilabilir(css):
    block = css.split(".source-list {", 1)[1].split("}", 1)[0]
    assert "overflow-y" in block
    assert "max-height" in block


def test_secili_kaynaklar_istek_govdesinde_ayni_alanda(app_js):
    """Yeniden tasarım API sözleşmesini değiştirmemeli."""
    assert "sources: [...state.sources]" in app_js
    assert "severities: [...state.severities]" in app_js


def test_severity_filtreleri_duruyor(app_js):
    assert "severityChips" in app_js
    assert "severityChip" in app_js


def test_secili_durum_yalnizca_renge_dayanmiyor(app_js, css):
    """Onay işareti seçili durumu renkten bağımsız olarak da anlatır."""
    assert "TICK_SVG" in app_js
    assert '.chip[aria-pressed="true"] .tick' in css


# ── Örnek sorular / boş durum ────────────────────────────────────

def test_bos_durum_sablonu_var(page):
    assert "emptyTpl" in page.by_id
    assert "template" in page.tags


def test_bos_durumda_ornek_soru_izgarasi_var(page):
    assert "exampleGrid" in page.by_id


def test_ornek_soru_listesi_kenar_cubugunda_kalici_degil():
    """Kenar çubuğunda yalnızca "göster" eylemi kalmalı, listenin kendisi değil."""
    html = client.get("/").text
    sidebar = html.split("<aside", 1)[1].split("</aside>", 1)[0]
    assert "showExamples" in sidebar
    assert "exampleGrid" not in sidebar, "örnek liste kenar çubuğunda yer kaplıyor"


def test_dort_ornek_soru_tanimli(app_js):
    block = app_js.split("const EXAMPLES = [", 1)[1].split("];", 1)[0]
    assert block.count('"') // 2 >= 4, "en az dört örnek soru olmalı"


def test_bos_durum_yalnizca_mesaj_yokken_ciziliyor(app_js):
    assert "if (!state.messages.length) {" in app_js
    assert "box.append(emptyStateEl());" in app_js


def test_ornek_karti_mevcut_sohbet_akisini_kullaniyor(app_js):
    block = app_js.split("function exampleCard(", 1)[1].split("\n}", 1)[0]
    assert "ask(text)" in block, "örnek kart normal soru akışını çağırmalı"


# ── Kabuk, giriş alanı ve erişilebilirlik ────────────────────────

def test_giris_alani_ve_gonder_dugmesi_var(page):
    assert page.by_id["input"][0] == "textarea"
    tag, attrs = page.by_id["sendBtn"]
    assert tag == "button"
    assert attrs.get("aria-label"), "gönder düğmesinin erişilebilir adı olmalı"


def test_enter_ve_shift_enter_davranisi_duruyor(app_js):
    assert 'e.key === "Enter" && !e.shiftKey' in app_js


def test_mobil_cekmece_denetimleri_var(page):
    assert page.by_id["menuBtn"][1].get("aria-controls") == "sidebar"
    assert "closeSidebarBtn" in page.by_id
    assert "scrim" in page.by_id


def test_escape_cekmeceyi_kapatiyor(app_js):
    assert 'e.key !== "Escape"' in app_js
    assert "closeSidebar()" in app_js


def test_hareket_tercihi_dikkate_aliniyor(css):
    assert "prefers-reduced-motion" in css


def test_odak_stili_gorunur(css):
    assert ":focus-visible" in css


def test_kaydirma_cubuklari_temali(css):
    assert "scrollbar-color" in css
    assert "::-webkit-scrollbar-thumb" in css


# ── Çevrimdışı gereksinimi ───────────────────────────────────────

def test_yeniden_tasarim_harici_kaynak_getirmiyor():
    """Yeni tema/ikon işi bir CDN ya da uzak font getirmemeli."""
    varliklar = {
        "index.html": client.get("/").text,
        "style.css": client.get("/static/style.css").text,
        "app.js": client.get("/static/app.js").text,
    }
    for ad, icerik in varliklar.items():
        for kalip in ('src="http', "src='http", 'href="http', "href='http",
                      "url(http", "url('http", 'url("http', "@import"):
            assert kalip not in icerik, f"{ad} harici kaynak yüklüyor: {kalip}"


# ── API sözleşmesi ───────────────────────────────────────────────

@pytest.mark.parametrize("path", ["/api/meta", "/api/runtime"])
def test_okuma_uc_noktalari_hala_calisiyor(path):
    assert client.get(path).status_code == 200


def test_meta_alanlari_arayuzun_bekledigi_gibi():
    data = client.get("/api/meta").json()
    for field in ("chunks", "sources", "severities", "min_score", "top_k",
                  "chat_model", "embed_model"):
        assert field in data, f"/api/meta {field} alanını kaybetti"


def test_runtime_alanlari_arayuzun_bekledigi_gibi():
    data = client.get("/api/runtime").json()
    for field in ("model_state", "process_id"):
        assert field in data, f"/api/runtime {field} alanını kaybetti"


def test_bos_soru_hala_400_doner():
    assert client.post("/api/ask", json={"question": "   "}).status_code == 400
