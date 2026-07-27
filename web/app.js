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
 */

const $ = (id) => document.getElementById(id);

// Boş durum düğümünü daha ilk çizimden önce sakla: renderThread() transcript'i
// tamamen boşalttığı için sonradan DOM'dan okumaya çalışmak null döndürürdü.
const EMPTY_STATE = document.getElementById("emptyState").cloneNode(true);
EMPTY_STATE.removeAttribute("id");

const state = {
  sessionId: (crypto.randomUUID ? crypto.randomUUID() : String(Date.now())),
  messages: [],            // {role, content, sources?, refused?, failed?, metrics?}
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

/** Skoru çubuk genişliğine çevirir. Skorlar pratikte 0.2-0.65 aralığında
 *  kaldığı için 0-1 yerine 0-0.8'e ölçekliyoruz; yoksa tüm çubuklar kısa
 *  görünüp aralarındaki farkı okunmaz hale getiriyor. */
const scorePct = (score) => Math.max(2, Math.min(100, (score / 0.8) * 100));

/* ── Kaynak kartı ─────────────────────────────────────────── */

function sourcesEl(sources, { previews = false } = {}) {
  const min = state.meta ? state.meta.min_score : 0.4;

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
    const passes = s.passes !== false;
    const row = document.createElement("div");
    row.className = "src";

    const sev = s.severity
      ? `<span class="sev-tag ${escapeHtml(s.severity)}">${escapeHtml(s.severity)}</span>`
      : "";

    row.innerHTML = `
      <div class="src-name">${escapeHtml(s.source)}</div>
      <div class="score">
        <div class="score-val${passes ? "" : " fail"}">${s.score.toFixed(3)}</div>
        <div class="score-bar">
          <div class="score-fill${passes ? "" : " fail"}" style="width:${scorePct(s.score)}%"></div>
          <div class="score-mark" style="left:${scorePct(min)}%"></div>
        </div>
      </div>
      <div class="src-meta">${sev}<span>${escapeHtml(s.id)}</span></div>`;

    if (previews && s.preview) {
      const p = document.createElement("div");
      p.className = "src-preview";
      p.textContent = s.preview + "…";
      row.append(p);
    }
    body.append(row);
  }

  const foot = document.createElement("div");
  foot.className = "sources-foot";
  foot.textContent = `eşik ${min.toFixed(2)} · sarı çizgi eşiğin çubuk üzerindeki yeri`;
  body.append(foot);

  details.append(body);
  return details;
}

/* ── Süre özeti ───────────────────────────────────────────── */

const secs = (ms) => (ms == null ? null : (ms / 1000).toFixed(1) + " sn");

/** Sunucunun ölçtüğü süreleri kompakt bir satıra çevirir.
 *
 *  `paintMs` istemci tarafında ölçülür: ilk token'ın SSE olayı olarak
 *  alınmasıyla ekrana çizilmesi arasındaki süre. Ayrı gösteriliyor ki
 *  "yavaşlık arayüzden mi geliyor" sorusu tahminle değil ölçümle
 *  cevaplanabilsin. */
function metricsEl(m) {
  const bits = [];
  if (m.model_was_loaded_for_request) bits.push(`model yükleme ${secs(m.model_load_ms)}`);
  bits.push(`retrieval ${secs(m.retrieval_ms)}`);
  bits.push(`sıra ${secs(m.queue_wait_ms)}`);
  if (m.first_token_ms != null) bits.push(`ilk token ${secs(m.first_token_ms)}`);
  bits.push(`toplam ${secs(m.total_ms)}`);
  if (m.paint_ms != null) bits.push(`çizim ${secs(m.paint_ms)}`);
  bits.push(`pid ${m.process_id}`);

  const el = document.createElement("div");
  el.className = "metrics";
  el.textContent = bits.join(" · ");
  el.title = `request_id ${m.request_id}`;
  return el;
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

/** Sohbeti sıfırdan çizer (geçmiş + kaynaklar birlikte). */
function renderThread() {
  const box = $("transcript");
  box.innerHTML = "";

  if (!state.messages.length) {
    box.append(EMPTY_STATE.cloneNode(true));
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
    if (m.metrics) body.append(metricsEl(m.metrics));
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

async function ask(question) {
  if (state.busy) return;

  state.messages.push({ role: "user", content: question });
  renderThread();

  // Retrieval tanılama modu: LLM hiç çağrılmaz.
  if ($("scoreMode").checked) return runScoreProbe(question);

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
  let metrics = null;
  let refused = false;
  let failed = false;
  let pending = null;
  // İlk token'ın *alındığı* an; ekrana çizildiği anla farkı istemci tarafı
  // gecikmesini verir.
  let firstTokenAt = null;
  let paintMs = null;

  const paint = () => {
    pending = null;
    // İptal edilmiş bir isteğin geciken çizimi yeni mesajı bozmasın.
    if (mySeq !== state.requestSeq) return;
    answer.innerHTML = renderMd(text);
    if (paintMs === null && firstTokenAt !== null) paintMs = performance.now() - firstTokenAt;
    box.scrollTop = box.scrollHeight;
  };

  try {
    const res = await fetch("/api/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      signal: state.controller.signal,
      body: JSON.stringify({
        question,
        session_id: state.sessionId,
        history: buildHistory(state.messages),
        severities: [...state.severities],
        sources: [...state.sources],
      }),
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
          // Sunucu durumunu bu istekten öğrendik; kenar çubuğu da tazelensin.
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
            firstTokenAt = performance.now();
          }
          text += ev.text;
          // Her token'da yeniden çizmek yerine kareye bir kez çiz.
          if (!pending) pending = requestAnimationFrame(paint);
        } else if (ev.type === "done") {
          text = ev.answer || text;
          refused = !!ev.below_threshold;
        } else if (ev.type === "metrics") {
          metrics = ev;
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
  if (metrics && paintMs !== null) metrics.paint_ms = Math.round(paintMs * 10) / 10;
  state.messages.push({
    role: "assistant",
    content: text || "Cevap üretilemedi.",
    sources: refused || failed ? [] : sources,
    metrics,
    refused,
    failed,
  });
  renderThread();
  // Üretim bittiğine göre çalışma zamanı durumu değişmiş olabilir (ilk soruda
  // model yüklenmiş olur); rozetleri tazele.
  loadRuntime();
}

/* ── Tanılama modu ────────────────────────────────────────── */

async function runScoreProbe(question) {
  const thread = $("transcript").querySelector(".thread");
  const { el, body, answer } = botShell();
  answer.classList.add("refused");
  answer.textContent = "Skorlar hesaplanıyor…";
  thread.append(el);

  setBusy(true);
  try {
    const res = await fetch("/api/score", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        question,
        severities: [...state.severities],
        sources: [...state.sources],
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || `Sunucu ${res.status} döndürdü`);

    const passing = data.results.filter((r) => r.passes).length;
    answer.textContent = passing
      ? `${passing} kayıt ${data.min_score.toFixed(2)} eşiğini geçti. ` +
        `Bu modda LLM çağrılmaz; aşağıda ham benzerlik skorları var.`
      : `Hiçbir kayıt ${data.min_score.toFixed(2)} eşiğini geçemedi — ` +
        `normal modda bu soru reddedilirdi.`;

    if (data.results.length) body.append(sourcesEl(data.results, { previews: true }));
    state.messages.push({
      role: "assistant",
      content: answer.textContent,
      sources: data.results,
      refused: true,
    });
  } catch (err) {
    answer.classList.remove("refused");
    answer.classList.add("failed");
    answer.innerHTML = `<b>Hata</b>${escapeHtml(err.message)}`;
    state.messages.push({ role: "assistant", content: answer.innerHTML, failed: true });
  } finally {
    setBusy(false);
    const box = $("transcript");
    box.scrollTop = box.scrollHeight;
  }
}

/* ── Kenar çubuğu ─────────────────────────────────────────── */

function chip(label, set, className = "") {
  const b = document.createElement("button");
  b.type = "button";
  b.className = `chip ${className}`;
  b.setAttribute("aria-pressed", "false");
  b.innerHTML = `<span class="dot"></span><span></span>`;
  b.lastElementChild.textContent = label;

  b.addEventListener("click", () => {
    const on = set.has(label);
    on ? set.delete(label) : set.add(label);
    b.setAttribute("aria-pressed", String(!on));
    syncFilters();
  });
  return b;
}

function syncFilters() {
  const any = state.severities.size || state.sources.size;
  $("clearFilters").hidden = !any;
  $("severityNote").hidden = !state.severities.size;
  renderPills();
}

/** Çalışma zamanı durumunu okunur bir rozete çevirir. */
function runtimePill(rt) {
  if (!rt) return "";
  const label = {
    not_loaded: "modeller yüklü değil",
    loading: "modeller yükleniyor…",
    ready: "modeller hazır",
    error: "model hatası",
  }[rt.model_state] || rt.model_state;

  const cls = rt.model_state === "ready" ? "" : " warn";
  const queue = rt.queued_requests
    ? ` <b>${rt.queued_requests} sırada</b>`
    : (rt.generation_busy ? " <b>üretiyor</b>" : "");
  return `<span class="pill${cls}"><span class="dot"></span>${label}${queue}</span>`;
}

function renderPills() {
  const m = state.meta;
  if (!m) return;

  const pills = [
    `<span class="pill"><span class="dot"></span>${m.chunks} chunk
       <b>${m.sources.length} kaynak</b></span>`,
    `<span class="pill">eşik <b>${m.min_score.toFixed(2)}</b></span>`,
    `<span class="pill">top-k <b>${m.top_k}</b></span>`,
  ];

  const rt = runtimePill(state.runtime);
  if (rt) pills.push(rt);

  const active = state.severities.size + state.sources.size;
  if (active) pills.push(`<span class="pill warn"><span class="dot"></span>${active} filtre etkin</span>`);
  if (!m.chunks) {
    pills.push(`<span class="pill warn"><span class="dot"></span>veritabanı boş —
      <b>python scripts/ingest_data.py</b></span>`);
  }
  $("statusPills").innerHTML = pills.join("");
}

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

  const info = $("modelInfo");
  if (info && state.meta) {
    info.innerHTML =
      `<span>chat · ${escapeHtml(state.meta.chat_model)}</span>
       <span>embed · ${escapeHtml(state.meta.embed_model)}</span>
       <span>sunucu · pid ${rt.process_id}</span>`;
  }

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
  const m = state.meta;

  const sevBox = $("severityChips");
  sevBox.innerHTML = "";
  if (m.severities.length) {
    m.severities.forEach((s) => sevBox.append(chip(s, state.severities, `sev-${s}`)));
  } else {
    sevBox.innerHTML = `<span class="chips-empty">severity bilgisi yok</span>`;
  }

  const srcBox = $("sourceChips");
  srcBox.innerHTML = "";
  if (m.sources.length) {
    m.sources.forEach((s) => srcBox.append(chip(s, state.sources)));
  } else {
    srcBox.innerHTML = `<span class="chips-empty">kaynak yok</span>`;
  }

  $("modelInfo").innerHTML =
    `<span>chat · ${escapeHtml(m.chat_model)}</span>
     <span>embed · ${escapeHtml(m.embed_model)}</span>`;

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

/* ── Bağlantılar ──────────────────────────────────────────── */

const EXAMPLES = [
  "Apache'yi etkileyen kritik zafiyetler neler?",
  "Lazarus grubu hangi teknikleri kullanıyor?",
  "Kritik seviyeli Windows zafiyetleri neler?",
  "Fidye yazılımı saldırılarında kullanılan CVE'ler?",
];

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

function init() {
  // Örnek sorular
  const box = $("examples");
  EXAMPLES.forEach((text) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "example";
    b.textContent = text;
    b.addEventListener("click", () => {
      if (state.busy) return;
      closeSidebar();
      ask(text);
    });
    box.append(b);
  });

  // Giriş alanı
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

  // Yükleme: tıklama + sürükle bırak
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

  // Filtreleri temizle
  $("clearFilters").addEventListener("click", () => {
    state.severities.clear();
    state.sources.clear();
    document.querySelectorAll(".chip").forEach((c) => c.setAttribute("aria-pressed", "false"));
    syncFilters();
  });

  // Sohbeti temizle
  $("clearChat").addEventListener("click", () => {
    if (state.busy) return;
    state.messages = [];
    renderThread();
  });

  // Dar ekranda kenar çubuğu
  $("menuBtn").addEventListener("click", () => {
    $("sidebar").classList.add("open");
    $("scrim").hidden = false;
  });
  $("scrim").addEventListener("click", closeSidebar);

  loadMeta();
  autosize(ta);
  ta.focus();
}

function closeSidebar() {
  $("sidebar").classList.remove("open");
  $("scrim").hidden = true;
}

init();
