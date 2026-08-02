/* Siber Güvenlik RAG Asistanı — arayüz mantığı.
 *
 * Sunucu cevabı Server-Sent Events olarak akıtır. EventSource kullanmıyoruz:
 * o yalnızca GET destekler, oysa soru + sohbet geçmişi + filtreler bir POST
 * gövdesinde gidiyor. Bunun yerine fetch + ReadableStream ile SSE'yi elle
 * çözüyoruz.
 *
 * Kaynaklar mesaj nesnesinin içinde saklanır, ayrı bir yerde değil: Streamlit
 * sürümünde geçmişte yalnızca metin tutulduğu için sayfa her yenilendiğinde
 * eski cevapların kaynakları kayboluyordu.
 *
 * Arayüz kasıtlı olarak sade: kenar çubuğu, filtre denetimleri, tanılama ve
 * yalnızca-retrieval anahtarları kaldırıldı. Sunucu yetenekleri aynen duruyor
 * (`/api/score`, `/api/runtime`, `severities` / `sources` istek alanları);
 * yalnızca görünür denetimleri kalktı.
 */

const $ = (id) => document.getElementById(id);

/* localStorage her ortamda kullanılamayabilir (gizli sekme, kapalı depolama).
 * Tercih kaybolabilir ama arayüz çalışmaya devam etmeli. */
const store = {
  get(key, fallback = null) {
    try {
      const value = localStorage.getItem(key);
      return value === null ? fallback : value;
    } catch {
      return fallback;
    }
  },
  set(key, value) {
    try {
      localStorage.setItem(key, value);
    } catch {
      /* yok sayılır */
    }
  },
};

const THEME_KEY = "ui.theme";

/* Oturum kimliği üretir.
 *
 * `crypto.randomUUID` her ortamda yok: yalnızca güvenli bağlamlarda tanımlı, ve
 * uygulama `http://127.0.0.1` dışında bir adresten (ör. LAN üzerinden `http://`)
 * açıldığında yoktur. Yedek yolda zaman damgasına rastgele bir sonek ekleniyor:
 * "yeni sohbet" aynı milisaniye içinde iki kez tıklanırsa yalnızca `Date.now()`
 * aynı kimliği üretir ve sıfırlama sessizce etkisiz kalırdı.
 *
 * Saf fonksiyon — DOM'a dokunmaz, testten doğrudan çağrılabilir.
 */
function newSessionId() {
  if (typeof crypto !== "undefined" && crypto.randomUUID) return crypto.randomUUID();
  return `${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

const state = {
  sessionId: newSessionId(),
  messages: [],            // {role, content, sources?, refused?, failed?}
  // Severity ve kaynak filtreleri arayüzden kaldırıldı ama **istek sözleşmesi**
  // değişmedi: alanlar her istekte gönderilmeye devam ediyor, şimdilik boş.
  // Sunucu tarafındaki filtreleme yeteneği (`/api/ask`, `/api/score`) duruyor.
  severities: new Set(),
  sources: new Set(),
  meta: null,
  runtime: null,           // /api/runtime anlık görüntüsü
  busy: false,
  controller: null,        // üretimi iptal etmek için
  // Her isteğe artan bir numara verilir. İptal edilen bir isteğin geciken rAF
  // çizimi veya son olayları, o sırada başlamış YENİ bir mesajı değiştirmemeli;
  // her geri çağırma kendi numarasını doğrular.
  requestSeq: 0,
  theme: "dark",           // "light" | "dark"
};

/* Sunucunun bildirdiği aşamalar. Eskiden arayüz 8 saniye sonra körlemesine
 * "modeller ilk kez yükleniyor olabilir" yazıyordu; artık gerçek durum
 * sunucudan geliyor ve model hazırken bu not hiç gösterilmiyor. */
const PHASE_TEXT = {
  loading_models: "Modeller yükleniyor…",
  retrieving: "Kayıtlar aranıyor…",
  queued: "Üretim sırası bekleniyor…",
  generating: "Cevap üretiliyor…",
};

const EXAMPLES = [
  "Apache'yi etkileyen kritik zafiyetler neler?",
  "Lazarus Group hangi MITRE ATT&CK tekniklerini kullanıyor?",
  "Bilinen şekilde istismar edilen Windows zafiyetleri hangileri?",
  "Fidye yazılımı saldırılarında kullanılan CVE'ler hangileri?",
];

/* ── Metin biçimlendirme ──────────────────────────────────── */

const escapeHtml = (s) =>
  s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

function inlineMd(s) {
  return s
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[\s(])_([^_]+)_(?=[\s.,)]|$)/g, "$1<em>$2</em>");
}

/** Modelin ürettiği metni güvenli HTML'e çevirir (önce kaçış, sonra biçim). */
function renderMd(text) {
  return escapeHtml(text)
    .split(/\n{2,}/)
    .filter((b) => b.trim())
    .map((block) => {
      const lines = block.split("\n").filter((l) => l.trim());
      if (lines.every((l) => /^\s*[-*•]\s+/.test(l))) {
        const li = lines
          .map((l) => `<li>${inlineMd(l.replace(/^\s*[-*•]\s+/, ""))}</li>`)
          .join("");
        return `<ul>${li}</ul>`;
      }
      if (lines.every((l) => /^\s*\d+[.)]\s+/.test(l))) {
        const li = lines
          .map((l) => `<li>${inlineMd(l.replace(/^\s*\d+[.)]\s+/, ""))}</li>`)
          .join("");
        return `<ol>${li}</ol>`;
      }
      return `<p>${inlineMd(block.replace(/\n/g, "<br>"))}</p>`;
    })
    .join("");
}

/* ── Küçük yardımcılar ────────────────────────────────────── */

function toast(message, bad = false) {
  const el = document.createElement("div");
  el.className = "toast" + (bad ? " bad" : "");
  el.textContent = message;
  $("toasts").append(el);
  setTimeout(() => el.remove(), bad ? 7000 : 3800);
}

const SHIELD_SVG = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">
  <path d="M12 2.5 4.5 5.8v5.7c0 4.6 3.1 8.9 7.5 10 4.4-1.1 7.5-5.4 7.5-10V5.8L12 2.5Z"/>
  <path d="m8.8 11.9 2.3 2.3 4.3-4.5"/></svg>`;

const SPARK_SVG = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"
  stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
  <path d="M12 3.5 13.7 9l5.5 1.7-5.5 1.7L12 18l-1.7-5.6L4.8 10.7 10.3 9 12 3.5Z"/></svg>`;

/** Skoru çubuk genişliğine çevirir. Skorlar pratikte 0.2-0.65 aralığında
 *  kaldığı için 0-1 yerine 0-0.8'e ölçekliyoruz; yoksa tüm çubuklar kısa
 *  görünüp aralarındaki farkı okunmaz hale getiriyor. */
const scorePct = (score) => Math.max(2, Math.min(100, (score / 0.8) * 100));

/* ── Tema ─────────────────────────────────────────────────── */

/** İlk açılışta tercih yoksa işletim sistemi ayarı başlangıç değeri olur.
 *  Arayüzde görünür bir "sistem" seçeneği yok: kullanıcı bir kez seçtikten
 *  sonra tercihi `localStorage`'da kalıcıdır. */
const systemTheme = () =>
  (window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches)
    ? "light" : "dark";

/** Temayı uygular. `data-theme` kök öğede duruyor, CSS'in tamamı oradan
 *  besleniyor. Sayfa açılışındaki ilk atama `index.html` içindeki satır içi
 *  betikte yapılır ki stil dosyası inerken bir kare boyunca yanlış tema
 *  görünmesin. */
function applyTheme(theme, { persist = true } = {}) {
  state.theme = theme === "light" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", state.theme);
  if (persist) store.set(THEME_KEY, state.theme);

  const btn = $("themeQuick");
  if (btn) {
    const next = state.theme === "dark" ? "Açık" : "Koyu";
    btn.setAttribute("aria-label", `${next} temaya geç`);
    btn.title = `${next} temaya geç`;
  }
}

function initTheme() {
  const saved = store.get(THEME_KEY);
  applyTheme(saved === "light" || saved === "dark" ? saved : systemTheme(),
             { persist: false });

  $("themeQuick").addEventListener("click", () => {
    applyTheme(state.theme === "dark" ? "light" : "dark");
  });
}

/* ── Kaynak kartı ─────────────────────────────────────────── */

/** Cevabın altındaki açılır kaynak listesi. Kapalı başlar; hangi kayıtların
 *  kullanıldığı bu projenin ana çıktılarından biri olduğu için cevapla birlikte
 *  saklanır ve sohbet yeniden çizildiğinde de durur. */
function sourcesEl(sources) {
  const details = document.createElement("details");
  details.className = "sources";

  const summary = document.createElement("summary");
  summary.className = "sources-head";
  summary.innerHTML =
    `<svg class="caret" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
       <path d="m9 6 6 6-6 6"/></svg>
     <span>${sources.length} kaynak kullanıldı</span>`;
  details.append(summary);

  const body = document.createElement("div");
  body.className = "sources-body";

  for (const s of sources) {
    const row = document.createElement("div");
    row.className = "src";

    const sev = s.severity
      ? `<span class="sev-tag ${escapeHtml(s.severity)}">${escapeHtml(s.severity)}</span>`
      : "";

    row.innerHTML = `
      <div class="src-name">${escapeHtml(s.source)}</div>
      <div class="score">
        <div class="score-val">${s.score.toFixed(3)}</div>
        <div class="score-bar">
          <div class="score-fill" style="width:${scorePct(s.score)}%"></div>
        </div>
      </div>
      <div class="src-meta">${sev}<span>${escapeHtml(s.id)}</span></div>`;

    body.append(row);
  }

  details.append(body);
  return details;
}

/* ── Mesaj çizimi ─────────────────────────────────────────── */

function userEl(text) {
  const el = document.createElement("div");
  el.className = "msg msg-user";
  el.textContent = text;
  return el;
}

/** Asistan mesajı kabuğu. `body` ve `answer` düğümlerini de döndürür ki
 *  akış sırasında yerinde güncellenebilsinler. */
function botShell() {
  const el = document.createElement("div");
  el.className = "msg msg-bot";

  const avatar = document.createElement("div");
  avatar.className = "avatar";
  avatar.innerHTML = SHIELD_SVG;

  const body = document.createElement("div");
  body.className = "bot-body";

  const answer = document.createElement("div");
  answer.className = "answer";
  body.append(answer);

  el.append(avatar, body);
  return { el, body, answer };
}

/** Örnek soru kartı. Tıklanınca soruyu normal sohbet akışıyla gönderir. */
function exampleCard(text) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = "example";
  b.innerHTML = SPARK_SVG;
  b.append(document.createTextNode(text));
  b.addEventListener("click", () => {
    if (state.busy) return;
    ask(text);
  });
  return b;
}

/** Boş durum ekranı: yalnızca hiç mesaj yokken gösterilir. Örnek sorular ilk
 *  mesajla birlikte kaybolur, yerini mesaj geçmişi alır. */
function emptyStateEl() {
  const node = $("emptyTpl").content.firstElementChild.cloneNode(true);
  const grid = node.querySelector("#exampleGrid");
  EXAMPLES.forEach((text) => grid.append(exampleCard(text)));
  return node;
}

/** Sohbeti sıfırdan çizer (geçmiş + kaynaklar birlikte). */
function renderThread() {
  const box = $("transcript");
  box.innerHTML = "";

  if (!state.messages.length) {
    box.append(emptyStateEl());
    return;
  }

  const thread = document.createElement("div");
  thread.className = "thread";

  for (const m of state.messages) {
    if (m.role === "user") {
      thread.append(userEl(m.content));
      continue;
    }
    const { el, body, answer } = botShell();
    if (m.refused) answer.classList.add("refused");
    if (m.failed) answer.classList.add("failed");
    answer.innerHTML = m.failed ? m.content : renderMd(m.content);
    if (m.sources && m.sources.length) body.append(sourcesEl(m.sources));
    thread.append(el);
  }

  box.append(thread);
  box.scrollTop = box.scrollHeight;
}

/* ── Soru gönderme ────────────────────────────────────────── */

function setBusy(busy) {
  state.busy = busy;
  const btn = $("sendBtn");
  btn.disabled = busy && !state.controller;
  btn.innerHTML = busy
    ? `<svg viewBox="0 0 24 24" fill="currentColor"><rect x="7" y="7" width="10" height="10" rx="2"/></svg>`
    : `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"
         stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h13m0 0-5-5m5 5-5 5"/></svg>`;
  btn.setAttribute("aria-label", busy ? "Üretimi durdur" : "Gönder");
}

/* Sunucuya gönderilecek sohbet geçmişi.
 *
 * Saf fonksiyon — DOM'a dokunmaz, bu yüzden testten doğrudan çağrılabilir
 * (`tests/test_web.py` bunu Node ile koşuyor).
 *
 * Son mesaj atılır: o, az önce eklenen ve şu an sorulan sorudur; sunucuya ayrı
 * bir alanda gidiyor. Başarısız mesajlar da atılır — içerikleri arayüz için
 * üretilmiş HTML bildirimleridir ("<b>Hata</b>Model yanıt üretemedi.") ve modele
 * gönderilirse prompt'a arayüz metni karışır; üstelik ortada modelin ürettiği
 * bir cevap yoktur. Kullanıcı turları ve reddedilen (ama gerçek) cevaplar
 * geçmişte kalır: takip soruları onlara dayanıyor.
 */
function buildHistory(messages) {
  return messages
    .slice(0, -1)
    .filter((m) => !m.failed)
    .map((m) => ({ role: m.role, content: m.content }));
}

/* `/api/ask` istek gövdesi.
 *
 * `ask()` içinde satır içi kurulmuyor çünkü o fonksiyon DOM'a bağlı ve testten
 * çağrılamıyor; gövde ayrı ve saf olduğunda "hangi oturum kimliği gidiyor"
 * sorusu kaynakta kalıp aramakla değil çalıştırarak doğrulanabiliyor
 * (`tests/test_web.py`).
 *
 * `severities` / `sources` arayüzde denetimi olmayan ama sözleşmede duran
 * alanlar; `Set` oldukları için diziye açılıyorlar.
 */
function askBody(s, question) {
  return {
    question,
    session_id: s.sessionId,
    history: buildHistory(s.messages),
    severities: [...s.severities],
    sources: [...s.sources],
  };
}

/* "Yeni sohbet": sohbeti **ve sunucudaki bağlamı** birlikte sıfırlar.
 *
 * Yalnızca `messages = []` yetmiyor. Sunucu son turun chunk'larını oturum
 * kimliğine göre saklıyor (`server.py`, `_remember_chunks` / `_recall_chunks`)
 * ve belirsiz bir takip sorusunda ("bunları detaylandır") onlara dönüyor.
 * Kimlik aynı kalırsa temizlenmiş sohbetten sonra sorulan ilk belirsiz soru
 * ÖNCEKİ konuşmanın kayıtlarına bağlanabilir — kullanıcının göremediği bir
 * bağlam sızıntısı. Bu yüzden sıfırlama yeni bir kimlik üretiyor.
 *
 * Saf fonksiyon: verilen durumu yerinde günceller, DOM'a dokunmaz.
 */
function resetConversation(s) {
  s.messages = [];
  s.sessionId = newSessionId();
  return s;
}

async function ask(question) {
  if (state.busy) return;

  closeUploadPop();
  state.messages.push({ role: "user", content: question });
  renderThread();

  const thread = $("transcript").querySelector(".thread");
  const { el, body, answer } = botShell();
  thread.append(el);

  // Aşama göstergesi. Metin sunucudan gelen `status` olaylarıyla güncellenir;
  // arayüz artık ne olduğunu tahmin etmiyor.
  const phase = document.createElement("div");
  phase.className = "phase";
  phase.innerHTML = `<span class="spin"></span><span class="text">Bağlanılıyor…</span>
                     <span class="elapsed"></span>`;
  body.prepend(phase);

  const started = performance.now();
  const ticker = setInterval(() => {
    const s = (performance.now() - started) / 1000;
    phase.querySelector(".elapsed").textContent = `${s.toFixed(0)} sn`;
  }, 250);

  const box = $("transcript");
  box.scrollTop = box.scrollHeight;

  // Önce controller, sonra setBusy: gönder düğmesi "durdur"a dönüşürken
  // iptal edilecek isteğin hazır olması gerekiyor.
  state.controller = new AbortController();
  const mySeq = ++state.requestSeq;
  setBusy(true);

  let text = "";
  let sources = [];
  let refused = false;
  let failed = false;
  let pending = null;

  const paint = () => {
    pending = null;
    // İptal edilmiş bir isteğin geciken çizimi yeni mesajı bozmasın.
    if (mySeq !== state.requestSeq) return;
    answer.innerHTML = renderMd(text);
    box.scrollTop = box.scrollHeight;
  };

  try {
    const res = await fetch("/api/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      signal: state.controller.signal,
      body: JSON.stringify(askBody(state, question)),
    });

    if (!res.ok) throw new Error(`Sunucu ${res.status} döndürdü`);

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";

    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      // SSE olayları boş satırla ayrılır; son (yarım) parçayı tamponda bırak.
      const events = buffer.split("\n\n");
      buffer = events.pop();

      for (const raw of events) {
        const line = raw.split("\n").find((l) => l.startsWith("data: "));
        if (!line) continue;
        const ev = JSON.parse(line.slice(6));

        // İptal edilmiş bir isteğin geç gelen olayları yeni mesaja yazmasın.
        if (mySeq !== state.requestSeq) continue;

        if (ev.type === "start") {
          // Sunucu durumunu bu istekten öğrendik; rozetler de tazelensin.
          if (state.runtime) state.runtime.model_state = ev.model_state;
          renderPills();
        } else if (ev.type === "status") {
          const label = PHASE_TEXT[ev.phase];
          if (label) phase.querySelector(".text").textContent = label;
        } else if (ev.type === "sources") {
          sources = ev.sources || [];
        } else if (ev.type === "token") {
          if (!answer.classList.contains("streaming")) {
            phase.remove();
            clearInterval(ticker);
            answer.classList.add("streaming");
          }
          text += ev.text;
          // Her token'da yeniden çizmek yerine kareye bir kez çiz.
          if (!pending) pending = requestAnimationFrame(paint);
        } else if (ev.type === "done") {
          text = ev.answer || text;
          refused = !!ev.below_threshold;
        } else if (ev.type === "error") {
          failed = true;
          const notice = ev.kind === "model"
            ? `<b>Modeller hazır değil</b>${escapeHtml(ev.message)}
               <br><br>İndirmek için: <code>python scripts/download_models.py</code>`
            : `<b>Hata</b>${escapeHtml(ev.message)}`;
          // Üretim ortasında hata gelirse akmış metni atmıyoruz — kullanıcı onu
          // zaten okudu. Ama cevap "başarılı" sayılmaz: `failed` işaretli olduğu
          // için kaynaklar iliştirilmez ve sunucu metriğinde generated=false.
          text = text ? renderMd(text) + notice : notice;
        }
        // `metrics` olayı sunucuda ölçülüp loglanmaya devam ediyor; arayüz
        // artık süre satırı göstermediği için burada okunmuyor.
      }
    }
  } catch (err) {
    if (err.name === "AbortError") {
      text = text ? text + "\n\n_(Üretim durduruldu.)_" : "_(Üretim durduruldu.)_";
    } else {
      failed = true;
      text = `<b>Bağlantı hatası</b>${escapeHtml(err.message)}`;
      toast(err.message, true);
    }
  } finally {
    clearInterval(ticker);
    phase.remove();
    if (pending) cancelAnimationFrame(pending);
    state.controller = null;
    setBusy(false);
  }

  answer.classList.remove("streaming");
  state.messages.push({
    role: "assistant",
    content: text || "Cevap üretilemedi.",
    sources: refused || failed ? [] : sources,
    refused,
    failed,
  });
  renderThread();
  // Üretim bittiğine göre çalışma zamanı durumu değişmiş olabilir (ilk soruda
  // model yüklenmiş olur); rozetleri tazele.
  loadRuntime();
}

/* ── Durum rozetleri ──────────────────────────────────────── */

/** Çalışma zamanı durumunu okunur bir rozete çevirir. */
function runtimePill(rt) {
  if (!rt) return "";
  const label = {
    not_loaded: "modeller yüklü değil",
    loading: "modeller yükleniyor…",
    ready: "modeller hazır",
    error: "model hatası",
  }[rt.model_state] || rt.model_state;

  let cls = "";
  if (rt.model_state === "error") cls = " bad";
  else if (rt.model_state === "loading") cls = " warn loading";
  else if (rt.model_state !== "ready") cls = " warn";

  const queue = rt.queued_requests
    ? ` <b>${rt.queued_requests} sırada</b>`
    : (rt.generation_busy ? " <b>üretiyor</b>" : "");
  return `<span class="pill${cls}"><span class="dot"></span>${label}${queue}</span>`;
}

/** Başlıktaki iki rozet: chunk sayısı ve model durumu.
 *
 *  Eşik, top-k, süreç kimliği ve model adları arayüzden çıkarıldı; hepsi
 *  `/api/meta` ve `/api/runtime` üzerinden okunmaya devam ediyor. */
function renderPills() {
  const m = state.meta;
  if (!m) return;

  const pills = [`<span class="pill"><span class="dot"></span>${m.chunks} chunk</span>`];

  const rt = runtimePill(state.runtime);
  if (rt) pills.push(rt);

  if (!m.chunks) {
    pills.push(`<span class="pill warn"><span class="dot"></span>veritabanı boş</span>`);
  }
  $("statusPills").innerHTML = pills.join("");
}

/* ── Sunucu durumu ────────────────────────────────────────── */

/** Çalışma zamanı durumunu okur. Bu uç nokta model **yüklemez**, bu yüzden
 *  sayfa açılışını geciktirmeden yoklanabilir. Yükleme sürüyorsa hazır olana
 *  kadar birkaç saniyede bir tekrar bakılır. */
let runtimePollTimer = null;

async function loadRuntime() {
  let rt;
  try {
    const res = await fetch("/api/runtime");
    rt = await res.json();
  } catch {
    return;
  }
  state.runtime = rt;
  renderPills();

  clearTimeout(runtimePollTimer);
  if (rt.model_state === "loading" || rt.model_state === "not_loaded") {
    runtimePollTimer = setTimeout(loadRuntime, 2500);
  }
}

async function loadMeta() {
  try {
    const res = await fetch("/api/meta");
    state.meta = await res.json();
  } catch {
    toast("Sunucuya ulaşılamadı.", true);
    return;
  }
  renderPills();
  loadRuntime();
}

/* ── PDF yükleme ──────────────────────────────────────────── */

async function uploadPdf(file) {
  if (!file) return;
  if (!/\.pdf$/i.test(file.name)) return toast("Yalnızca PDF yüklenebilir.", true);

  const box = $("uploadState");
  box.hidden = false;
  box.className = "upload-state busy";
  box.textContent = `${file.name} işleniyor…`;

  const form = new FormData();
  form.append("file", file);

  try {
    const res = await fetch("/api/upload", { method: "POST", body: form });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || `Sunucu ${res.status} döndürdü`);

    box.className = "upload-state";
    // Aynı belge tekrar yüklendiğinde 0 chunk eklenir. Bunu "eklendi — 0 chunk"
    // diye göstermek yüklemenin başarısız olduğu izlenimi verirdi.
    const message = data.duplicate
      ? `${data.name} zaten bilgi tabanında — yeni chunk eklenmedi.`
      : `${data.name} eklendi — ${data.added} chunk.`;
    box.textContent = message;
    toast(message);
    await loadMeta();
  } catch (err) {
    box.className = "upload-state bad";
    box.textContent = err.message;
    toast(err.message, true);
  }
}

/* ── Yükleme kutusu (başlıktaki açılır panel) ─────────────── */

function closeUploadPop() {
  const pop = $("uploadPop");
  if (pop.hidden) return;
  pop.hidden = true;
  $("uploadBtn").setAttribute("aria-expanded", "false");
}

function toggleUploadPop() {
  const pop = $("uploadPop");
  const open = pop.hidden;
  pop.hidden = !open;
  $("uploadBtn").setAttribute("aria-expanded", String(open));
}

/* ── Giriş alanı ──────────────────────────────────────────── */

function autosize(ta) {
  ta.style.height = "auto";
  ta.style.height = Math.min(ta.scrollHeight, 168) + "px";
}

function submit() {
  const ta = $("input");
  const q = ta.value.trim();
  if (!q || state.busy) return;
  ta.value = "";
  autosize(ta);
  ask(q);
}

function initComposer() {
  const ta = $("input");
  ta.addEventListener("input", () => autosize(ta));
  ta.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      submit();
    }
  });

  $("composer").addEventListener("submit", (e) => {
    e.preventDefault();
    // Üretim sürerken aynı düğme "durdur" görevi görür.
    if (state.busy && state.controller) state.controller.abort();
    else submit();
  });

  autosize(ta);
  ta.focus();
}

function initUpload() {
  $("uploadBtn").addEventListener("click", toggleUploadPop);

  $("fileInput").addEventListener("change", (e) => {
    uploadPdf(e.target.files[0]);
    e.target.value = "";
  });

  const dz = $("dropzone");
  ["dragenter", "dragover"].forEach((ev) =>
    dz.addEventListener(ev, (e) => {
      e.preventDefault();
      dz.classList.add("over");
    })
  );
  ["dragleave", "drop"].forEach((ev) =>
    dz.addEventListener(ev, (e) => {
      e.preventDefault();
      dz.classList.remove("over");
    })
  );
  dz.addEventListener("drop", (e) => uploadPdf(e.dataTransfer.files[0]));
}

function initShell() {
  $("clearChat").addEventListener("click", () => {
    // Üretim sürerken sıfırlama yok: akan cevap, artık geçmişte olmayan bir
    // mesaja yazmaya devam ederdi.
    if (state.busy) return;
    resetConversation(state);
    closeUploadPop();
    renderThread();
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeUploadPop();
  });

  // Panel dışına tıklamak da kapatır. Panelin kendisi ve onu açan düğme aynı
  // `.pop-anchor` sarmalayıcısında durduğu için içeriye yapılan tıklamalar
  // (dosya seçme, sürükle-bırak) paneli kapatmaz.
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".pop-anchor")) closeUploadPop();
  });
}

function init() {
  initTheme();
  initComposer();
  initUpload();
  initShell();
  renderThread();
  loadMeta();
}

init();
