'use strict';

const $ = (id) => document.getElementById(id);
const ACTIVITY = {
  idle: '待機中', busy: '作業中', attention: '判断待ち', starting: '起動中',
  stopped: '停止', exited: '終了',
};

let state = {agents: []};
let activeTab = 'agents';
let selected = new URLSearchParams(location.search).get('agent')
  || localStorage.getItem('orrery-win.selected') || null;
let chatView = 'history'; // 'history' | 'screen'
let userPickedView = false;
let mailFilter = 'ALL';
let mailMessages = [];
const openMail = new Set();
let historySig = '';
let screenSig = '';
let quickSig = '';
let pinnedBottom = true;
const openTools = new Set();
let copiedCard = null;  // {name, until}

const COPY_ICON = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="5.5" y="5.5" width="8" height="8" rx="1.5"/><path d="M10.5 5.5V3.5A1.5 1.5 0 0 0 9 2H3.5A1.5 1.5 0 0 0 2 3.5V9a1.5 1.5 0 0 0 1.5 1.5h2"/></svg>';
const CHECK_ICON = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3.5 8.5 6.5 11.5 12.5 4.5"/></svg>';

async function copyText(text) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch (_) {}
  }
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.setAttribute('readonly', '');
  ta.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0';
  document.body.append(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch (_) {}
  ta.remove();
  return ok;
}

function flashCopied(btn, ms = 1200) {
  clearTimeout(btn._copyTimer);
  btn.innerHTML = CHECK_ICON;
  btn.classList.add('copied');
  btn.title = 'コピーしました';
  btn._copyTimer = setTimeout(() => {
    btn.innerHTML = COPY_ICON;
    btn.classList.remove('copied');
    btn.title = 'エージェント名をコピー';
  }, ms);
}

function makeCopyButton(name) {
  const btn = el('button', {
    type: 'button',
    className: 'm-copy-btn',
    title: 'エージェント名をコピー',
    ariaLabel: `${name} をコピー`,
  });
  btn.innerHTML = COPY_ICON;
  if (copiedCard && same(copiedCard.name, name)) {
    const remaining = copiedCard.until - Date.now();
    if (remaining > 0) flashCopied(btn, remaining);
  }
  btn.addEventListener('click', async (event) => {
    event.stopPropagation();
    if (await copyText(name)) {
      copiedCard = {name, until: Date.now() + 1200};
      flashCopied(btn);
    }
  });
  return btn;
}

async function api(method, path, body) {
  const response = await fetch(path, {
    method,
    headers: {'Content-Type': 'application/json', 'X-Orrery': '1'},
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || response.statusText);
  return data;
}

function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  for (const child of children) if (child != null) node.append(child);
  return node;
}

function same(a, b) { return a != null && b != null && a.toLowerCase() === b.toLowerCase(); }
function current() { return state.agents.find((a) => same(a.name, selected)) || null; }
function stateOf(agent) { return agent.status === 'running' ? agent.activity : agent.status; }
/** The model an agent answers with, else the one it was created with. */
function modelOf(agent) { return agent.model_used || agent.model || ''; }
function shortModel(agent) { return modelOf(agent).split('/').pop() || modelOf(agent); }
function folderName(path) { return (path || '').split(/[\\/]/).filter(Boolean).pop() || path; }
function adapterList() { return Array.isArray(state.adapters) ? state.adapters : []; }
function adapterOf(program) { return adapterList().find((a) => a.id === program) || null; }
function programLabel(program) { const a = adapterOf(program); return (a && a.label) || program; }
function pillLabel(program) { const a = adapterOf(program); return (a && a.short_label) || String(program || '').toUpperCase(); }
function styledPill(program) {
  const pill = el('span', {className: `m-pill ${program}`, textContent: pillLabel(program)});
  const a = adapterOf(program);
  if (a && a.chip_color) pill.style.color = a.chip_color;
  if (a && a.chip_border) pill.style.borderColor = a.chip_border;
  return pill;
}

function ago(ts) {
  if (!ts) return '';
  const seconds = Math.max(0, (Date.now() - new Date(ts).getTime()) / 1000);
  if (Number.isNaN(seconds)) return '';
  if (seconds < 60) return 'just now';
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h`;
  return `${Math.floor(seconds / 86400)}d`;
}

function face(agent) {
  if (agent && agent.portrait) {
    return el('img', {className: 'm-face', src: `/portraits/${encodeURIComponent(agent.portrait)}.png`, alt: ''});
  }
  return el('span', {className: 'm-face initial', textContent: ((agent && agent.name) || '?')[0].toUpperCase()});
}

function switchTab(tab) {
  activeTab = tab;
  for (const name of ['agents', 'chat', 'mail', 'planet']) {
    $(`tab-${name}`).hidden = name !== tab;
  }
  for (const btn of document.querySelectorAll('.m-nav-btn')) {
    btn.classList.toggle('on', btn.dataset.tab === tab);
  }
  if (tab === 'chat') refreshChat(true);
  if (tab === 'mail' || tab === 'planet') refreshMail();
  if (tab === 'planet') planetarium.start(); else planetarium.stop();
}

function selectAgent(name, openChat = true) {
  const changed = !same(name, selected);
  selected = name;
  localStorage.setItem('orrery-win.selected', name);
  if (changed) {
    userPickedView = false;
    historySig = '';
    screenSig = '';
    pinnedBottom = true;
  }
  renderAgents();
  renderChatHeader();
  if (openChat) switchTab('chat');
}

// Rendering ---------------------------------------------------------------

function renderSummary() {
  let busy = 0, idle = 0, attn = 0, unread = 0;
  for (const a of state.agents) {
    const s = stateOf(a);
    if (s === 'busy') busy++;
    else if (s === 'idle') idle++;
    else if (s === 'attention') attn++;
    unread += a.unread || 0;
  }
  const box = $('m-summary');
  box.replaceChildren(...[
    el('span', {textContent: `${busy} run · ${idle} wait`}),
    attn ? el('span', {style: 'color:var(--amber);font-weight:600', textContent: `· ${attn} 要確認`}) : null,
  ].filter(Boolean));
  const badgeAgents = $('m-badge-agents');
  badgeAgents.hidden = attn === 0;
  badgeAgents.textContent = String(attn);
  const badgeMail = $('m-badge-mail');
  badgeMail.hidden = unread === 0;
  badgeMail.textContent = String(unread);
}

function attentionSnippet(text) {
  if (!text) return '';
  const lines = text.split('\n')
    .map((line) => line.replace(/^[\s│]+|[\s│]+$/g, ''))
    .filter((line) => line && !/^[\s─━═\-╭╮╰╯│┌┐└┘]+$/.test(line));
  if (!lines.length) return '';
  let qi = -1;
  for (let i = lines.length - 1; i >= 0; i--) {
    if (/^[❯>]\s|^\d+\.\s/.test(lines[i])) continue;
    if (/[?？]\s*$|Do you want|\(y\/n\)|Permission required/i.test(lines[i])) {
      qi = i;
      break;
    }
  }
  return (qi >= 0 ? lines.slice(qi, qi + 3) : lines.slice(-3)).join('\n');
}

function renderAgents() {
  const list = $('m-agents');
  const q = $('m-filter').value.trim().toLowerCase();
  list.replaceChildren();
  $('m-agents-empty').hidden = state.agents.length > 0;
  for (const agent of state.agents) {
    const hay = `${agent.name} ${programLabel(agent.program)} ${modelOf(agent)} ${agent.cwd}`.toLowerCase();
    if (q && !hay.includes(q)) continue;
    const s = stateOf(agent);
    const running = agent.status === 'running';
    const card = el('li', {
      className: `m-card${same(agent.name, selected) ? ' selected' : ''}${s === 'attention' ? ' attention' : ''}`,
    });
    const subParts = [shortModel(agent), folderName(agent.cwd)].filter(Boolean);
    const top = el('div', {className: 'm-card-top'},
      face(agent),
      el('div', {className: 'm-card-info'},
        el('div', {className: 'm-card-name'},
          el('span', {className: 'm-card-name-text', textContent: agent.name}),
          makeCopyButton(agent.name),
          styledPill(agent.program),
          s === 'attention' ? el('span', {className: 'm-pill attn', textContent: '要確認'}) : null,
          agent.unread ? el('span', {className: 'm-badge', textContent: String(agent.unread)}) : null,
        ),
        el('div', {className: 'm-card-sub', textContent: subParts.join(' · ')}),
      ),
    );
    const foot = el('div', {className: 'm-card-foot'},
      el('span', {className: `dot ${s}`}),
      el('span', {textContent: ACTIVITY[s] || s}),
      el('span', {className: 'spacer'}),
    );
    if (!running) {
      const resumeBtn = el('button', {type: 'button', className: 'm-btn accent', textContent: 'RESUME'});
      resumeBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        startAgent(agent.name, true);
      });
      foot.append(resumeBtn);
    }
    card.append(top);
    if (running && s === 'attention' && agent.attention_text) {
      const snippet = attentionSnippet(agent.attention_text);
      if (snippet) card.append(el('div', {className: 'm-card-attn', textContent: snippet}));
    }
    card.append(foot);
    card.addEventListener('click', () => selectAgent(agent.name, true));
    list.append(card);
  }
}

function detectOptionNumbers(text) {
  if (!text) return [1, 2, 3];
  const nums = new Set();
  for (const raw of text.split('\n')) {
    const line = raw.replace(/^[\s│]+/, '');
    const m = /^(?:[❯>]\s*)?([1-9])\.\s/.exec(line);
    if (m) nums.add(Number(m[1]));
  }
  if (!nums.size) return [1, 2, 3];
  const max = Math.max(2, Math.max(...nums));
  return Array.from({length: max}, (_, i) => i + 1);
}

function renderQuickButtons(attnText) {
  const nums = detectOptionNumbers(attnText);
  const sig = nums.join(',');
  if (sig === quickSig) return;
  quickSig = sig;
  const row = $('m-quick-row');
  const nodes = [el('span', {className: 'm-quick-label', textContent: '判断待ち'})];
  for (const n of nums) {
    const btn = el('button', {
      type: 'button',
      className: n === 1 ? 'm-qbtn accent' : 'm-qbtn',
      textContent: String(n),
    });
    btn.dataset.input = `${n}\r`;
    nodes.push(btn);
  }
  for (const [label, seq, cls, aria] of [
    ['↑', '\x1b[A', 'm-qbtn', '上'],
    ['↓', '\x1b[B', 'm-qbtn', '下'],
    ['Enter', '\r', 'm-qbtn', ''],
    ['Esc', '\x1b', 'm-qbtn danger', ''],
  ]) {
    const btn = el('button', {type: 'button', className: cls, textContent: label});
    if (aria) btn.setAttribute('aria-label', aria);
    btn.dataset.input = seq;
    nodes.push(btn);
  }
  row.replaceChildren(...nodes);
}

function renderChatHeader() {
  const agent = current();
  const copyBtn = $('m-btn-copy-name');
  if (!agent) {
    $('m-chat-name').textContent = 'エージェント未選択';
    copyBtn.hidden = true;
    $('m-chat-status').textContent = '';
    $('m-chat-dot').className = 'dot';
    $('m-btn-resume').hidden = true;
    $('m-btn-start').hidden = true;
    $('m-quick').hidden = true;
    $('m-attn-preview').hidden = true;
    $('m-composer').hidden = true;
    return;
  }
  const s = stateOf(agent);
  const running = agent.status === 'running';
  $('m-chat-name').textContent = agent.name;
  copyBtn.hidden = false;
  if (!copyBtn.classList.contains('copied')) {
    copyBtn.innerHTML = COPY_ICON;
    copyBtn.setAttribute('aria-label', `${agent.name} をコピー`);
  }
  $('m-chat-status').textContent = ACTIVITY[s] || s;
  $('m-chat-dot').className = `dot ${s}`;
  $('m-btn-resume').hidden = running;
  $('m-btn-start').hidden = running;
  $('m-composer').hidden = !running;

  if (!userPickedView) {
    const adapter = adapterOf(agent.program);
    chatView = (adapter && adapter.supports_history) ? 'history' : 'screen';
  }
  const showQuick = running && s === 'attention';
  $('m-quick').hidden = !showQuick;
  const attnText = (agent.attention_text || '').trim();
  if (showQuick) renderQuickButtons(attnText);
  const showPreview = showQuick && chatView !== 'screen' && Boolean(attnText);
  $('m-attn-preview').hidden = !showPreview;
  if (showPreview) {
    const pre = $('m-attn-text');
    if (pre.textContent !== attnText) {
      pre.textContent = attnText;
      pre.scrollTop = 0;
    }
  }
  $('m-view-history').classList.toggle('on', chatView === 'history');
  $('m-view-screen').classList.toggle('on', chatView === 'screen');
  $('m-history').hidden = chatView !== 'history';
  $('m-screen').hidden = chatView !== 'screen';
}

function scrollToBottom(box) {
  box.scrollTop = box.scrollHeight;
  pinnedBottom = true;
  $('m-jump-bottom').hidden = true;
}

async function refreshChat(force = false) {
  const agent = current();
  if (!agent || activeTab !== 'chat') return;
  if (chatView === 'history') {
    const box = $('m-history');
    try {
      const data = await api('GET', `/api/agents/${encodeURIComponent(agent.name)}/history?limit=120`);
      if (!data.supported && !userPickedView) {
        chatView = 'screen';
        renderChatHeader();
        refreshChat(true);
        return;
      }
      const msgs = data.messages || [];
      const last = msgs[msgs.length - 1];
      const sig = `${agent.name}:${msgs.length}:${last ? `${last.ts}:${(last.text || '').length}:${(last.tools || []).length}` : ''}`;
      if (!force && sig === historySig) return;
      historySig = sig;
      const prevScrollTop = box.scrollTop;
      box.replaceChildren();
      if (!msgs.length) {
        box.append(el('p', {
          className: 'm-empty',
          textContent: data.supported
            ? 'まだ会話履歴がありません。\n下の欄からプロンプトを送るか、「画面」タブでライブ表示を確認できます。'
            : 'このエージェントは履歴ビュー未対応です。「画面」タブで確認してください。',
        }));
        return;
      }
      msgs.forEach((m, idx) => {
        if (m.role === 'system') {
          box.append(el('div', {className: 'm-sys', textContent: m.text}));
          return;
        }
        const card = el('div', {className: `m-msg ${m.role}`});
        const who = m.role === 'user' ? 'YOU' : agent.name;
        card.append(el('div', {className: 'm-msg-meta'},
          el('span', {textContent: who}),
          m.ts ? el('span', {textContent: ago(m.ts)}) : null,
        ));
        if (m.text) card.append(el('div', {textContent: m.text}));
        if (m.tools && m.tools.length) {
          const tkey = `${agent.name}:${idx}:${m.ts || ''}`;
          const det = el('details', {className: 'm-tools', open: openTools.has(tkey)});
          det.addEventListener('toggle', () => {
            if (det.open) openTools.add(tkey); else openTools.delete(tkey);
          });
          det.append(el('summary', {textContent: `ツール (${m.tools.length}件)`}));
          const ul = el('ul');
          for (const t of m.tools) {
            ul.append(el('li', {}, el('code', {textContent: t.name}), t.summary ? ` ${t.summary}` : ''));
          }
          det.append(ul);
          card.append(det);
        }
        box.append(card);
      });
      if (pinnedBottom || force) scrollToBottom(box);
      else box.scrollTop = prevScrollTop;
    } catch (_) {}
  } else {
    const pre = $('m-screen');
    try {
      const data = await api('GET', `/api/agents/${encodeURIComponent(agent.name)}/screen`);
      const text = (data.rows || []).join('\n').trimEnd() || '(画面出力なし)';
      const sig = `${agent.name}:${text}`;
      if (!force && sig === screenSig) return;
      screenSig = sig;
      pre.textContent = text;
      if (pinnedBottom || force) scrollToBottom(pre);
    } catch (_) {
      pre.textContent = '(起動していません)';
    }
  }
}

async function refreshMail() {
  try {
    const data = await api('GET', '/api/mail/recent?limit=80');
    mailMessages = data.messages || [];
    graph.addMail(mailMessages);
    renderMail();
  } catch (_) {}
}

function renderMail() {
  const names = ['ALL', ...state.agents.map((a) => a.name)];
  // Someone on another PC, picked in the Planetarium.
  if ((state.remote_agents || []).some((a) => a.name === mailFilter)) names.push(mailFilter);
  if (!names.includes(mailFilter)) mailFilter = 'ALL';
  const chips = $('m-mail-chips');
  chips.replaceChildren();
  for (const name of names) {
    const btn = el('button', {type: 'button', className: name === mailFilter ? 'on' : '', textContent: name});
    btn.addEventListener('click', () => { mailFilter = name; renderMail(); });
    chips.append(btn);
  }
  const filtered = mailFilter === 'ALL'
    ? mailMessages
    : mailMessages.filter((m) => same(m.sender, mailFilter)
      || (m.recipients || '').split(/,\s*/).some((r) => same(r, mailFilter)));
  const list = $('m-mail-list');
  list.replaceChildren();
  $('m-mail-empty').hidden = filtered.length > 0;
  for (const m of filtered) {
    const item = el('li', {className: `m-mail-item${openMail.has(m.id) ? ' open' : ''}`},
      el('div', {className: 'm-mail-route'},
        el('b', {textContent: m.sender}),
        ' → ',
        el('span', {textContent: m.recipients}),
      ),
      el('div', {className: 'm-mail-subj', textContent: m.subject}),
      el('div', {className: 'm-mail-time', textContent: ago(m.ts)}),
      el('div', {className: 'm-mail-body', textContent: m.body || ''}),
    );
    item.addEventListener('click', () => {
      if (openMail.has(m.id)) openMail.delete(m.id); else openMail.add(m.id);
      item.classList.toggle('open');
    });
    list.append(item);
  }
}

let lastAdaptersSig = '';
let lastModelsSig = '';
function renderAdapters() {
  const list = adapterList();
  const sig = list.map((a) => `${a.id}:${a.label}`).join('\n');
  const form = $('m-create-form');
  if (form && sig && sig !== lastAdaptersSig) {
    lastAdaptersSig = sig;
    const selectEl = form.elements.program;
    const prev = selectEl.value;
    selectEl.replaceChildren(...list.map((a) => el('option', {value: a.id, textContent: a.label})));
    if (prev && list.some((a) => a.id === prev)) selectEl.value = prev;
  }
  syncModelField();
}

function syncModelField() {
  const form = $('m-create-form');
  const field = $('m-model-field');
  if (!form || !field) return;
  const adapter = adapterOf(form.elements.program.value);
  const supported = Boolean(adapter && adapter.supports_model);
  field.hidden = !supported;
  if (!supported) return;
  const input = form.elements.model;
  if (input) input.placeholder = adapter.model_placeholder || '';
  const hint = $('m-model-hint');
  if (hint) hint.textContent = adapter.model_hint || '';
  const models = Array.isArray(adapter.models) ? adapter.models : [];
  const sig = `${adapter.id}\n${models.join('\n')}`;
  if (sig === lastModelsSig) return;
  lastModelsSig = sig;
  const datalist = $('m-model-options');
  if (datalist) datalist.replaceChildren(...models.map((m) => el('option', {value: m})));
}

async function refresh() {
  try {
    state = await api('GET', '/api/state');
  } catch (_) {
    return;
  }
  if (selected && !current()) selected = null;
  if (!selected && state.agents.length) selected = state.agents[0].name;
  renderAdapters();
  renderSummary();
  renderAgents();
  renderChatHeader();
  if (activeTab === 'chat') refreshChat(false);
  graph.setState(state);
  graph.select(selected);
  OrreryGraph.legend($('m-legend'), graph);
  if (activeTab === 'mail' || activeTab === 'planet') refreshMail();
}

async function startAgent(name, resume) {
  try {
    await api('POST', `/api/agents/${encodeURIComponent(name)}/start`, {resume, rows: 30, cols: 100});
  } catch (err) {
    alert(err.message);
  }
  await refresh();
}

// Events ------------------------------------------------------------------

const graph = OrreryGraph.createModel();
const planetarium = OrreryGraph.createView($('m-planet-graph'), graph, {
  large: true,
  onPick(agent) {
    if (!agent) return;
    if (!agent.group) { selectAgent(agent.name); return; }
    mailFilter = agent.name;  // No chat with an agent on another PC: its mail instead.
    switchTab('mail');
  },
});
$('m-planet-reset').addEventListener('click', () => planetarium.reset());

$('m-brand').addEventListener('click', () => switchTab('agents'));
$('m-filter').addEventListener('input', renderAgents);

for (const btn of document.querySelectorAll('.m-nav-btn')) {
  btn.addEventListener('click', () => switchTab(btn.dataset.tab));
}

$('m-view-history').addEventListener('click', () => {
  userPickedView = true;
  chatView = 'history';
  historySig = '';
  pinnedBottom = true;
  renderChatHeader();
  refreshChat(true);
});

$('m-view-screen').addEventListener('click', () => {
  userPickedView = true;
  chatView = 'screen';
  screenSig = '';
  pinnedBottom = true;
  renderChatHeader();
  refreshChat(true);
});

$('m-attn-open-screen').addEventListener('click', () => {
  $('m-view-screen').click();
});

for (const scroller of [$('m-history'), $('m-screen')]) {
  scroller.addEventListener('scroll', () => {
    const nearBottom = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 60;
    pinnedBottom = nearBottom;
    $('m-jump-bottom').hidden = nearBottom;
  }, {passive: true});
}

$('m-jump-bottom').addEventListener('click', () => {
  scrollToBottom(chatView === 'history' ? $('m-history') : $('m-screen'));
});

$('m-btn-resume').addEventListener('click', () => { if (selected) startAgent(selected, true); });
$('m-btn-start').addEventListener('click', () => { if (selected) startAgent(selected, false); });

$('m-quick-row').addEventListener('click', async (event) => {
  const btn = event.target.closest('.m-qbtn');
  if (!btn || !selected) return;
  try {
    await api('POST', `/api/agents/${encodeURIComponent(selected)}/input`, {data: btn.dataset.input});
    setTimeout(() => refresh(), 400);
  } catch (err) {
    alert(err.message);
  }
});

$('m-stop-btn').addEventListener('click', async () => {
  if (!selected) return;
  try {
    await api('POST', `/api/agents/${encodeURIComponent(selected)}/interrupt`);
  } catch (err) {
    alert(err.message);
  }
});

const promptEl = $('m-prompt');
promptEl.addEventListener('input', () => {
  promptEl.style.height = 'auto';
  promptEl.style.height = `${Math.min(promptEl.scrollHeight, 110)}px`;
});

promptEl.addEventListener('keydown', (event) => {
  if (event.isComposing || event.keyCode === 229) return;
  if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
    event.preventDefault();
    $('m-composer').requestSubmit();
  } else if (event.key === 'Escape') {
    if (!promptEl.value) {
      event.preventDefault();
      $('m-stop-btn').click();
    } else {
      promptEl.blur();
    }
  }
});

function activeScroller() {
  if (activeTab === 'agents') return $('m-agents');
  if (activeTab === 'mail') return $('m-mail-list');
  if (activeTab === 'planet') return null;
  return chatView === 'screen' ? $('m-screen') : $('m-history');
}

document.addEventListener('keydown', (event) => {
  if (event.isComposing || event.keyCode === 229) return;
  if (event.ctrlKey || event.metaKey || event.altKey) return;
  if ($('m-create').open) return;
  const ae = document.activeElement;
  const tag = (ae && ae.tagName) || '';
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (ae && ae.isContentEditable)) {
    return;
  }
  if (activeTab === 'chat' && event.key === '/' && !$('m-composer').hidden) {
    event.preventDefault();
    promptEl.focus();
    return;
  }
  if (activeTab === 'chat' && !$('m-quick').hidden) {
    const onControl = ae && ae !== document.body && !ae.classList.contains('m-qbtn')
      && typeof ae.matches === 'function' && ae.matches('button, a, summary, [tabindex]');
    if (onControl && (event.key === 'Enter' || event.key === ' ')) return;
    let seq = null;
    if (/^[1-9]$/.test(event.key)) seq = `${event.key}\r`;
    else if (event.key === 'ArrowUp') seq = '\x1b[A';
    else if (event.key === 'ArrowDown') seq = '\x1b[B';
    else if (event.key === 'Enter') seq = '\r';
    else if (event.key === 'Escape') seq = '\x1b';
    if (seq !== null) {
      const target = Array.from($('m-quick-row').querySelectorAll('.m-qbtn'))
        .find((b) => b.dataset.input === seq);
      if (target) {
        event.preventDefault();
        target.click();
        return;
      }
    }
  }
  const scroller = activeScroller();
  if (!scroller) return;
  if (event.key === 'ArrowDown') {
    event.preventDefault();
    scroller.scrollBy({top: 40});
  } else if (event.key === 'ArrowUp') {
    event.preventDefault();
    scroller.scrollBy({top: -40});
  } else if (event.key === 'PageDown') {
    event.preventDefault();
    scroller.scrollBy({top: Math.max(120, Math.floor(scroller.clientHeight * 0.85))});
  } else if (event.key === 'PageUp') {
    event.preventDefault();
    scroller.scrollBy({top: -Math.max(120, Math.floor(scroller.clientHeight * 0.85))});
  } else if (event.key === 'Home') {
    event.preventDefault();
    scroller.scrollTop = 0;
  } else if (event.key === 'End') {
    event.preventDefault();
    scroller.scrollTop = scroller.scrollHeight;
  }
});

$('m-composer').addEventListener('submit', async (event) => {
  event.preventDefault();
  const text = promptEl.value;
  if (!selected || !text.trim()) return;
  const btn = $('m-send-btn');
  btn.disabled = true;
  try {
    await api('POST', `/api/agents/${encodeURIComponent(selected)}/submit`, {text});
    promptEl.value = '';
    promptEl.style.height = 'auto';
    pinnedBottom = true;
    setTimeout(() => refreshChat(true), 500);
  } catch (err) {
    alert(err.message);
  } finally {
    btn.disabled = false;
  }
});

$('m-btn-copy-name').addEventListener('click', async () => {
  const agent = current();
  if (!agent) return;
  if (await copyText(agent.name)) flashCopied($('m-btn-copy-name'));
});

$('m-new-btn').addEventListener('click', () => {
  $('m-create-error').hidden = true;
  syncModelField();
  $('m-create').showModal();
});

$('m-create-form').elements.program.addEventListener('change', () => {
  $('m-create-form').elements.model.value = '';  // Another CLI does not know that model.
  syncModelField();
});

$('m-create-form').addEventListener('submit', async (event) => {
  if (event.submitter && event.submitter.value === 'cancel') return;
  event.preventDefault();
  const form = new FormData(event.target);
  try {
    const created = await api('POST', '/api/agents', {
      name: form.get('name').trim(),
      program: form.get('program'),
      cwd: form.get('cwd').trim(),
      model: (form.get('model') || '').trim(),
      resume: form.get('resume') === 'on',
      start: true,
      rows: 30,
      cols: 100,
    });
    $('m-create').close();
    event.target.reset();
    syncModelField();
    selectAgent(created.name, true);
    await refresh();
  } catch (err) {
    $('m-create-error').textContent = err.message;
    $('m-create-error').hidden = false;
  }
});

if (new URLSearchParams(location.search).get('agent')) {
  switchTab('chat');
}
refresh();
setInterval(refresh, 2500);
