/* Counselor Trainer front end. Vanilla JS, no build step. */
const $ = (s) => document.querySelector(s);
const state = { sessionId: null, moduleId: null, progress: null, busy: false };
const chat = $("#chat"), input = $("#input"), avatar = $("#avatar");

// ---------- status line
const AV_STATE = { speaking: "speaking", listening: "listening", thinking: "thinking", yourturn: "idle", idle: "idle" };
const STAGE_LINE = { speaking: "", listening: "I'm listening…", thinking: "Let me think about that…", yourturn: "Your turn", idle: "Ready when you are." };
const talking = () => !!playQueue || !!(window.speechSynthesis && speechSynthesis.speaking);
function syncSendButton() {
  const b = $("#btn-send"), t = talking() && !state.busy;
  b.textContent = t ? "■ Stop" : "Send"; b.classList.toggle("stop", t); b.title = t ? "Stop the voice and show the rest as text (Esc)" : "";
  if (t) b.disabled = false;
}
function setStatus(kind, text) {
  const el = $("#status"); el.className = "status " + kind;
  $("#status-text").textContent = kind === "yourturn" ? (text ? `Your turn · ${text}` : "Your turn") : text;
  $("#btn-stop").hidden = kind !== "speaking" && !playQueue;
  syncSendButton();
  if (window.Avatar?.el) Avatar.set(AV_STATE[kind] || "idle");
  if (kind !== "speaking") { $("#stage-line").textContent = STAGE_LINE[kind] ?? text; $("#stage-sub").textContent = kind === "yourturn" ? text : ""; }
}

// ---------- voice out: browser text-to-speech
const synth = window.speechSynthesis;
let voices = [], allVoices = [], speakToken = 0;
const LOCALE = { en: "en-US", ja: "ja-JP", hi: "hi-IN", es: "es-ES", fr: "fr-FR", de: "de-DE", zh: "zh-CN", ko: "ko-KR", pt: "pt-BR", it: "it-IT" };
const baseLang = (l) => (l || "en").toLowerCase().split("-")[0];
// A voice for a reply language. English keeps the voice the learner picked; other languages use a system voice.
function voiceFor(lang) {
  const b = baseLang(lang);
  if (b === "en") return voices[$("#voice").value] || null;
  const match = allVoices.filter(v => v.lang.toLowerCase().replace("_", "-").startsWith(b));
  return match.find(v => /Kyoko|O-ren|Google|Microsoft|Lekha|Monica|Amelie|Anna|Tingting|Yuna/.test(v.name)) || match[0] || null;
}
let convLang = "en";                 // language of the coach's latest reply; the mic follows it on "Auto"
function micLocale() { const pick = $("#mic-lang").value; return pick !== "auto" ? pick : (LOCALE[baseLang(convLang)] || "en-US"); }
function loadVoices() {
  allVoices = synth ? synth.getVoices() : [];
  voices = allVoices.filter(v => v.lang.startsWith("en"));
  const sel = $("#voice"); sel.innerHTML = "";
  voices.forEach((v, i) => { const o = document.createElement("option"); o.value = i; o.textContent = v.name; sel.appendChild(o); });
  const pref = voices.findIndex(v => /Samantha|Google US English|Microsoft Aria|Daniel/.test(v.name));
  if (pref >= 0) sel.value = pref;
}
if (synth) { loadVoices(); synth.onvoiceschanged = loadVoices; }
// One "play" = the queue of bot messages from one server reply. Stop must end the whole queue, not just the
// line being spoken: the rest is shown as text at once so nothing is lost.
let playGen = 0, playQueue = null, playCurrent = null;
function stopSpeaking(opts) {
  const quiet = opts === true || opts?.quiet;       // quiet: caller is about to send something, skip the "your turn" setup
  speakToken++;                       // invalidates any queued speak() promises
  if (synth) synth.cancel();
  avatar.classList.remove("speaking");
  const wasPlaying = !!playQueue;
  if (wasPlaying) {
    playGen++;
    if (playCurrent) playCurrent.el.reveal(playCurrent.text.length);
    playQueue.forEach(m => addMsg(m, { instant: true, live: true }));
    playQueue = null; playCurrent = null;
  }
  syncSendButton();
  if (quiet) return;
  if (wasPlaying) afterPlay({ noMic: true });
  else if (state.progress && !state.busy && !listening) afterPlay({ noMic: true });
}
function speak(text, onWord, lang) {
  if (!synth || !$("#tts").checked) { onWord && onWord(text.length); return Promise.resolve(); }
  synth.cancel();
  const myToken = ++speakToken;
  return new Promise(res => {
    const u = new SpeechSynthesisUtterance(text);
    const b = baseLang(lang), v = voiceFor(lang); if (v) u.voice = v;
    if (b !== "en") u.lang = v ? v.lang : (LOCALE[b] || b);
    u.rate = b === "en" ? 1.06 : 1;
    const cps = /^(ja|zh|ko)$/.test(b) ? 7 : 16;      // caption speed when the engine sends no word boundaries
    u.onstart = () => { if (myToken === speakToken) { avatar.classList.add("speaking"); setStatus("speaking", "Speaking… (tap Stop or the mic to interrupt)"); } };
    // Captions: reveal by boundary events when the engine gives them, else by a time estimate (~16 chars/s).
    let revealed = 0, started = 0, sawBoundary = false;
    const reveal = (n) => { if (!onWord || myToken !== speakToken) return; if (n > revealed) { revealed = n; onWord(Math.min(n, text.length)); } };
    u.onboundary = (e) => { sawBoundary = true; reveal(e.charIndex + (e.charLength || 0)); };
    const ticker = setInterval(() => {
      if (myToken !== speakToken) { clearInterval(ticker); return; }
      if (!started && synth.speaking) started = Date.now();
      if (started && !sawBoundary) reveal(Math.floor((Date.now() - started) / 1000 * cps * (u.rate || 1)));
    }, 120);
    u.onend = u.onerror = () => { clearInterval(ticker); avatar.classList.remove("speaking"); onWord && onWord(text.length); res(); };
    synth.speak(u);
    // Safari/Chrome sometimes never fire onend after cancel(); poll as a safety net.
    const iv = setInterval(() => { if (myToken !== speakToken || !synth.speaking) { clearInterval(iv); res(); } }, 250);
  });
}

// ---------- voice in: browser speech recognition
const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
let rec = null, listening = false, baseText = "", silenceTimer = null;
if (SR) {
  rec = new SR(); rec.continuous = true; rec.interimResults = true; rec.lang = "en-US";
  rec.onresult = (e) => {
    let finalT = "", interim = "";
    for (let i = 0; i < e.results.length; i++) (e.results[i].isFinal ? finalT += e.results[i][0].transcript : interim += e.results[i][0].transcript);
    input.value = (baseText + " " + finalT + " " + interim).trim(); autosize();
    if ($("#handsfree").checked) { clearTimeout(silenceTimer); silenceTimer = setTimeout(() => { if (listening && input.value.trim()) { rec.stop(); send(); } }, 1800); }
  };
  rec.onend = () => { listening = false; $("#btn-mic").classList.remove("listening"); if (!state.busy && !playQueue) afterPlay({ noMic: true }); };
  rec.onerror = (e) => { if (e.error === "not-allowed") addMsg({ role: "bot", kind: "info", text: "Microphone blocked. Allow mic access in the browser, or type instead." }); };
} else { $("#btn-mic").title = "Speech recognition not supported here. Use Chrome or Edge."; }
function toggleMic() {
  if (!rec) { addMsg({ role: "bot", kind: "info", text: "Speech input needs Chrome or Edge. You can type instead." }); return; }
  if (listening) { rec.stop(); return; }
  stopSpeaking(true);                  // barge-in: tapping the mic interrupts the bot
  baseText = input.value; listening = true; $("#btn-mic").classList.add("listening");
  rec.lang = micLocale();
  setStatus("listening", rec.lang.startsWith("en") ? "Listening… tap mic again when done" : `Listening (${rec.lang})… tap mic again when done`); rec.start();
}

// ---------- rendering
let lastStepId = null, activeCard = null;
function stepTitle(id) { if (id === "coach") return "Meeting prep"; const p = state.progress; const i = p ? p.steps.findIndex(s => s.id === id) : -1; return i >= 0 ? `Step ${i + 1} · ${p.steps[i].title}` : ""; }
// The chat follows new text only while the reader is at the bottom. Scrolling up to re-read turns following off
// until they come back down (or send something).
let stick = true;
const nearBottom = () => chat.scrollHeight - chat.scrollTop - chat.clientHeight < 80;
function follow(force) { if (force) stick = true; if (stick) chat.scrollTop = chat.scrollHeight; }
chat.addEventListener("scroll", () => { stick = nearBottom(); $("#btn-latest").hidden = stick; });
["wheel", "touchmove"].forEach(ev => chat.addEventListener(ev, () => { if (!nearBottom()) stick = false; }, { passive: true }));
function divider(stepId) {
  if (!stepId || stepId === lastStepId) return; lastStepId = stepId;
  [...chat.children].forEach(c => c.classList.add("old"));
  const d = document.createElement("div"); d.className = "divider"; d.textContent = stepTitle(stepId); chat.appendChild(d);
}
function addMsg(m, { instant = false, live = false } = {}) {
  if (m.role !== "user") divider(m.step_id || (m.kind === "coach" || m.kind === "plan" ? "coach" : null));
  const el = document.createElement("div");
  const cls = ["msg", m.role === "user" ? "user" : "bot"];
  if (m.kind) cls.push(m.kind); if (m.passed) cls.push("pass"); if (m.quick) cls.push("quick-fb");
  el.className = cls.join(" ");
  let tag = "";
  if (m.kind === "customer") tag = m.speaker || "Customer";
  else if (m.kind === "feedback") tag = m.quick ? (m.passed ? "Correct" : "Not quite") : `Feedback · ${m.score}/${m.max_score}`;
  else if (m.kind === "activity") tag = m.label || "Your turn";
  else if (m.kind === "coach") tag = "Coach";
  else if (m.kind === "plan") tag = "Your Relating Planner";
  else if (m.kind === "hint") tag = ["roleplay", "rehearsal"].includes(state.progress?.phase) ? "Coach · role-play paused" : "Hint";
  else if (m.kind === "retry") tag = "Try again";
  else if (m.kind === "complete") tag = "Module complete";
  else if (m.kind === "answer") tag = "Good question";
  if (tag) { const t = document.createElement("span"); t.className = "tag"; t.textContent = tag; el.appendChild(t); }
  const body = document.createElement("span"); body.className = "body";
  const caption = !instant && m.role !== "user" && $("#tts").checked && synth && m.kind !== "activity";
  body.textContent = caption ? "" : m.text;
  el.appendChild(body);
  el.reveal = (n) => { body.textContent = m.text.slice(0, n); if (!el.querySelector(".draft")) follow(); };
  if (m.kind === "activity" && m.activity) renderActivity(el, m.activity, instant && !live);
  if (m.kind === "plan" && m.plan) renderPlan(el, m.plan);
  if (m.kind === "coach" && m.lang) convLang = m.lang;
  if (m.kind === "coach" && m.draft?.text) renderDraft(el, m.draft, m.sources);
  else if (m.kind === "coach" && m.sources?.length) { const src = document.createElement("div"); src.className = "sources"; src.textContent = "From: " + m.sources.join(" · "); el.appendChild(src); }
  if (m.kind === "feedback" && !m.quick && (m.met?.length || m.missed?.length)) {
    const r = document.createElement("div"); r.className = "rubric";
    (m.met || []).forEach(x => { const d = document.createElement("div"); d.textContent = x; r.appendChild(d); });
    (m.missed || []).forEach(x => { const d = document.createElement("div"); d.className = "miss"; d.textContent = x; r.appendChild(d); });
    el.appendChild(r);
  }
  if (m.kind === "feedback" && m.quick && activeCard) markCard(activeCard, m);
  chat.appendChild(el);
  if (m.role === "user") follow(true);
  else if (el.querySelector(".draft, .plan") && stick) { chat.scrollTop = Math.max(0, el.offsetTop - 12); stick = nearBottom(); }   // long card: show its start, not its end
  else follow();
  return el;
}
function planAsText(pl) {
  const bd = (pl.ben_duffy || []).map((b, i) => `  ${i + 1}. They may ask: ${b.question}\n     My answer: ${b.answer}`).join("\n");
  return [`RELATING PLANNER`, `Customer: ${pl.customer}`, `Objective: ${pl.objective}`, ``, `PURPOSE: ${pl.purpose}`, `PROCESS: ${pl.process}`,
    `PAYOFF: ${pl.payoff}`, `CHECK: ${pl.check}`, ``, `BEN DUFFY`, bd, ``, `CREDIBILITY`, `  Propriety: ${pl.propriety}`, `  Competence: ${pl.competence}`,
    `  Commonality: ${pl.commonality}`, `  Intent: ${pl.intent}`, ``, `WATCH FOR: ${pl.watch_for}`,
    ...(pl.gaps?.length ? [``, `STILL TO DECIDE: ${pl.gaps.join("; ")}`] : [])].join("\n");
}
async function copyText(text, btn, label, host) {
  try { await navigator.clipboard.writeText(text); btn.textContent = "Copied"; }
  catch (_) {                      // clipboard blocked (embedded pane, http): show the text selected instead
    if (!host.querySelector(".plan-copy")) { const ta = document.createElement("textarea"); ta.value = text; ta.readOnly = true; ta.className = "plan-copy"; host.appendChild(ta); ta.select(); }
    btn.textContent = "Select and copy below";
  }
  setTimeout(() => { if (btn.textContent === "Copied") btn.textContent = label; }, 2000);
}
// Written material from the coach (a PPP, questions, a Discovery Agreement…): shown in full, never read aloud.
function renderDraft(el, draft, sources) {
  const card = document.createElement("div"); card.className = "draft";
  const head = document.createElement("div"); head.className = "draft-head";
  const title = document.createElement("strong"); title.textContent = draft.title || "Draft";
  const copy = document.createElement("button"); copy.textContent = "Copy"; copy.className = "copy";
  copy.onclick = () => copyText(draft.text, copy, "Copy", card);
  head.append(title, copy);
  const body = document.createElement("pre"); body.className = "draft-body"; body.textContent = draft.text;
  card.append(head, body);
  if (draft.text.split("\n").length > 14 || draft.text.length > 900) {      // long drafts open folded, so the chat stays a chat
    card.classList.add("folded");
    const more = document.createElement("button"); more.className = "more link"; more.textContent = "Show full draft";
    more.onclick = () => { const f = card.classList.toggle("folded"); more.textContent = f ? "Show full draft" : "Show less"; };
    card.appendChild(more);
  }
  if (sources?.length) { const src = document.createElement("div"); src.className = "sources"; src.textContent = "From: " + sources.join(" · "); card.appendChild(src); }
  el.appendChild(card);
}
function renderPlan(el, pl) {
  const card = document.createElement("div"); card.className = "plan";
  const row = (label, text, cls) => { if (!text) return; const d = document.createElement("div"); d.className = "plan-row " + (cls || ""); const l = document.createElement("span"); l.className = "plan-label"; l.textContent = label; const t = document.createElement("span"); t.textContent = text; d.append(l, t); card.appendChild(d); };
  const head = (t) => { const h = document.createElement("h4"); h.textContent = t; card.appendChild(h); };
  row("Customer", pl.customer); row("Objective", pl.objective);
  head("Open with your PPP");
  row("Purpose", pl.purpose, "say"); row("Process", pl.process, "say"); row("Payoff", pl.payoff, "say"); row("Check", pl.check, "say");
  if (pl.ben_duffy?.length) { head("Your Ben Duffy"); pl.ben_duffy.forEach(b => { row("They may ask", b.question, "say"); row("My answer", b.answer); }); }
  head("Show Credibility");
  row("Propriety", pl.propriety); row("Competence", pl.competence); row("Commonality", pl.commonality); row("Intent", pl.intent);
  head("Watch for"); row("Signals", pl.watch_for);
  if (pl.gaps?.length) { head("Still to decide"); row("Gaps", pl.gaps.join("; "), "gap"); }
  const copy = document.createElement("button"); copy.textContent = "Copy planner";
  copy.onclick = async () => {
    const text = planAsText(pl);
    try { await navigator.clipboard.writeText(text); copy.textContent = "Copied"; }
    catch (_) { const ta = document.createElement("textarea"); ta.value = text; ta.readOnly = true; ta.className = "plan-copy"; card.appendChild(ta); ta.select(); copy.textContent = "Select and copy below"; }
    setTimeout(() => { if (copy.textContent === "Copied") copy.textContent = "Copy planner"; }, 2000);
  };
  card.appendChild(copy);
  el.appendChild(card);
}
function retireCards() {
  chat.querySelectorAll(".options:not(.retired)").forEach(box => {
    box.classList.add("retired"); box.querySelectorAll(".opt").forEach(b => b.disabled = true);
    box.parentElement.querySelector(".order-status")?.remove();
  });
  activeCard = null;
}
function renderActivity(el, a, disabled) {
  retireCards();
  if (a.type === "open") return;
  const box = document.createElement("div"); box.className = "options " + a.type;
  const picked = [];
  const status = document.createElement("div"); status.className = "order-status";
  const statusText = document.createElement("span"); status.appendChild(statusText);
  (a.options || []).forEach(o => {
    const b = document.createElement("button"); b.className = "opt"; b.dataset.key = o.key;
    b.innerHTML = `<span class="k">${o.key}</span><span class="t"></span>`; b.querySelector(".t").textContent = o.text;
    b.disabled = disabled;
    b.onclick = () => {
      if (state.busy || box.classList.contains("retired")) return;
      if (a.type === "choice") { box.querySelectorAll(".opt").forEach(x => x.disabled = true); b.classList.add("picked"); sendText(o.key, `${o.key}. ${o.text}`); return; }
      if (b.classList.contains("picked")) return;
      picked.push(o.key); b.classList.add("picked"); b.querySelector(".k").textContent = picked.length;
      statusText.textContent = picked.length < a.options.length ? `Tap the next one (${picked.length} of ${a.options.length})` : "";
      if (picked.length === a.options.length) {
        box.querySelectorAll(".opt").forEach(x => x.disabled = true); status.hidden = true;
        sendText("order: " + picked.join(", "), picked.map((k, i) => `${i + 1}. ${a.options.find(x => x.key === k).text}`).join("\n"));
      }
    };
    box.appendChild(b);
  });
  box.reset = () => { picked.length = 0; box.querySelectorAll(".opt").forEach(x => { x.disabled = false; x.classList.remove("picked"); x.querySelector(".k").textContent = x.dataset.key; }); status.hidden = false; statusText.textContent = a.type === "order" ? `Tap the ${a.options.length} items in the right order` : ""; };
  if (a.type === "order" && !disabled) {
    statusText.textContent = `Tap the ${a.options.length} items in the right order`;
    const reset = document.createElement("button"); reset.className = "link"; reset.textContent = "Reset";
    reset.onclick = () => { if (state.busy) return; picked.length = 0; box.querySelectorAll(".opt").forEach(x => { x.classList.remove("picked"); x.querySelector(".k").textContent = x.dataset.key; }); statusText.textContent = `Tap the ${a.options.length} items in the right order`; };
    status.appendChild(reset);
  }
  el.appendChild(box); if (a.type === "order") el.appendChild(status);
  activeCard = disabled ? null : box;
}
function markCard(box, m) {
  box.querySelectorAll(".opt").forEach(b => {
    b.disabled = true;
    if (m.correct) { if (b.dataset.key === m.correct) b.classList.add("right"); else if (b.dataset.key === m.chosen) b.classList.add("wrong"); }
    if (m.correct_order) { const pos = m.chosen_order.indexOf(b.dataset.key); if (pos >= 0) b.classList.add(m.correct_order[pos] === b.dataset.key ? "right" : "wrong"); else b.querySelector(".k").textContent = m.correct_order.indexOf(b.dataset.key) + 1; }
  });
  box.classList.add("retired"); box.parentElement.querySelector(".order-status")?.remove();
  activeCard = null;
}
function showQuick(items) {
  $("#quick")?.remove();
  if (!items.length) return;
  const q = document.createElement("div"); q.id = "quick"; q.className = "quick";
  items.forEach(([label, fn]) => { const b = document.createElement("button"); b.textContent = label; b.onclick = fn; q.appendChild(b); });
  $("#composer").insertAdjacentElement("beforebegin", q);
}
function addScorecard(p) {
  const el = document.createElement("div"); el.className = "scorecard";
  let tot = 0, mx = 0, rows = "";
  p.steps.forEach((s, i) => {
    const sc = p.scores[s.id]; if (!sc) return; tot += sc.score; mx += sc.max_score;
    const pct = sc.max_score ? Math.round(100 * sc.score / sc.max_score) : 0;
    rows += `<tr><td>${i + 1}. ${s.title}</td><td style="width:120px"><div class="bar"><i style="width:${pct}%"></i></div></td><td class="r">${sc.score} / ${sc.max_score}</td></tr>`;
  });
  el.innerHTML = `<h3>Scorecard · ${tot} / ${mx}</h3><table>${rows}</table>`;
  const again = document.createElement("button"); again.className = "primary"; again.textContent = "Run it again with new questions";
  again.onclick = () => cmd("restart"); el.appendChild(again);
  const prep = document.createElement("button"); prep.textContent = "Prepare for a real meeting"; prep.style.marginLeft = "8px";
  prep.onclick = () => cmd("coach_start"); el.appendChild(prep);
  chat.appendChild(el); follow();
}
function renderProgress(p) {
  state.progress = p;
  const ol = $("#steps"); ol.innerHTML = "";
  let tot = 0, mx = 0;
  p.steps.forEach((s, i) => {
    const li = document.createElement("li");
    const sc = p.scores[s.id];
    if (i === p.step_index) li.className = "current";
    else if (sc) li.className = sc.passed ? "done" : "partial";
    li.innerHTML = `<span class="n">${i + 1}</span><span>${s.title}</span>` + (sc ? `<span class="sc">${sc.score}/${sc.max_score}</span>` : "");
    ol.appendChild(li);
    if (sc) { tot += sc.score; mx += sc.max_score; }
  });
  $("#score-total").textContent = `${tot} / ${mx}`;
  $("#score-pill").textContent = `${tot} / ${mx}`; $("#score-pill").hidden = false;
  const done = p.phase === "done";
  const coach = p.phase === "coach", reh = p.phase === "rehearsal", prep = coach || reh;
  $("#btn-repeat").disabled = done || prep; $("#btn-skip").disabled = done || prep; $("#btn-restart").disabled = false;
  $("#btn-repeat").hidden = prep; $("#btn-skip").hidden = prep;
  $("#btn-repeat").textContent = p.phase === "roleplay" ? "Repeat last line" : "Replay lesson";
  $("#btn-skip").textContent = p.phase === "roleplay" ? "Skip call" : "Skip step";
  $("#btn-coach").disabled = state.busy; $("#btn-coach").classList.toggle("on", prep);
  $("#btn-coach").textContent = !prep ? "Meeting prep" : !p.lesson_started ? "Start the lesson" : p.lesson_phase === "done" ? "Back to results" : "Back to lesson";
  $("#coach-bar").hidden = !coach;
  document.body.classList.toggle("prep", prep);      // meeting prep is a conversation: compact header, more room for chat
  $("#btn-plan").disabled = state.busy || !p.coach_turns; $("#btn-rehearse").disabled = state.busy || !p.coach_turns;
  $("#btn-plan").textContent = p.has_plan ? "Update my planner" : "Build my planner";
  $("#coach-sub").textContent = p.coach_turns ? "Ask me anything about this meeting. Build the planner or rehearse when you're ready." : "Bring a real meeting. I'll help you plan it with what you've learned.";
  $("#step-now").textContent = coach ? "Meeting prep" : reh ? `Rehearsal: ${p.persona?.name || "your customer"}` : p.step_id ? `Step ${p.step_index + 1} of ${p.step_total}: ${p.step_title}` : "Module complete";
  $("#bar-fill").style.width = `${Math.round(100 * p.step_index / p.step_total)}%`;
  const st = $("#streak"); st.hidden = (p.streak || 0) < 2; st.textContent = `🔥 ${p.streak} in a row`;
  const rp = p.phase === "roleplay" || reh;
  $("#persona").hidden = !rp;
  if (rp && p.persona) {
    $("#persona-initial").textContent = p.persona.name[0];
    $("#persona-name").textContent = p.persona.name; $("#persona-role").textContent = p.persona.role;
    $("#persona-sit").textContent = p.persona.situation.split(". ").slice(0, 2).join(". ").replace(/\.?$/, ".");
    $("#turns").textContent = `Turn ${p.turns_used} / ${p.max_turns}`;
  }
  const tapOnly = p.phase === "asked" && (p.activity_type === "choice" || p.activity_type === "order");
  input.placeholder = coach ? (p.coach_turns ? "Ask, paste a draft, or say “shorter”…" : "Describe your meeting, ask for a draft, or paste your notes…") : p.phase === "done" ? "Module complete" : rp ? "Speak to the customer…" : tapOnly ? "Tap an option, or ask a question…" : "Type or speak your answer…";
  input.disabled = p.phase === "done"; $("#btn-mic").disabled = p.phase === "done" || state.busy; $("#btn-send").disabled = p.phase === "done" || state.busy;
}
const pause = (ms) => new Promise(r => setTimeout(r, ms));
async function playMessages(msgs) {
  showQuick([]);
  const gen = ++playGen;
  playQueue = msgs.slice();
  if (!$("#tts").checked || !synth) setStatus("speaking", "Tap Stop to jump to the question");
  while (playQueue && playQueue.length) {
    const m = playQueue.shift();
    const customer = m.kind === "customer";
    Avatar.persona(customer ? "customer" : "coach", customer ? (m.speaker || "Customer") : "Facilitator");
    $("#stage-line").textContent = customer ? `${m.speaker || "Customer"} is speaking` :
      m.kind === "feedback" ? (m.passed ? "Nice one!" : "Here's my feedback") : m.kind === "coach" ? "Your coach" : m.kind === "plan" ? "Your planner is ready" : m.kind === "hint" ? "Quick coaching tip" : m.kind === "info" ? "One sec" : m.kind === "retry" ? "Try again" :
      m.kind === "activity" ? (m.label || "Your turn") : m.kind === "answer" ? "Good question" : stepTitle(m.step_id) || "Teaching";
    $("#stage-sub").textContent = m.kind === "teach" && m.beats > 1 ? `${m.beat} of ${m.beats}` : "";
    if (m.kind === "feedback") Avatar.set(m.passed ? "happy" : "idle");
    const el = addMsg(m);
    playCurrent = { el, text: m.text };
    if (m.kind === "activity" && m.activity.type !== "open") { await speak(m.text); }
    else { await speak(m.text, el.reveal, m.lang); if (gen === playGen) el.reveal(m.text.length); }
    if (gen !== playGen) return;                 // stopped or superseded: stopSpeaking already flushed the rest
    await pause(!$("#tts").checked || !synth ? (m.kind === "teach" ? 500 : 250) : 150);
    if (gen !== playGen) return;
  }
  playQueue = null; playCurrent = null;
  afterPlay();
}
function afterPlay({ noMic = false } = {}) {
  const p = state.progress;
  follow();
  if (p?.phase === "done") { if (!chat.querySelector(".scorecard")) addScorecard(p); setStatus("idle", "Module complete"); return; }
  const auto = !noMic && $("#handsfree").checked && !listening;
  if (p?.phase === "asked") {
    const tap = p.activity_type === "choice" || p.activity_type === "order";
    showQuick([["Repeat question", () => cmd("repeat_question")], [tap ? "I don't know" : "Hint", () => cmd("hint")], ["Skip", () => cmd("skip")]]);
    if (auto) toggleMic();
    if (!listening) setStatus("yourturn", tap ? "Tap your answer, or say the letter" : "Type or speak your answer");
  } else if (p?.phase === "coach") {
    const ask = (t) => () => sendText(t);
    showQuick(p.coach_turns ? [["Help me write my PPP", ask("Help me write the Purpose, Process and Payoff for this meeting.")],
      ["What might they be worried about?", ask("What concerns might this customer have about the meeting? Help me build my Ben Duffy.")],
      ["How do I show credibility?", ask("How should I show Propriety, Competence, Commonality and Intent in this meeting?")]]
      : [["Discovery questions for a CFO", ask("Give me discovery questions for a first meeting with a CFO at a mid-size bank.")],
         ["They say we're too expensive", ask("My customer says our price is too high and a competitor is cheaper. How do I respond?")],
         ["Write a PPP", ask("Write me a PPP for a first meeting with a new prospect.")],
         ["Negotiating with procurement", ask("I'm about to negotiate with procurement and they are a hard bargainer. Help me prepare.")]]);
    if (auto) toggleMic();
    if (!listening) setStatus("yourturn", p.coach_turns ? "Ask your coach, or build your planner" : "Describe your meeting, ask for a draft, or paste one");
  } else if (p?.phase === "rehearsal") {
    showQuick([["Teach me", () => cmd("coach_hint")]]);
    if (auto) toggleMic();
    if (!listening) setStatus("yourturn", "Speak to the customer");
  } else {
    if (auto && p?.phase === "roleplay") toggleMic();
    if (p?.phase === "roleplay") showQuick([["Repeat last line", () => cmd("repeat_question")], ["Teach me", () => cmd("hint")]]);
    if (!listening) setStatus("yourturn", p?.phase === "roleplay" ? "Speak to the customer" : "");
  }
  follow();
}
function setBusy(b, label) {
  state.busy = b; const fin = state.progress?.phase === "done";
  $("#btn-send").disabled = b || fin; $("#btn-mic").disabled = b || fin; $("#btn-hint").disabled = b; $("#btn-endcall").disabled = b;
  ["#btn-repeat", "#btn-skip", "#btn-restart"].forEach(id => { $(id).disabled = b || !state.sessionId || (fin && id !== "#btn-restart"); });
  $("#btn-coach").disabled = b || !state.sessionId;
  ["#btn-plan", "#btn-rehearse"].forEach(id => { $(id).disabled = b || !state.progress?.coach_turns; }); $("#btn-newmeeting").disabled = b;
  chat.classList.toggle("busy", b);
  if (b) { setStatus("thinking", label || "Thinking…"); $("#stage-line").textContent = label || "Let me think about that…"; const t = document.createElement("div"); t.className = "typing"; t.id = "typing"; t.innerHTML = "<i></i><i></i><i></i>"; chat.appendChild(t); chat.scrollTop = chat.scrollHeight; }
  else { $("#typing")?.remove(); }
}

// ---------- API
async function api(path, body) {
  // Relative URL so the app also works when served under a subpath such as /poc/csp-trainer/
  const r = await fetch(path.replace(/^\//, ""), { method: body ? "POST" : "GET", headers: { "Content-Type": "application/json" }, body: body ? JSON.stringify(body) : undefined });
  if (!r.ok) throw new Error(r.status === 404 ? "This session has expired. Tap Restart to begin again." : await r.text());
  return r.json();
}
function showApp() { $("#start-card").hidden = true; $("#stage").hidden = false; $("#chat").hidden = false; $("#composer").hidden = false; $("#progress-bar").hidden = false; }
async function start(mode) {
  mode = mode === "coach" ? "coach" : "lesson";
  $("#btn-start").disabled = true; $("#btn-start-coach").disabled = true;
  let name = $("#learner-name").value.trim(); name = name.charAt(0).toUpperCase() + name.slice(1);
  showApp();                                    // switch screens at once; don't wait on the network
  chat.innerHTML = ""; lastStepId = null;
  Avatar.set("happy"); $("#stage-line").textContent = name ? `Hi ${name}!` : "Hi there!"; $("#stage-sub").textContent = mode === "coach" ? "Setting up meeting prep…" : "Getting your first lesson ready…";
  setBusy(true, "Getting ready…");
  try {
    if (!state.moduleId) { const mods = await api("/api/modules"); state.moduleId = mods[0].id; }
    const res = await api("/api/session", { module_id: state.moduleId, learner_name: name || null, mode });
    state.sessionId = res.session_id; try { localStorage.setItem("trainer.session", res.session_id); } catch (_) {}
    setBusy(false); renderProgress(res.progress); await playMessages(res.messages);
  } catch (e) { setBusy(false); addMsg({ role: "bot", kind: "info", text: "Couldn't start: " + e.message }); $("#btn-start").disabled = false; $("#btn-start-coach").disabled = false; }
}
function retryCard() {   // a failed send must not leave the tapped card dead
  const box = [...chat.querySelectorAll(".options:not(.retired)")].pop(); if (box?.reset) box.reset();
}
async function sendText(text, display) {
  if (!text || state.busy) return;
  if (listening) rec.stop();
  stopSpeaking(true); showQuick([]);
  addMsg({ role: "user", text: display || text });
  const p = state.progress;
  const slow = p && (p.phase === "roleplay" || p.activity_type === "open");
  setBusy(true, p?.phase === "coach" ? "Thinking about your meeting…" : ["roleplay", "rehearsal"].includes(p?.phase) ? `${p.persona?.name?.split(" ")[0] || "The customer"} is thinking…` : slow ? "Reading your answer…" : "Checking…");
  try { const res = await api(`/api/session/${state.sessionId}/message`, { text }); setBusy(false); renderProgress(res.progress); await playMessages(res.messages); }
  catch (e) { setBusy(false); addMsg({ role: "bot", kind: "info", text: "Something went wrong: " + e.message + " Your answer wasn't sent. Try again." }); retryCard(); afterPlay({ noMic: true }); }
}
async function send() {
  const text = input.value.trim(); if (!text || state.busy) return;
  input.value = ""; autosize();
  await sendText(text); input.focus();
}
async function cmd(c) {
  if (state.busy) return; stopSpeaking(true); showQuick([]); setBusy(true, c === "coach_plan" ? "Writing your planner…" : c === "coach_rehearse" ? "Setting up your customer…" : c === "end_call" || c === "coach_end_call" ? "Scoring your call…" : c === "hint" && state.progress?.phase === "roleplay" ? "Pausing the role-play…" : "One moment…");
  try { const res = await api(`/api/session/${state.sessionId}/command`, { cmd: c }); setBusy(false); if (c === "restart") { chat.innerHTML = ""; lastStepId = null; activeCard = null; } renderProgress(res.progress); await playMessages(res.messages); }
  catch (e) { setBusy(false); addMsg({ role: "bot", kind: "info", text: e.message }); afterPlay({ noMic: true }); }
}
function autosize() { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 160) + "px"; }

// ---------- avatar
Avatar.mount($("#avatar-big"), "Facilitator");

// ---------- wiring
$("#btn-start").onclick = () => start("lesson");
$("#btn-send").onclick = () => { if (talking() && !input.value.trim()) stopSpeaking(); else send(); };
$("#btn-mic").onclick = toggleMic;
$("#learner-name").addEventListener("keydown", (e) => { if (e.key === "Enter") start("lesson"); });
$("#btn-stop").onclick = () => stopSpeaking();
// Typing while the coach talks means "I want to answer": stop the voice, keep the text.
input.addEventListener("input", () => { if (talking()) stopSpeaking(); });
$("#btn-latest").onclick = () => follow(true);
function ask(title, body, okLabel) {
  // In-page confirm: window.confirm() is blocked in embedded browsers and iframes, which made Restart look dead.
  return new Promise(res => {
    $("#dialog-title").textContent = title; $("#dialog-body").textContent = body; $("#dialog-ok").textContent = okLabel;
    const d = $("#dialog"); d.hidden = false; $("#dialog-ok").focus();
    const close = (v) => { d.hidden = true; d.onclick = null; document.removeEventListener("keydown", onKey, true); res(v); };
    const onKey = (e) => { if (e.key === "Escape") { e.stopPropagation(); close(false); } };
    document.addEventListener("keydown", onKey, true);
    $("#dialog-ok").onclick = () => close(true); $("#dialog-cancel").onclick = () => close(false);
    d.onclick = (e) => { if (e.target === d) close(false); };
  });
}
$("#btn-repeat").onclick = () => { if (state.sessionId) cmd(state.progress?.phase === "roleplay" ? "repeat_question" : "repeat"); };
$("#btn-skip").onclick = async () => {
  if (!state.sessionId || state.busy) return;
  if (state.progress?.phase === "roleplay" && !(await ask("Skip the practice call?", "You'll get no score for it and move to the last step.", "Skip call"))) return;
  cmd("skip");
};
const inRehearsal = () => state.progress?.phase === "rehearsal";
$("#btn-hint").onclick = () => cmd(inRehearsal() ? "coach_hint" : "hint");
$("#btn-coach").onclick = () => { if (!state.sessionId) return; cmd(["coach", "rehearsal"].includes(state.progress?.phase) ? "coach_end" : "coach_start"); };
$("#btn-plan").onclick = () => cmd("coach_plan");
$("#btn-rehearse").onclick = () => cmd("coach_rehearse");
$("#btn-newmeeting").onclick = async () => { if (state.busy) return; if (!state.progress?.coach_turns || await ask("Start on a different meeting?", "This clears the current meeting prep and planner. Your lesson progress is kept.", "New meeting")) cmd("coach_new"); };
$("#btn-start-coach").onclick = () => start("coach");
$("#btn-endcall").onclick = async () => { if (state.busy) return; if (await ask("End the call?", "I'll score your call against the Relating protocol and give you feedback.", "End call")) cmd(inRehearsal() ? "coach_end_call" : "end_call"); };
$("#btn-restart").onclick = async () => {
  if (!state.sessionId || state.busy) return;
  stopSpeaking(true);
  if (await ask("Restart the module?", "Your score and progress are cleared. You start again at step 1 with fresh questions.", "Restart")) cmd("restart");
  else afterPlay({ noMic: true });
};
function syncToggles() {
  const v = $("#tts").checked, h = $("#handsfree").checked;
  $("#btn-voice").textContent = v ? "🔊" : "🔇"; $("#btn-voice").setAttribute("aria-pressed", v); $("#btn-voice").title = v ? "Voice is on. Tap to mute." : "Voice is off. Tap to turn on.";
  $("#btn-hf").setAttribute("aria-pressed", h); $("#btn-hf").classList.toggle("on", h);
  try { localStorage.setItem("trainer.prefs", JSON.stringify({ v, h })); } catch (_) {}
}
try { const pr = JSON.parse(localStorage.getItem("trainer.prefs") || "null"); if (pr) { $("#tts").checked = pr.v; $("#handsfree").checked = pr.h; } } catch (_) {}
$("#btn-voice").onclick = () => { $("#tts").checked = !$("#tts").checked; $("#tts").onchange(); };
$("#btn-hf").onclick = () => {
  if (!rec) { addMsg({ role: "bot", kind: "info", text: "Hands-free needs speech recognition. Use Chrome or Edge." }); return; }
  $("#handsfree").checked = !$("#handsfree").checked; syncToggles();
};
$("#handsfree").onchange = syncToggles;
syncToggles();
$("#tts").onchange = () => { syncToggles(); if (!$("#tts").checked && (playQueue || synth?.speaking)) stopSpeaking(); };
input.addEventListener("input", () => { autosize(); if (playQueue || synth?.speaking) stopSpeaking(); });   // typing interrupts the bot
input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); } });
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && (playQueue || synth?.speaking)) stopSpeaking(); });
async function resume(sid) {
  const res = await api(`/api/session/${sid}`);
  state.sessionId = sid; state.moduleId = res.progress.module_id;
  showApp(); chat.innerHTML = ""; lastStepId = null; state.progress = res.progress;
  const lastAct = res.progress.phase === "asked" ? res.messages.map(m => m.kind).lastIndexOf("activity") : -1;
  res.messages.forEach((m, i) => { addMsg(m, { instant: i !== lastAct || m.kind !== "activity" }); });
  if (lastAct >= 0 && res.messages.slice(lastAct + 1).some(m => m.role === "user" || m.kind === "feedback")) activeCard = null;
  renderProgress(res.progress); afterPlay(); chat.scrollTo({ top: chat.scrollHeight, behavior: "instant" }); input.focus();
}
(async () => {
  let sid = null; try { sid = localStorage.getItem("trainer.session"); } catch (_) {} if (!sid) return;
  try {
    const res = await api(`/api/session/${sid}`);
    if (res.progress.phase === "done") return;
    const b = document.createElement("button"); b.textContent = ["coach", "rehearsal"].includes(res.progress.phase) ? "Resume your meeting prep" : `Resume previous session (step ${res.progress.step_index + 1} of ${res.progress.step_total})`;
    b.onclick = () => resume(sid); $("#btn-start").insertAdjacentElement("afterend", b);
  } catch (_) { try { localStorage.removeItem("trainer.session"); } catch (_) {} }
})();
api("/api/modules").then(m => { state.moduleId = m[0].id; $("#module-title").textContent = m[0].short_title; $("#start-module").textContent = m[0].title; }).catch(() => {});
