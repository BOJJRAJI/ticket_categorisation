/* Ticket Resolver — front-end. All CSV content is rendered with textContent (never innerHTML). */

const $ = (sel, root = document) => root.querySelector(sel);

function el(tag, props = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k === 'class') n.className = v;
    else if (k === 'text') n.textContent = v;
    else if (k.startsWith('on')) n.addEventListener(k.slice(2), v);
    else if (v === true) n.setAttribute(k, '');
    else n.setAttribute(k, v);
  }
  for (const kid of kids.flat()) {
    if (kid == null || kid === false) continue;
    n.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  }
  return n;
}

const ICONS = {
  sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.9 4.9l1.4 1.4m11.4 11.4l1.4 1.4M2 12h2m16 0h2M4.9 19.1l1.4-1.4m11.4-11.4l1.4-1.4"/>',
  moon: '<path d="M21 12.8A9 9 0 1111.2 3a7 7 0 009.8 9.8z"/>',
  eye: '<path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>',
  eyeoff: '<path d="M3 3l18 18M10.6 10.6a3 3 0 004.2 4.2M9.9 5.2A10.4 10.4 0 0112 5c6.4 0 10 7 10 7a17 17 0 01-3.2 4M6.3 6.3C3.6 8.1 2 12 2 12s3.6 7 10 7c1.6 0 3-.4 4.3-1"/>',
  check: '<path d="M5 12.5l4.5 4.5L19 7"/>',
  x: '<path d="M6 6l12 12M18 6L6 18"/>',
  file: '<path d="M14 3H7a2 2 0 00-2 2v14a2 2 0 002 2h10a2 2 0 002-2V8z"/><path d="M14 3v5h5M9 13h6M9 17h4"/>',
  up: '<path d="M18 15l-6-6-6 6"/>',
  down: '<path d="M6 9l6 6 6-6"/>',
  chevron: '<path d="M9 6l6 6-6 6"/>',
  edit: '<path d="M12 20h9M16.5 3.5a2.1 2.1 0 013 3L7 19l-4 1 1-4z"/>',
  flag: '<path d="M4 22V4m0 0h13l-2 4 2 4H4"/>',
  inbox: '<path d="M22 12h-6l-2 3h-4l-2-3H2"/><path d="M5.5 5.1L2 12v6a2 2 0 002 2h16a2 2 0 002-2v-6l-3.5-6.9A2 2 0 0016.8 4H7.2a2 2 0 00-1.7 1.1z"/>',
  review: '<path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  alert: '<path d="M12 9v4m0 4h.01M10.3 3.9L1.8 18a2 2 0 001.7 3h17a2 2 0 001.7-3L13.7 3.9a2 2 0 00-3.4 0z"/>',
  ticket: '<path d="M3 9a2 2 0 002-2V5h14v2a2 2 0 000 4v2a2 2 0 000 4v2H5v-2a2 2 0 00-2-2z"/>',
  mail: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 7l9 6 9-6"/>',
  dollar: '<path d="M12 2v20M17 6.5C17 4.6 14.8 3 12 3S7 4.6 7 6.5 9.2 10 12 10s5 1.5 5 3.5S14.8 17 12 17s-5-1.6-5-3.5"/>',
};
function icon(name, size = 18) {
  const s = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  s.setAttribute('width', size); s.setAttribute('height', size); s.setAttribute('viewBox', '0 0 24 24');
  s.setAttribute('fill', 'none'); s.setAttribute('stroke', 'currentColor'); s.setAttribute('stroke-width', '2.2');
  s.setAttribute('stroke-linecap', 'round'); s.setAttribute('stroke-linejoin', 'round'); s.setAttribute('aria-hidden', 'true');
  s.innerHTML = ICONS[name] || '';
  return s;
}

const OUTCOMES = {
  acknowledged_prompt_issue: { label: 'Prompt issue acknowledged', tone: 'warn', icon: 'edit', ready: true },
  acknowledged_qa_error: { label: 'QA error acknowledged', tone: 'violet', icon: 'flag', ready: true },
  resolved_instructor_issue: { label: 'Resolved · report stands', tone: 'ok', icon: 'check', ready: true },
  resolved_instructor_misunderstanding: { label: 'Resolved · clarified', tone: 'ok', icon: 'check', ready: true },
  needs_human_review: { label: 'Needs review', tone: 'slate', icon: 'review', ready: false },
  already_responded: { label: 'Already answered', tone: 'info', icon: 'inbox', ready: false },
};
const OUT_COLS_FALLBACK = ['ticket_understanding', 'existing_response_check', 'report_evidence', 'transcript_check', 'prompt_analysis', 'outcome', 'resolution_reason', 'response_to_instructor', 'close_ticket', 'resolver_detail'];

const S = {
  config: null,
  token: '', tokenState: 'idle', accessCode: '',
  fileName: '', fileSize: 0, columns: [], items: [],
  opts: { onlyQa: true, skipDone: true, limit: '', concurrency: 3 },
  queue: [], running: false, paused: false, stopped: false, controllers: new Set(),
  startedAt: 0, elapsedBase: 0, timer: null,
  filter: 'all', search: '', selected: null, tab: 'reply',
};

/* ---------- helpers ---------- */
const col = (name) => (S.config?.columns || {})[name] || '';
const rowValue = (row, name) => String(row[col(name)] ?? '').trim();
const fmtMoney = (n) => (n == null ? '—' : n < 0.01 ? '<$0.01' : `$${n < 1 ? Number(n.toFixed(3)) : n.toFixed(2)}`);
const fmtTime = (s) => { s = Math.round(s); return s >= 60 ? `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, '0')}s` : `${s}s`; };
const closeLabel = (c) => String(c || '').replace(/^no - /, 'No · ').replace(/^yes$/, 'Yes').replace(/^review$/, 'Reviewer decides');
const isReady = (it) => !!(it.result && (it.result.response_to_instructor || '').trim());
const raf = (() => { let p = false; return (fn) => { if (p) return; p = true; requestAnimationFrame(() => { p = false; fn(); }); }; })();

function toast(message, kind = '', title = '') {
  const t = el('div', { class: `toast ${kind}` }, el('div', {}, title && el('b', { text: title }), message));
  $('#toasts').append(t);
  setTimeout(() => { t.style.transition = 'opacity .3s'; t.style.opacity = '0'; setTimeout(() => t.remove(), 300); }, kind === 'bad' ? 9000 : 4500);
}

/* ---------- theme ---------- */
function paintTheme() {
  const dark = document.documentElement.getAttribute('data-theme') === 'dark';
  const b = $('#themeBtn'); b.replaceChildren(icon(dark ? 'sun' : 'moon', 18));
}
$('#themeBtn').addEventListener('click', () => {
  const next = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
  document.documentElement.setAttribute('data-theme', next);
  try { localStorage.setItem('tr.theme', next); } catch (e) { /* storage may be blocked */ }
  paintTheme();
});

/* ---------- server config ---------- */
async function loadConfig() {
  try {
    const r = await fetch('/api/config');
    S.config = await r.json();
  } catch (e) {
    S.config = { model: '?', columns: {}, departments: [], outcome_columns: OUT_COLS_FALLBACK, only_category: '' };
    toast('Could not reach the server. Is it running?', 'bad', 'Offline');
  }
  const c = S.config;
  $('#accessWrap').hidden = !c.access_required;
  const pills = $('#serverPills'); pills.replaceChildren(
    el('span', { class: 'pill', title: 'Model used for the analysis' }, 'Model · ', (c.model || '').split('/').pop()),
    el('span', { class: `pill ${c.openrouter_configured ? 'ok' : 'bad'}` }, c.openrouter_configured ? 'LLM key ready' : 'LLM key missing'),
    el('span', { class: `pill ${c.elevenlabs_configured ? 'ok' : ''}`, title: 'ElevenLabs Scribe checks the real recording' }, c.elevenlabs_configured ? 'Audio check on' : 'Audio check off'),
  );
  $('#qaHint').textContent = c.only_category ? `Category “${c.only_category}”` : 'Uses the Zoho category';
}

/* ---------- token ---------- */
function setTokenStatus(state, text) {
  S.tokenState = state;
  const dot = $('#tokenStatus .dot'); dot.className = 'dot ' + ({ ok: 'ok', bad: 'bad', busy: 'busy', warn: 'warn' }[state] || '');
  $('#tokenStatus span:last-child').textContent = text;
  $('#cardConnect').classList.toggle('done', state === 'ok');
  refreshRunUi();
}
const authHeaders = () => ({ 'Content-Type': 'application/json', ...(S.accessCode ? { 'X-Access-Code': S.accessCode } : {}) });

async function verifyToken() {
  if (!S.token) { setTokenStatus('warn', 'Paste the token first'); return; }
  setTokenStatus('busy', 'Checking with the platform…');
  try {
    const r = await fetch('/api/token/check', { method: 'POST', headers: authHeaders(), body: JSON.stringify({ token: S.token }) });
    if (r.status === 401) { setTokenStatus('warn', 'This deployment needs its access code'); $('#access').focus(); return; }
    const j = await r.json();
    setTokenStatus(j.valid === true ? 'ok' : j.valid === false ? 'bad' : 'warn', j.message);
  } catch (e) { setTokenStatus('warn', 'Could not reach the server'); }
}
$('#token').addEventListener('input', (e) => {
  S.token = e.target.value.trim();
  try { sessionStorage.setItem('tr.token', S.token); } catch (err) { /* ignore */ }
  setTokenStatus('idle', S.token ? 'Not checked yet' : 'Not checked yet');
});
$('#token').addEventListener('change', () => { if (S.token) verifyToken(); });
$('#access').addEventListener('input', (e) => { S.accessCode = e.target.value; try { sessionStorage.setItem('tr.access', S.accessCode); } catch (err) { /* ignore */ } });
$('#verifyBtn').addEventListener('click', verifyToken);
$('#tokenEye').addEventListener('click', () => {
  const i = $('#token'); const show = i.type === 'password';
  i.type = show ? 'text' : 'password'; $('#tokenEye').replaceChildren(icon(show ? 'eyeoff' : 'eye', 17));
});
$('#tokenEye').replaceChildren(icon('eye', 17));

/* ---------- CSV ---------- */
const dz = $('#dropzone');
['dragenter', 'dragover'].forEach((ev) => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.add('drag'); }));
['dragleave', 'drop'].forEach((ev) => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.remove('drag'); }));
dz.addEventListener('drop', (e) => { const f = e.dataTransfer?.files?.[0]; if (f) readFile(f); });
$('#file').addEventListener('change', (e) => { const f = e.target.files?.[0]; if (f) readFile(f); e.target.value = ''; });

function readFile(file) {
  const err = $('#fileErr'); err.hidden = true;
  if (!/\.csv$/i.test(file.name) && !/csv|text\/plain/.test(file.type)) { showFileError('That does not look like a CSV file.'); return; }
  const reader = new FileReader();
  reader.onload = () => loadCsvText(String(reader.result), file.name, file.size);
  reader.onerror = () => showFileError('Could not read that file.');
  reader.readAsText(file, 'utf-8');
}
function showFileError(msg) { const e = $('#fileErr'); e.textContent = msg; e.hidden = false; }

function loadCsvText(text, name, size = text.length) {
  const parsed = Papa.parse(text.replace(/^﻿/, ''), { header: true, skipEmptyLines: 'greedy' });
  const rows = parsed.data.filter((r) => Object.values(r).some((v) => String(v ?? '').trim() !== ''));
  const columns = (parsed.meta.fields || []).map((f) => f);
  if (!rows.length || !columns.length) { showFileError('No rows found in that file.'); return; }
  S.fileName = name; S.fileSize = size; S.columns = columns;
  const outCols = S.config.outcome_columns || OUT_COLS_FALLBACK;
  S.items = rows.map((row, idx) => {
    for (const k of Object.keys(row)) row[k] = row[k] == null ? '' : String(row[k]);
    const item = { idx, row, id: rowValue(row, 'ticket') || row['Ticket ID'] || `#${idx + 1}`, status: 'idle', stage: '', result: null, seconds: 0, cost: null, error: '' };
    if (row.outcome && row.outcome.trim()) {
      item.result = Object.fromEntries(outCols.map((c) => [c, row[c] ?? '']));
      item.status = 'done'; item.fromFile = true;
    }
    return item;
  });
  S.selected = null; S.filter = 'all'; S.search = ''; $('#search').value = '';
  restoreSession();
  renderUpload(); applyScope(); renderAll();
  toast(`${S.items.length} tickets loaded from ${name}.`, 'ok');
}

function colsCheck() {
  const need = [['text', 'Ticket text'], ['eval', 'Evaluation ID'], ['department', 'Department']];
  const opt = [['session', 'Session ID'], ['category', 'Zoho category']];
  const has = (k) => S.columns.includes(col(k));
  return { need: need.map(([k, l]) => ({ k, l, ok: has(k), name: col(k) })), opt: opt.map(([k, l]) => ({ k, l, ok: has(k), name: col(k) })) };
}

function renderUpload() {
  $('#dzWrap').hidden = true;
  const info = $('#fileInfo'); info.hidden = false; info.replaceChildren();
  const rows = S.items.length;
  const chk = colsCheck();
  const catCol = col('category');
  const cats = {}; const depts = {};
  for (const it of S.items) {
    const c = (catCol && it.row[catCol]) || 'Uncategorised'; cats[c] = (cats[c] || 0) + 1;
    const d = rowValue(it.row, 'department') || 'Unknown'; depts[d] = (depts[d] || 0) + 1;
  }
  const catTop = Object.entries(cats).sort((a, b) => b[1] - a[1]).slice(0, 4);
  const mk = (c) => el('div', { class: `check ${c.ok ? 'ok' : 'bad'}` }, icon(c.ok ? 'check' : 'x', 15), `${c.l}`, el('span', { style: 'color:var(--faint)' }, ` · ${c.name}`));
  info.append(
    el('div', { class: 'file-head' },
      el('span', { class: 'ficon' }, icon('file', 20)),
      el('div', { style: 'min-width:0;flex:1' }, el('div', { class: 'file-name', text: S.fileName }), el('div', { class: 'file-meta', text: `${rows} tickets · ${S.columns.length} columns` })),
      el('button', { class: 'btn small ghost', type: 'button', onclick: clearFile }, 'Replace'),
    ),
    el('div', { class: 'checks' }, chk.need.map(mk), chk.opt.filter((c) => !c.ok).map((c) => el('div', { class: 'check', style: 'color:var(--faint)' }, icon('x', 15), `${c.l} not found (optional)`))),
    el('div', { class: 'mini-bars' }, catTop.map(([n, v]) => el('div', { class: 'mini-bar' }, el('span', { text: n }), el('span', { text: v }), el('div', { class: 'track' }, el('div', { class: 'fill', style: `width:${(v / rows) * 100}%` }))))),
    el('div', { class: 'pills', style: 'margin-top:0' }, Object.entries(depts).map(([d, n]) => {
      const has = (S.config.departments || []).includes(d);
      return el('span', { class: `pill ${has ? 'ok' : 'bad'}`, title: has ? 'Prompts available' : 'No prompts for this department yet; these go to review' }, `${d} · ${n}`);
    })),
  );
  if (chk.need.some((c) => !c.ok)) showFileError('This file is missing required columns, so tickets cannot be resolved. Check the column names above.');
  $('#cardUpload').classList.toggle('done', chk.need.every((c) => c.ok));
}
function clearFile() {
  if (S.running) return;
  S.items = []; S.fileName = ''; S.columns = [];
  $('#fileInfo').hidden = true; $('#dzWrap').hidden = false; $('#fileErr').hidden = true;
  $('#results').hidden = true; $('#cardUpload').classList.remove('done');
  closeDrawer(); refreshRunUi();
}

/* ---------- scope & options ---------- */
function applyScope() {
  const catCol = col('category'); const only = S.config.only_category;
  for (const it of S.items) {
    it.wanted = !(S.opts.onlyQa && catCol && only && it.row[catCol] !== only);
    it.inScope = it.wanted;
  }
}
const scopeItems = () => S.items.filter((it) => it.inScope);
const runnable = () => {
  const list = S.items.filter((it) => it.wanted && (!S.opts.skipDone || it.status !== 'done') && it.status !== 'running');
  const n = parseInt(S.opts.limit, 10);
  return n > 0 ? list.slice(0, n) : list;
};

$('#optQa').addEventListener('change', (e) => { S.opts.onlyQa = e.target.checked; applyScope(); renderAll(); });
$('#optSkip').addEventListener('change', (e) => { S.opts.skipDone = e.target.checked; refreshRunUi(); });
$('#optLimit').addEventListener('input', (e) => { S.opts.limit = e.target.value; refreshRunUi(); });
$('#optConc').addEventListener('input', (e) => { S.opts.concurrency = +e.target.value; $('#concHint').textContent = `${e.target.value} at a time`; });

function refreshRunUi() {
  const btn = $('#runBtn'); const row = $('#runRow'); const hint = $('#runHint');
  const ready = S.items.length > 0 && colsCheck().need.every((c) => c.ok);
  row.querySelectorAll('.extra').forEach((n) => n.remove());
  if (S.running) {
    btn.hidden = true;
    row.append(
      el('button', { class: 'btn extra', style: 'flex:1', type: 'button', onclick: pauseRun }, S.paused ? 'Pausing…' : 'Pause'),
      el('button', { class: 'btn danger extra', style: 'flex:1', type: 'button', onclick: stopRun }, 'Stop'),
    );
    hint.textContent = S.paused ? 'Finishing the tickets already in progress…' : 'Running. You can open any finished ticket while it works.';
    return;
  }
  btn.hidden = false;
  const todo = runnable().length;
  const anyPaused = S.items.some((it) => it.status === 'queued');
  btn.disabled = !(S.token && ready && todo > 0);
  btn.textContent = anyPaused ? `Resume · ${todo} left` : todo ? `Resolve ${todo} ticket${todo === 1 ? '' : 's'}` : S.items.length ? 'Nothing left to resolve' : 'Resolve tickets';
  if (!S.token) hint.textContent = 'Paste the platform token to begin.';
  else if (!S.items.length) hint.textContent = 'Upload your ticket CSV to continue.';
  else if (!ready) hint.textContent = 'The file is missing required columns.';
  else if (!todo) hint.textContent = 'Everything in scope already has an outcome. Untick “Skip finished tickets” to redo them.';
  else hint.textContent = `About ${fmtMoney(todo * 0.02)} · roughly ${Math.max(1, Math.ceil((todo * 50) / S.opts.concurrency / 60))} min at ${S.opts.concurrency} in parallel.`;
}

/* ---------- running ---------- */
class AccessError extends Error {}

async function streamResolve(item, signal) {
  const res = await fetch('/api/resolve', {
    method: 'POST', signal,
    headers: { ...authHeaders(), 'X-Eval-Token': S.token },
    body: JSON.stringify({ ticket: item.row, options: {} }),
  });
  if (!res.ok) {
    let detail = ''; try { detail = (await res.json()).detail; } catch (e) { /* not json */ }
    if (res.status === 401) throw new AccessError(detail);
    throw new Error(typeof detail === 'string' && detail ? detail : `The server answered ${res.status}.`);
  }
  const reader = res.body.getReader(); const dec = new TextDecoder(); let buf = ''; let final = null;
  for (;;) {
    const { value, done } = await reader.read(); if (done) break;
    buf += dec.decode(value, { stream: true }); let nl;
    while ((nl = buf.indexOf('\n')) >= 0) {
      const line = buf.slice(0, nl).trim(); buf = buf.slice(nl + 1); if (!line) continue;
      const ev = JSON.parse(line);
      if (ev.event === 'stage') { item.stage = ev.message; raf(renderRows); }
      else if (ev.event === 'result') final = ev;
      else if (ev.event === 'fatal') throw new Error(ev.message);
    }
  }
  if (!final) throw new Error('The connection closed before this ticket finished.');
  return final;
}

async function processItem(item) {
  item.status = 'running'; item.stage = 'Starting'; item.error = ''; raf(renderAll);
  const ctl = new AbortController(); S.controllers.add(ctl);
  try {
    let final;
    try { final = await streamResolve(item, ctl.signal); }
    catch (e) { if (e.name === 'AbortError' || e instanceof AccessError) throw e; await new Promise((r) => setTimeout(r, 1500)); final = await streamResolve(item, ctl.signal); }
    if (final.auth_error) {
      item.status = 'queued'; item.stage = '';
      S.queue.unshift(item.idx); S.paused = true;
      setTokenStatus('bad', 'Token expired. Paste a fresh one, then press Resume.');
      toast('The platform rejected the token. Paste a fresh one and press Resume; nothing was lost.', 'bad', 'Token expired');
      $('#token').focus();
      return;
    }
    item.result = final.result; item.seconds = final.seconds; item.cost = final.cost_usd; item.usage = final.usage; item.status = 'done'; item.stage = '';
    persistSession();
  } catch (e) {
    if (e.name === 'AbortError') { item.status = 'idle'; item.stage = ''; }
    else if (e instanceof AccessError) { item.status = 'queued'; item.stage = ''; S.queue.unshift(item.idx); S.paused = true; $('#accessWrap').hidden = false; toast('This deployment needs its access code.', 'bad'); }
    else { item.status = 'error'; item.error = e.message; item.stage = ''; }
  } finally { S.controllers.delete(ctl); raf(renderAll); }
}

async function worker() {
  while (!S.paused && !S.stopped) {
    const idx = S.queue.shift(); if (idx === undefined) return;
    await processItem(S.items[idx]);
  }
}

async function startRun() {
  if (S.running) return;
  if (S.tokenState === 'bad') toast('The last check said this token was rejected; trying anyway.', '', 'Heads up');
  const resuming = S.items.some((it) => it.status === 'queued');
  if (!resuming) {
    const picks = runnable(); if (!picks.length) return;
    S.queue = picks.map((it) => it.idx); picks.forEach((it) => { it.status = 'queued'; it.error = ''; });
    S.elapsedBase = 0;
  } else {
    S.queue = S.items.filter((it) => it.status === 'queued').map((it) => it.idx);
  }
  S.running = true; S.paused = false; S.stopped = false; S.startedAt = Date.now();
  clearInterval(S.timer); S.timer = setInterval(() => raf(renderStats), 1000);
  refreshRunUi(); renderAll();
  await Promise.all(Array.from({ length: S.opts.concurrency }, worker));
  S.elapsedBase += (Date.now() - S.startedAt) / 1000; clearInterval(S.timer);
  S.running = false;
  const left = S.items.filter((it) => it.status === 'queued').length;
  if (!S.paused && !S.stopped && !left) toast(`Finished: ${S.items.filter((x) => x.status === 'done').length} tickets have an outcome.`, 'ok', 'All done');
  S.paused = false; refreshRunUi(); renderAll();
}
function pauseRun() { S.paused = true; refreshRunUi(); }
function stopRun() {
  S.stopped = true; S.queue = [];
  S.controllers.forEach((c) => c.abort());
  S.items.forEach((it) => { if (it.status === 'queued') it.status = 'idle'; });
  refreshRunUi(); renderAll();
}
$('#runBtn').addEventListener('click', startRun);

/* ---------- persistence (this browser only) ---------- */
const sessionKey = () => `${S.fileName}|${S.items.length}|${S.items[0]?.id}`;
function persistSession() {
  try {
    const results = {};
    for (const it of S.items) if (it.status === 'done' && !it.fromFile) results[it.idx] = { result: it.result, seconds: it.seconds, cost: it.cost, usage: it.usage };
    localStorage.setItem('tr.session', JSON.stringify({ key: sessionKey(), results }));
  } catch (e) { /* quota or blocked: skip silently, the CSV download still works */ }
}
function restoreSession() {
  try {
    const saved = JSON.parse(localStorage.getItem('tr.session') || 'null');
    if (!saved || saved.key !== sessionKey()) return;
    let n = 0;
    for (const [idx, v] of Object.entries(saved.results)) {
      const it = S.items[+idx]; if (it && it.status !== 'done') { Object.assign(it, { result: v.result, seconds: v.seconds, cost: v.cost, usage: v.usage, status: 'done' }); n++; }
    }
    if (n) setTimeout(() => toast(`Restored ${n} results from your last session in this browser.`, '', 'Welcome back'), 400);
  } catch (e) { /* ignore */ }
}

/* ---------- rendering ---------- */
function outcomeBadge(it) {
  if (it.status === 'running') return el('span', { class: 'badge info' }, el('span', { class: 'spinner' }), 'Working');
  if (it.status === 'queued') return el('span', { class: 'badge idle' }, icon('clock', 13), 'Queued');
  if (it.status === 'error') return el('span', { class: 'badge bad' }, icon('alert', 13), 'Error');
  if (it.status === 'idle') return el('span', { class: 'badge idle' }, 'Not run');
  const m = OUTCOMES[it.result.outcome] || { label: it.result.outcome || 'Done', tone: 'slate', icon: 'check' };
  return el('span', { class: `badge ${m.tone}` }, icon(m.icon, 13), m.label);
}

function visibleItems() {
  const q = S.search.trim().toLowerCase();
  return scopeItems().filter((it) => {
    const r = it.result;
    if (S.filter === 'ready' && !isReady(it)) return false;
    if (S.filter === 'review' && !(r && r.outcome === 'needs_human_review')) return false;
    if (S.filter === 'pending' && !['idle', 'queued', 'running'].includes(it.status)) return false;
    if (S.filter === 'errors' && it.status !== 'error') return false;
    if (q) {
      const hay = [it.id, rowValue(it.row, 'department'), r?.ticket_understanding, r?.outcome, r?.response_to_instructor, it.row[col('text')]].join(' ').toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

function renderStats() {
  const sc = scopeItems(); const done = sc.filter((i) => i.status === 'done');
  const ready = sc.filter(isReady).length;
  const review = sc.filter((i) => i.result && i.result.outcome === 'needs_human_review').length;
  const cost = S.items.reduce((a, i) => a + (i.cost || 0), 0);
  const elapsed = S.elapsedBase + (S.running ? (Date.now() - S.startedAt) / 1000 : 0);
  const stat = (label, value, sub, ic, cls = '', vcls = '') => el('div', { class: `stat ${cls}` }, el('div', { class: 'label' }, icon(ic, 15), label), el('div', { class: `value ${vcls}` }, value, sub ? el('small', { text: ` ${sub}` }) : null));
  $('#stats').replaceChildren(
    stat('Tickets in scope', sc.length, S.items.length > sc.length ? `of ${S.items.length}` : '', 'ticket'),
    stat('Completed', done.length, `/ ${sc.length}`, 'check', '', ''),
    stat('Replies ready', ready, '', 'mail', 'hl', 'tone-ok'),
    stat('Needs review', review, '', 'review', '', review ? 'tone-warn' : ''),
    stat('Estimated spend', fmtMoney(cost), elapsed > 1 ? fmtTime(elapsed) : '', 'dollar'),
  );
  const prog = $('#progress'); const active = S.running || S.items.some((i) => i.status === 'queued' || i.status === 'running');
  prog.hidden = !active;
  if (active) {
    const running = S.items.filter((i) => i.status === 'running').length;
    const waiting = S.items.filter((i) => i.status === 'queued').length;
    const finishedNow = done.length;
    const all = finishedNow + running + waiting;
    $('#progressText').textContent = S.paused ? `Paused · ${finishedNow} of ${all} done` : `Resolving · ${finishedNow} of ${all} done · ${running} in progress`;
    $('#progressRight').textContent = elapsed > 1 ? fmtTime(elapsed) : '';
    $('#barFill').style.width = `${all ? (finishedNow / all) * 100 : 0}%`;
    $('#bar').classList.toggle('running', S.running && !S.paused);
  }
  $('#resultsSub').textContent = S.items.length > sc.length ? `${S.items.length - sc.length} other-category tickets hidden` : '';
}

function renderChips() {
  const sc = scopeItems();
  const counts = {
    all: sc.length, ready: sc.filter(isReady).length,
    review: sc.filter((i) => i.result && i.result.outcome === 'needs_human_review').length,
    pending: sc.filter((i) => ['idle', 'queued', 'running'].includes(i.status)).length,
    errors: sc.filter((i) => i.status === 'error').length,
  };
  const defs = [['all', 'All'], ['ready', 'Replies ready'], ['review', 'Needs review'], ['pending', 'Pending']];
  if (counts.errors) defs.push(['errors', 'Errors']);
  $('#chips').replaceChildren(...defs.map(([k, label]) => el('button', { class: `chip ${S.filter === k ? 'active' : ''}`, type: 'button', role: 'tab', 'aria-selected': S.filter === k, onclick: () => { S.filter = k; renderChips(); renderRows(); } }, label, el('span', { class: 'n', text: counts[k] }))));
}

function renderRows() {
  const tb = $('#rows'); const list = visibleItems();
  $('#empty').hidden = list.length > 0;
  tb.replaceChildren(...list.map((it) => {
    const r = it.result;
    const ask = r?.ticket_understanding ? r.ticket_understanding.replace(/\s*\[type:[^\]]*\].*$/s, '') : '';
    const preview = ask || String(it.row[col('text')] || '').slice(0, 220);
    const close = r?.close_ticket || '';
    const tr = el('tr', { 'data-idx': it.idx, class: S.selected === it.idx ? 'selected' : '', tabindex: 0, onclick: () => openDrawer(it.idx), onkeydown: (e) => { if (e.key === 'Enter') openDrawer(it.idx); } },
      el('td', {}, el('div', { class: 'tid', text: it.id }), el('div', { class: 'dept', text: rowValue(it.row, 'department') })),
      el('td', {}, outcomeBadge(it), it.status === 'running' && it.stage ? el('span', { class: 'stage', text: it.stage }) : null, it.status === 'error' ? el('span', { class: 'stage', style: 'color:var(--bad)', text: it.error }) : null),
      el('td', { class: 'col-ask' }, it.status === 'running' || (it.status === 'queued' && !preview) ? el('span', { class: 'skeleton', style: 'width:70%' }) : el('div', { class: `ask ${ask ? '' : 'faint'}`, text: preview })),
      el('td', {}, close ? el('span', { class: 't-num', text: closeLabel(close) }) : ''),
      el('td', { class: 't-num', text: it.seconds ? fmtTime(it.seconds) : '' }),
      el('td', { class: 'chev' }, icon('chevron', 16)),
    );
    return tr;
  }));
}

function renderAll() {
  const any = S.items.length > 0;
  $('#results').hidden = !any;
  if (!any) { refreshRunUi(); return; }
  renderStats(); renderChips(); renderRows(); refreshRunUi();
  if (S.selected != null && $('#drawer').classList.contains('open')) renderDrawer();
}
$('#search').addEventListener('input', (e) => { S.search = e.target.value; renderRows(); });

/* ---------- drawer ---------- */
const TABS = [['reply', 'Reply'], ['why', 'Why'], ['report', 'Report lines'], ['transcript', 'Transcript'], ['prompt', 'Prompt analysis'], ['ticket', 'Ticket'], ['raw', 'Raw']];
const lines = (t) => String(t || '').split(/\n+/).map((s) => s.trim()).filter(Boolean);
const para = (text) => lines(text).map((l) => el('p', { text: l }));

function openDrawer(idx) {
  S.selected = idx; S.tab = isReady(S.items[idx]) ? 'reply' : (S.items[idx].result ? 'why' : 'ticket');
  $('#drawer').classList.add('open'); $('#scrim').classList.add('open'); $('#drawer').setAttribute('aria-hidden', 'false');
  renderDrawer(); renderRows(); $('#drawer').focus({ preventScroll: true });
}
function closeDrawer() {
  S.selected = null; $('#drawer').classList.remove('open'); $('#scrim').classList.remove('open'); $('#drawer').setAttribute('aria-hidden', 'true'); renderRows();
}
function moveDrawer(delta) {
  const list = visibleItems(); const at = list.findIndex((i) => i.idx === S.selected); const next = list[at + delta];
  if (next) { S.selected = next.idx; S.tab = isReady(next) ? 'reply' : (next.result ? 'why' : 'ticket'); renderDrawer(); renderRows(); $('#dBody').scrollTop = 0; }
}
$('#scrim').addEventListener('click', closeDrawer);
$('#dClose').replaceChildren(icon('x', 18)); $('#dClose').addEventListener('click', closeDrawer);
$('#dPrev').replaceChildren(icon('up', 18)); $('#dPrev').addEventListener('click', () => moveDrawer(-1));
$('#dNext').replaceChildren(icon('down', 18)); $('#dNext').addEventListener('click', () => moveDrawer(1));
document.addEventListener('keydown', (e) => {
  if (!$('#drawer').classList.contains('open')) return;
  if (e.key === 'Escape') closeDrawer();
  else if (e.key === 'ArrowDown' && !/INPUT|TEXTAREA/.test(document.activeElement.tagName)) { e.preventDefault(); moveDrawer(1); }
  else if (e.key === 'ArrowUp' && !/INPUT|TEXTAREA/.test(document.activeElement.tagName)) { e.preventDefault(); moveDrawer(-1); }
});

async function copyText(text, okMsg) {
  try { await navigator.clipboard.writeText(text); toast(okMsg, 'ok'); }
  catch (e) {
    const t = el('textarea', { style: 'position:fixed;opacity:0' }); t.value = text; document.body.append(t); t.select();
    try { document.execCommand('copy'); toast(okMsg, 'ok'); } catch (err) { toast('Copy was blocked by the browser.', 'bad'); } t.remove();
  }
}
$('#dCopy').addEventListener('click', () => {
  const it = S.items[S.selected]; if (!it) return;
  if (isReady(it)) copyText(it.result.response_to_instructor, 'Reply copied.');
  else toast('There is no drafted reply for this ticket.', '');
});

function renderDrawer() {
  const it = S.items[S.selected]; if (!it) return;
  const r = it.result; const meta = r ? (OUTCOMES[r.outcome] || { label: r.outcome, tone: 'slate' }) : null;
  $('#dTitle').textContent = `Ticket ${it.id}`;
  $('#dMeta').replaceChildren(...[outcomeBadge(it), el('span', { text: rowValue(it.row, 'department') }), r?.close_ticket ? el('span', { text: `Close ticket: ${closeLabel(r.close_ticket)}` }) : null, it.seconds ? el('span', { text: fmtTime(it.seconds) }) : null].filter(Boolean));
  $('#dTabs').replaceChildren(...TABS.map(([k, label]) => el('button', { class: `tab ${S.tab === k ? 'active' : ''}`, type: 'button', role: 'tab', onclick: () => { S.tab = k; renderDrawer(); $('#dBody').scrollTop = 0; } }, label)));
  $('#dCopy').disabled = !isReady(it);
  const body = $('#dBody'); body.replaceChildren();
  body.append(...tabContent(it, S.tab).filter(Boolean));
}

function tabContent(it, tab) {
  const r = it.result;
  if (tab === 'ticket') return ticketTab(it);
  if (!r) return [el('div', { class: 'notice info' }, icon('clock', 18), it.status === 'running' ? `Working: ${it.stage || 'starting'}…` : 'This ticket has not been run yet.')];
  if (tab === 'reply') {
    if (!isReady(it)) return [
      el('div', { class: 'notice' }, icon('review', 18), el('div', {}, el('b', { text: 'No reply was drafted. ' }), 'The evidence was not strong enough to answer safely, so a person needs to decide.')),
      el('div', { class: 'panel' }, el('h4', { text: 'What stopped it' }), ...para(r.resolution_reason)),
    ];
    return [
      el('div', { class: 'reply', text: r.response_to_instructor }),
      el('div', { class: 'notice info' }, icon('alert', 18), 'Drafted by AI from the evidence in the other tabs. Read it before you send it.'),
      el('div', { class: 'panel' }, el('h4', { text: 'Their request, in short' }), el('p', { text: (r.ticket_understanding || '').replace(/\s*\[type:[^\]]*\].*$/s, '') })),
      el('div', { class: 'panel' }, el('h4', { text: 'Ticket status after sending' }), el('p', { text: closeLabel(r.close_ticket) || '—' })),
    ];
  }
  if (tab === 'why') return [
    el('div', { class: 'panel' }, el('h4', { text: 'Conclusion' }), ...para(r.resolution_reason)),
    r.existing_response_check ? el('div', { class: 'panel' }, el('h4', { text: 'Existing reply check' }), el('p', { text: r.existing_response_check })) : null,
    r.ticket_understanding ? el('div', { class: 'panel' }, el('h4', { text: 'How the ticket was understood' }), el('p', { text: r.ticket_understanding })) : null,
  ];
  if (tab === 'report') return reportTab(r);
  if (tab === 'transcript') return transcriptTab(r);
  if (tab === 'prompt') return promptTab(r);
  if (tab === 'raw') return [el('div', { class: 'panel' }, el('pre', { class: 'raw', text: JSON.stringify({ ...r, resolver_detail: safeJson(r.resolver_detail) }, null, 2) }))];
  return [];
}
function safeJson(s) { try { return JSON.parse(s); } catch (e) { return s; } }

function ticketTab(it) {
  const keys = [['Ticket ID', it.id], ['Department', rowValue(it.row, 'department')], ['Category', it.row[col('category')] || ''], ['Subject', it.row['Subject Name'] || ''], ['Topic', it.row['Topic Name'] || ''], ['Session type', it.row['Session Type'] || ''], ['Raised', it.row['Ticket Raised Time'] || ''], ['Evaluation ID', rowValue(it.row, 'eval')], ['Session ID', rowValue(it.row, 'session')]].filter(([, v]) => v);
  return [
    el('div', { class: 'panel' }, el('h4', { text: 'What the instructor wrote' }), el('div', { class: 'ticket-text', text: it.row[col('text')] || '' })),
    el('div', { class: 'panel' }, el('h4', { text: 'Details' }), el('dl', { class: 'kv' }, keys.flatMap(([k, v]) => [el('dt', { text: k }), el('dd', { text: v })]))),
  ];
}

function reportTab(r) {
  const ls = lines(r.report_evidence);
  if (!ls.length) return [el('div', { class: 'notice info' }, icon('inbox', 18), 'No report lines were matched for this ticket.')];
  return ls.map((l) => {
    const m = l.match(/^\[(\d+)\]\s+(.+?)\s+\((\d+(?:\.\d+)?)\/(\d+(?:\.\d+)?)\)\s+\|\s+(.*)$/s);
    if (!m) return el('div', { class: 'line-card' }, el('p', { text: l }));
    const [, id, path, score, max, text] = m;
    const [flag, dup] = text.split(/\s+\(same incident also flagged:/);
    return el('div', { class: 'line-card' },
      el('div', { class: 'head' }, el('span', { class: 'score', text: `Line ${id}` }), el('span', { text: path }), el('span', { class: 'score', text: `${score}/${max}` })),
      el('div', { class: 'quote', text: flag }),
      dup ? el('div', { class: 'dept', text: `Same incident also flagged under: ${dup.replace(/\)\s*$/, '')}` }) : null,
    );
  });
}

function transcriptTab(r) {
  const ls = lines(r.transcript_check);
  if (!ls.length) return [el('div', { class: 'notice info' }, icon('inbox', 18), 'No transcript check was needed for this ticket.')];
  const tone = { qa_confirmed: ['ok', 'Supports the report'], qa_contradicted: ['warn', 'Contradicts the report'], inconclusive: ['slate', 'Inconclusive'] };
  return ls.map((l) => {
    const m = l.match(/^\[(\d+)\]\s+(qa_confirmed|qa_contradicted|inconclusive)(?:\s+\(([^)]*)\))?:\s*(.*)$/s);
    if (!m) {
      const lid = (l.match(/^\[(\d+)\]/) || [])[1];
      return el('div', { class: 'line-card' }, el('div', { class: 'head' }, lid ? el('span', { class: 'score', text: `Line ${lid}` }) : null, el('span', { class: 'dept', text: 'Not checked against the transcript' })), el('p', { class: 'dept', text: l.replace(/^\[\d+\]\s*/, '') }));
    }
    const [, id, status, source, text] = m; const [t, label] = tone[status];
    return el('div', { class: 'line-card' }, el('div', { class: 'head' }, el('span', { class: 'score', text: `Line ${id}` }), el('span', { class: `badge ${t}`, text: label }), source ? el('span', { class: 'dept', text: `via ${source}` }) : null), el('p', { text }));
  });
}

function promptTab(r) {
  const ls = lines(r.prompt_analysis).filter((l) => !/^\[\d+\]\s+not run$/.test(l));
  if (!ls.length) return [el('div', { class: 'notice info' }, icon('inbox', 18), 'The QA prompt was not analysed for this ticket (an earlier step settled it, or it needed a reviewer first).')];
  return ls.map((l) => {
    const m = l.match(/^\[(\d+)\]\s+(.*)$/s); const id = m ? m[1] : ''; const parts = (m ? m[2] : l).split(/\s+\|\s+/);
    const head = parts.shift();
    return el('div', { class: 'line-card' },
      el('div', { class: 'head' }, el('span', { class: 'score', text: `Line ${id}` }), el('span', { text: head })),
      ...parts.map((p) => {
        if (/^cause:/.test(p)) return el('div', {}, el('span', { class: 'badge violet', text: p.replace(/^cause:\s*/, '') }));
        if (/^rule:/.test(p)) return el('div', { class: 'quote', text: p.replace(/^rule:\s*/, '').replace(/^"|"$/g, '') });
        if (/^missing case:/.test(p)) return el('p', {}, el('b', { text: 'Missing case: ' }), p.replace(/^missing case:\s*/, ''));
        if (/^challenged:/.test(p)) return el('div', {}, el('span', { class: `badge ${/held up/.test(p) ? 'ok' : 'warn'}`, text: p.replace(/^challenged:\s*/, 'Stress-test: ') }));
        return el('p', { text: p });
      }),
    );
  });
}

/* ---------- exports ---------- */
function downloadCsv() {
  const outCols = S.config.outcome_columns || OUT_COLS_FALLBACK;
  const fields = [...S.columns, ...outCols.filter((c) => !S.columns.includes(c))];
  const data = S.items.map((it) => { const o = { ...it.row }; for (const c of outCols) o[c] = it.result ? it.result[c] ?? '' : (it.row[c] ?? ''); return o; });
  const csv = '﻿' + Papa.unparse({ fields, data: data.map((o) => fields.map((f) => o[f] ?? '')) });
  const a = el('a', { href: URL.createObjectURL(new Blob([csv], { type: 'text/csv;charset=utf-8' })), download: S.fileName.replace(/\.csv$/i, '') + '_resolved.csv' });
  document.body.append(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(a.href), 2000);
  toast('CSV downloaded with the new outcome columns.', 'ok');
}
$('#csvBtn').addEventListener('click', downloadCsv);
$('#copyBtn').addEventListener('click', () => {
  const ready = scopeItems().filter(isReady);
  if (!ready.length) { toast('No drafted replies yet.', ''); return; }
  copyText(ready.map((i) => `Ticket ${i.id}\n${i.result.response_to_instructor}`).join('\n\n---\n\n'), `${ready.length} replies copied.`);
});

/* ---------- boot ---------- */
(async function init() {
  paintTheme();
  await loadConfig();
  try {
    S.token = sessionStorage.getItem('tr.token') || ''; S.accessCode = sessionStorage.getItem('tr.access') || '';
    $('#token').value = S.token; $('#access').value = S.accessCode;
  } catch (e) { /* ignore */ }
  if (S.token) verifyToken(); else setTokenStatus('idle', 'Not checked yet');
  refreshRunUi();
  window.__app = { S, loadCsvText, startRun, openDrawer }; // handy for debugging from the console
})();
