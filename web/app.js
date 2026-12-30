'use strict';
// ORRERY for Windows: roster, one live terminal per agent, a composer, and
// the agents' mail. The host owns the terminals; this page only views them,
// so reloading it never stops an agent.

const $ = (id) => document.getElementById(id);
const ACTIVITY = {
  idle: '待機中', busy: '作業中', attention: 'あなたの判断を待っています', starting: '起動中',
  stopped: '停止', exited: '終了',
};
const WAITING = {
  'not running': '起動していません', 'typing a notice': '通知を入力中', busy: '作業が終わるのを待っています',
  'needs you': 'あなたの判断が終わるのを待っています', starting: '起動を待っています',
  'you typed in this terminal': 'このターミナルに入力があったため、次の待機まで待っています',
  settling: 'まもなく通知します', 'wake limit reached': '1 時間に起こせる回数の上限に達しました',
};
const XTERM_THEME = {
  background: '#0b0d11', foreground: '#ece5d6', cursor: '#f2b65a', cursorAccent: '#0b0d11',
  selectionBackground: 'rgba(242,182,90,.28)',
  black: '#161a21', red: '#d9735f', green: '#83b06a', yellow: '#f2b65a', blue: '#6f9bd1',
  magenta: '#b58be0', cyan: '#5fb3a3', white: '#ece5d6', brightBlack: '#5f5c52',
  brightRed: '#e8907d', brightGreen: '#9cc883', brightYellow: '#f6c97f', brightBlue: '#8fb3e0',
  brightMagenta: '#c9a6ea', brightCyan: '#7fc8ba', brightWhite: '#fffaf0',
};

let state = {agents: []};
// ?agent=NAME opens that agent (links, screenshots); otherwise the last one viewed.
let selected = new URLSearchParams(location.search).get('agent')
  || localStorage.getItem('orrery-win.selected') || null;
let mailFilter = 'ALL';
let mailMessages = [];
const openMail = new Set();
const terminals = new Map();  // lower-case name -> view
let stageMode = 'terminal';   // 'terminal' | 'history'
let historySig = '';
const openHistoryTools = new Set();
let draggingName = null;
let reorderPending = false;
let stateSeq = 0;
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
    className: 'copy-btn',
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
    method, headers: {'Content-Type': 'application/json', 'X-Orrery': '1'},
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
/** The model an agent answers with, else the one it was created with. */
function modelOf(agent) { return agent.model_used || agent.model || ''; }
function shortModel(agent) { return modelOf(agent).split('/').pop() || modelOf(agent); }
function agentNamed(name) { return state.agents.find((a) => same(a.name, name)) || null; }
// Agents on paired PCs, named bob@pc2. There is nothing to run or select here, only mail.
function remoteAgents() { return Array.isArray(state.remote_agents) ? state.remote_agents : []; }
function stateOf(agent) { return agent.status === 'running' ? agent.activity : agent.status; }
function adapterList() { return Array.isArray(state.adapters) ? state.adapters : []; }
function adapterOf(program) { return adapterList().find((a) => a.id === program) || null; }
function programLabel(program) { const a = adapterOf(program); return (a && a.label) || program; }
function engineLabel(program) { const a = adapterOf(program); return (a && a.engine_label) || String(program || '').toUpperCase(); }
function styledChip(program, text) {
  const chip = el('span', {className: `chip ${program}`, textContent: text});
  const a = adapterOf(program);
  if (a && a.chip_color) chip.style.color = a.chip_color;
  if (a && a.chip_border) chip.style.borderColor = a.chip_border;
  return chip;
}

// The host picks each agent's portrait (host/portraits.py): its namesake's
// from ORRERY's portrait set (licenses in third_party/orrery/CREDITS.md),
// or a stable one by hash.
function portraitFor(name) {
  const agent = agentNamed(name) || remoteAgents().find((a) => same(a.name, name));
  return agent && agent.portrait ? `/portraits/${encodeURIComponent(agent.portrait)}.png` : null;
}

function face(name, cls = 'face') {
  const src = portraitFor(name);
  if (src) return el('img', {className: cls, src, alt: '', title: name});
  return el('span', {className: `${cls} initial`, textContent: (name || '?')[0].toUpperCase(), title: name});
}

function ago(ts) {
  const seconds = Math.max(0, (Date.now() - new Date(ts).getTime()) / 1000);
  if (seconds < 60) return 'just now';
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
  return `${Math.floor(seconds / 86400)}d ago`;
}

function folderName(path) { return (path || '').split(/[\\/]/).filter(Boolean).pop() || path; }

// Header -----------------------------------------------------------------

function renderSummary() {
  const counts = {busy: 0, idle: 0, attention: 0};
  for (const agent of state.agents) {
    const s = stateOf(agent);
    if (s in counts) counts[s] += 1;
  }
  const box = $('summary');
  box.replaceChildren();
  const part = (cls, n, label) => el('span', {}, el('span', {className: `dot ${cls}`}), el('b', {textContent: n}), ` ${label}`);
  box.append(part('busy', counts.busy, 'working'), ' · ', part('idle', counts.idle, 'waiting'));
  if (counts.attention) box.append(' · ', part('attention', counts.attention, 'need you'));
}

function tick() { $('clock').textContent = new Date().toLocaleTimeString([], {hour12: false}); }

// Roster -----------------------------------------------------------------

function clearDropMarks() {
  for (const node of $('agents').querySelectorAll('.drop-before, .drop-after')) {
    node.classList.remove('drop-before', 'drop-after');
  }
}

async function persistOrder(names) {
  reorderPending = true;
  stateSeq += 1;
  try {
    await api('POST', '/api/agents/reorder', {names});
  } catch (error) {
    showNotice(`並び順の保存に失敗しました: ${error.message}`);
  } finally {
    reorderPending = false;
    refresh();
  }
}

function reorderLocal(fromName, toName, placeAfter) {
  const fromIdx = state.agents.findIndex((a) => same(a.name, fromName));
  const toIdx = state.agents.findIndex((a) => same(a.name, toName));
  if (fromIdx < 0 || toIdx < 0 || fromIdx === toIdx) return;
  const next = state.agents.slice();
  const [moved] = next.splice(fromIdx, 1);
  let insertAt = next.findIndex((a) => same(a.name, toName));
  if (placeAfter) insertAt += 1;
  next.splice(insertAt, 0, moved);
  const changed = next.some((a, i) => !same(a.name, state.agents[i].name));
  if (!changed) return;
  state.agents = next;
  draggingName = null;
  renderRoster();
  persistOrder(next.map((a) => a.name));
}

function renderRoster() {
  if (draggingName) return;
  const list = $('agents');
  const query = $('filter').value.trim().toLowerCase();
  const canDrag = !query && state.agents.length > 1;
  list.replaceChildren();
  $('empty').hidden = state.agents.length > 0;
  for (const agent of state.agents) {
    const haystack = `${agent.name} ${programLabel(agent.program)} ${modelOf(agent)} ${agent.cwd}`.toLowerCase();
    if (query && !haystack.includes(query)) continue;
    const s = stateOf(agent);
    const badges = el('span', {className: 'badges'});
    if (agent.paused) badges.append(el('span', {className: 'tag warn', textContent: 'PAUSED', title: '1 時間に起こせる回数の上限に達しました。時間が経つと再開します。'}));
    if (agent.queued) badges.append(el('span', {className: 'tag', textContent: `✉ ${agent.queued}`,
      title: `配送待ち: ${WAITING[agent.waiting] || agent.waiting || '待機中になったら通知します'}`}));
    if (agent.unread) badges.append(el('span', {className: 'badge', textContent: agent.unread, title: '未読メール'}));
    const engineRow = el('span', {className: 'chips-row'},
      styledChip(agent.program, engineLabel(agent.program)));
    if (modelOf(agent)) {
      engineRow.append(el('span', {className: 'chip', textContent: shortModel(agent), title: `モデル: ${modelOf(agent)}`}));
    }
    const nameRow = el('span', {className: 'cname-row'},
      el('span', {className: 'cname', textContent: agent.name}),
      makeCopyButton(agent.name));
    const card = el('li', {
      className: `card${same(agent.name, selected) ? ' selected' : ''}${s === 'attention' ? ' attention' : ''}`,
      draggable: canDrag,
    },
      face(agent.name),
      nameRow,
      engineRow,
      el('span', {className: 'chips-row'},
        el('span', {className: 'chip', textContent: folderName(agent.cwd), title: agent.cwd})),
      el('span', {className: 'line'}, el('span', {className: `dot ${s}`}),
        el('span', {className: 'text', textContent: ACTIVITY[s] || s})),
      badges);
    card.addEventListener('click', () => select(agent.name));
    if (canDrag) {
      card.addEventListener('dragstart', (event) => {
        draggingName = agent.name;
        card.classList.add('dragging');
        if (event.dataTransfer) {
          event.dataTransfer.effectAllowed = 'move';
          event.dataTransfer.setData('text/plain', agent.name);
        }
      });
      card.addEventListener('dragover', (event) => {
        if (!draggingName || same(draggingName, agent.name)) return;
        event.preventDefault();
        if (event.dataTransfer) event.dataTransfer.dropEffect = 'move';
        const rect = card.getBoundingClientRect();
        const after = event.clientY > rect.top + rect.height / 2;
        clearDropMarks();
        card.classList.add(after ? 'drop-after' : 'drop-before');
      });
      card.addEventListener('dragleave', (event) => {
        if (!card.contains(event.relatedTarget)) {
          card.classList.remove('drop-before', 'drop-after');
        }
      });
      card.addEventListener('drop', (event) => {
        event.preventDefault();
        const from = draggingName;
        const after = card.classList.contains('drop-after');
        clearDropMarks();
        if (from && !same(from, agent.name)) reorderLocal(from, agent.name, after);
      });
      card.addEventListener('dragend', () => {
        draggingName = null;
        clearDropMarks();
        renderRoster();
      });
    }
    list.append(card);
  }
  renderRemote(list, query);
}

// Below this PC's agents, in the same scrolling list, under the name of each PC.
function renderRemote(list, query) {
  const shown = remoteAgents().filter((agent) => !query
    || `${agent.name} ${programLabel(agent.program) || ''}`.toLowerCase().includes(query));
  shown.sort((a, b) => a.peer.localeCompare(b.peer));  // Stable: by name within a PC.
  let peer = null;
  for (const agent of shown) {
    if (agent.peer !== peer) {
      peer = agent.peer;
      list.append(el('li', {className: 'cards-sep', textContent: peer, title: `ペアの PC: ${peer}`}));
    }
    const card = el('li', {
      className: `card remote${agent.connected ? '' : ' offline'}`,
      title: `${agent.name} とのメールを表示`,
    },
      face(agent.name),
      el('span', {className: 'cname-row'},
        el('span', {className: 'cname', textContent: agent.name}),
        makeCopyButton(agent.name)),
      el('span', {className: 'line'},
        styledChip(agent.program || '', engineLabel(agent.program) || 'AGENT'),
        el('span', {className: `dot ${agent.connected ? 'idle' : 'stopped'}`}),
        el('span', {className: 'text', textContent: agent.connected ? '接続中' : '未接続'})));
    card.addEventListener('click', () => pickRemote(agent.name));
    list.append(card);
  }
}

function renderStage() {
  const agent = current();
  $('stage-title').textContent = agent ? agent.name : '—';
  const copyBtn = $('btn-copy-name');
  copyBtn.hidden = !agent;
  if (agent && !copyBtn.classList.contains('copied')) {
    copyBtn.innerHTML = COPY_ICON;
    copyBtn.setAttribute('aria-label', `${agent.name} をコピー`);
  }
  $('stage-meta').textContent = agent
    ? [programLabel(agent.program), modelOf(agent), ACTIVITY[stateOf(agent)] || stateOf(agent), agent.cwd]
      .filter(Boolean).join(' · ')
    : '';
  const running = agent && agent.status === 'running';
  $('btn-start').hidden = !agent || running;
  $('btn-resume').hidden = !agent || running;
  $('btn-stop').hidden = !running;
  $('btn-remove').hidden = !agent;
  $('composer').hidden = !running;
  const adapter = agent ? adapterOf(agent.program) : null;
  const canHistory = Boolean(adapter && adapter.supports_history);
  $('stage-mode').hidden = !canHistory;
  if (!canHistory && stageMode === 'history') stageMode = 'terminal';
  $('mode-term').classList.toggle('on', stageMode === 'terminal');
  $('mode-history').classList.toggle('on', stageMode === 'history');
  $('terminals').hidden = stageMode !== 'terminal';
  $('history-view').hidden = stageMode !== 'history';
  if (agent) {
    const img = face(agent.name, 'face sm');
    $('composer-face').replaceWith(Object.assign(img, {id: 'composer-face'}));
    $('composer-name').textContent = agent.name;
  }
  for (const [key, view] of terminals) view.el.hidden = !same(key, selected);
  if (agent) attach(agent.name);
  if (stageMode === 'history' && agent) refreshHistory();
}

async function refreshHistory(force = false) {
  const agent = current();
  const box = $('history-view');
  if (!agent || stageMode !== 'history') return;
  try {
    const data = await api('GET', `/api/agents/${encodeURIComponent(agent.name)}/history?limit=120`);
    const msgs = data.messages || [];
    const sig = `${agent.name}:${msgs.length}:${msgs.length ? msgs[msgs.length - 1].ts + (msgs[msgs.length - 1].text || '').length + (msgs[msgs.length - 1].tools || []).length : ''}`;
    if (!force && sig === historySig) return;
    historySig = sig;
    const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
    const prevScrollTop = box.scrollTop;
    box.replaceChildren();
    if (!msgs.length) {
      box.append(el('p', {className: 'h-empty', textContent: 'まだ会話履歴がありません。プロンプトを送るとここに表示されます。'}));
      return;
    }
    msgs.forEach((m, idx) => {
      if (m.role === 'system') {
        box.append(el('div', {className: 'h-sys', textContent: m.text}));
        return;
      }
      const card = el('div', {className: `h-msg ${m.role}`});
      const who = m.role === 'user' ? 'YOU' : agent.name;
      card.append(el('div', {className: 'h-meta'}, el('span', {textContent: who}), m.ts ? el('span', {textContent: ago(m.ts)}) : null));
      if (m.text) card.append(el('div', {textContent: m.text}));
      if (m.tools && m.tools.length) {
        const tkey = `${agent.name}:${idx}:${m.ts || ''}`;
        const det = el('details', {className: 'h-tools', open: openHistoryTools.has(tkey)});
        det.addEventListener('toggle', () => {
          if (det.open) openHistoryTools.add(tkey); else openHistoryTools.delete(tkey);
        });
        det.append(el('summary', {textContent: `ツール呼び出し (${m.tools.length}件)`}));
        const ul = el('ul');
        for (const t of m.tools) {
          ul.append(el('li', {}, el('code', {textContent: t.name}), t.summary ? ` ${t.summary}` : ''));
        }
        det.append(ul);
        card.append(det);
      }
      box.append(card);
    });
    if (atBottom || force) box.scrollTop = box.scrollHeight;
    else box.scrollTop = prevScrollTop;
  } catch (_) {}
}

function select(name) {
  if (!same(name, selected)) hideNote();  // The note was about the other agent.
  selected = name;
  localStorage.setItem('orrery-win.selected', name);
  renderRoster();
  renderStage();
  graph.select(name);
  const view = terminals.get(name.toLowerCase());
  if (view) requestAnimationFrame(() => fitView(view));
}

// Terminals --------------------------------------------------------------

function attach(name) {
  const key = name.toLowerCase();
  if (terminals.has(key)) return terminals.get(key);
  const holder = el('div', {className: 'term'});
  $('terminals').append(holder);
  const term = new Terminal({
    fontFamily: "'IBM Plex Mono', Consolas, monospace", fontSize: 13, lineHeight: 1.0,
    cursorBlink: true, scrollback: 6000, theme: XTERM_THEME, allowProposedApi: true,
    // ConPTY reflows its own buffer on resize and repaints only what changed;
    // xterm.js must not reflow too, or the two screens disagree.
    windowsPty: {backend: 'conpty', buildNumber: state.windows_build || 22621},
  });
  const fit = new FitAddon.FitAddon();
  term.loadAddon(fit);
  term.loadAddon(new WebLinksAddon.WebLinksAddon((event, uri) => window.open(uri, '_blank', 'noopener')));
  term.open(holder);
  const view = {name, term, fit, el: holder, ws: null, retry: 0, synced: false};
  terminals.set(key, view);
  // Before the replay is drawn, anything xterm "types" is its own answers to
  // queries in old output; the live program must not receive those.
  term.onData((data) => { if (view.synced) send(view, {type: 'input', data}); });
  // xterm.js turns Ctrl+V into ^V, which some CLIs on Windows ignore, so let
  // the browser paste instead when the adapter asks to intercept Ctrl+V.
  term.attachCustomKeyEventHandler((event) => {
    const agent = agentNamed(name);
    const adapter = agent ? adapterOf(agent.program) : null;
    return !(adapter && adapter.intercept_ctrl_v && event.code === 'KeyV'
      && event.ctrlKey && !event.shiftKey && !event.altKey && !event.metaKey);
  });
  holder.addEventListener('paste', (event) => {
    if (!pastedImageOnly(event)) return;
    event.preventDefault();
    event.stopImmediatePropagation();  // xterm.js would paste an empty text.
    if (view.synced) pasteImage(view);
  }, true);
  new ResizeObserver(() => { if (!holder.hidden) fitView(view); }).observe(holder);
  connect(view);
  return view;
}

// ConPTY's output is itself a drawing of its screen at its current size, so
// the replay is drawn at exactly that size first. Only then does this view
// fit its own box; the resize makes ConPTY repaint the screen to match.
function connect(view) {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const ws = new WebSocket(`${proto}//${location.host}/ws/${encodeURIComponent(view.name)}`);
  view.ws = ws;
  view.synced = false;
  ws.onopen = () => { view.retry = 0; };
  ws.onmessage = (event) => {
    const message = JSON.parse(event.data);
    if (message.type === 'hello') {
      view.term.reset();
      view.term.resize(message.cols, message.rows);
      if (!message.replay) sync(view);
    } else if (message.type === 'reset') view.term.reset();
    else if (message.type === 'output' && !view.synced) view.term.write(message.data, () => sync(view));
    else if (message.type === 'output') view.term.write(message.data);
    else if (message.type === 'exit') {
      view.term.write(`\r\n\x1b[2m[exited${message.exit_code == null ? '' : ' ' + message.exit_code}]\x1b[0m\r\n`);
      refresh();
    }
  };
  ws.onclose = () => {
    if (!terminals.has(view.name.toLowerCase()) || view.ws !== ws) return;
    view.retry = Math.min(view.retry + 1, 6);
    setTimeout(() => { if (terminals.get(view.name.toLowerCase()) === view) connect(view); }, 250 * 2 ** view.retry);
  };
}

function send(view, message) {
  if (view && view.ws && view.ws.readyState === WebSocket.OPEN) {
    view.ws.send(JSON.stringify(message));
    return true;
  }
  return false;
}

// A paste of an image and no text (a screenshot, "Copy image").
function pastedImageOnly(event) {
  const data = event.clipboardData;
  if (!data || data.getData('text/plain')) return false;
  return [...data.items].some((item) => item.kind === 'file' && item.type.startsWith('image/'));
}

// Have the agent attach the clipboard's image to its prompt, as if its own
// paste key had been pressed in the terminal (the host counts it as typing,
// so no mail notice is typed after it).
function pasteImage(view) {
  const agent = agentNamed(view.name);
  const adapter = agent ? adapterOf(agent.program) : null;
  const key = adapter && adapter.image_paste_key;
  return Boolean(key) && send(view, {type: 'input', data: key});
}

function sync(view) {
  if (view.synced) return;
  view.synced = true;
  fitView(view);
}

function fitView(view) {
  if (!view.synced || view.el.hidden) return;  // Until the replay is drawn, keep ConPTY's size.
  try { view.fit.fit(); } catch (_) { return; }
  send(view, {type: 'resize', rows: view.term.rows, cols: view.term.cols});
}

function detach(name) {
  const key = name.toLowerCase();
  const view = terminals.get(key);
  if (!view) return;
  terminals.delete(key);
  if (view.ws) view.ws.close();
  view.term.dispose();
  view.el.remove();
}

function size() {
  const view = selected && terminals.get(selected.toLowerCase());
  return view ? {rows: view.term.rows, cols: view.term.cols} : {rows: 30, cols: 120};
}

// Composer ---------------------------------------------------------------

function currentView() { return selected ? terminals.get(selected.toLowerCase()) : null; }

$('composer').addEventListener('submit', (event) => {
  event.preventDefault();
  const text = $('prompt').value;
  if (!text.trim()) return;
  if (send(currentView(), {type: 'submit', text})) {
    $('prompt').value = '';
    hideNote();  // The image went with this prompt.
  }
});

$('prompt').addEventListener('keydown', (event) => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    $('composer').requestSubmit();
  } else if (event.key === 'Escape') {
    event.preventDefault();
    send(currentView(), {type: 'interrupt'});
  }
});

// A textarea cannot hold an image, so a pasted one goes straight to the
// agent's own prompt; the text written here follows it on SEND.
let noteTimer = null;
function hideNote() {
  clearTimeout(noteTimer);
  $('composer-note').hidden = true;
}
$('prompt').addEventListener('paste', (event) => {
  if (!pastedImageOnly(event)) return;
  event.preventDefault();
  const view = currentView();
  const sent = Boolean(view && view.synced) && pasteImage(view);
  const note = $('composer-note');
  note.textContent = sent ? '📎 画像をエージェントの入力欄に添付しました。続けて書いて送れます。'
    : '画像を添付できませんでした（ターミナルに接続していません）。';
  note.hidden = false;
  clearTimeout(noteTimer);
  noteTimer = setTimeout(hideNote, 6000);
});

$('btn-interrupt').addEventListener('click', () => send(currentView(), {type: 'interrupt'}));

// Mail -------------------------------------------------------------------

let lastMail = '';
async function refreshMail() {
  const {messages} = await api('GET', '/api/mail/recent?limit=100');
  mailMessages = messages;
  graph.addMail(messages);
  const signature = messages.map((m) => m.id).join(',') + '|' + mailFilter + '|' + [...openMail].join(',');
  if (signature === lastMail) return;
  lastMail = signature;
  renderChips();
  renderMail();
}

function participants() {
  const names = new Map();
  for (const agent of state.agents) names.set(agent.name.toLowerCase(), agent.name);
  for (const m of mailMessages) {
    for (const name of [m.sender, ...(m.recipients || '').split(', ')]) {
      if (name && !names.has(name.toLowerCase())) names.set(name.toLowerCase(), name);
    }
  }
  // From the graph, someone without any mail can be chosen too: show what the list is narrowed to.
  if (mailFilter !== 'ALL' && !names.has(mailFilter.toLowerCase())) names.set(mailFilter.toLowerCase(), mailFilter);
  return [...names.values()];
}

function renderChips() {
  const box = $('chips');
  box.replaceChildren();
  for (const name of ['ALL', ...participants()]) {
    const button = el('button', {className: same(name, mailFilter) ? 'on' : '', textContent: name, type: 'button'});
    button.addEventListener('click', () => { mailFilter = name; refreshMail(); });
    box.append(button);
  }
}

function involves(m, name) {
  return same(m.sender, name) || (m.recipients || '').split(', ').some((r) => same(r, name));
}

function renderMail() {
  const list = $('mail');
  list.replaceChildren();
  const shown = mailMessages.filter((m) => mailFilter === 'ALL' || involves(m, mailFilter));
  $('mail-count').textContent = shown.length ? `${shown.length}` : '';
  for (const m of shown) {  // The API returns newest first.
    const item = el('li', {className: `msg ${m.importance}${openMail.has(m.id) ? ' open' : ''}`},
      el('div', {className: 'route'}, el('b', {textContent: m.sender}), ' → ', m.recipients,
        el('span', {className: 'imp', textContent: m.importance.toUpperCase()})),
      el('div', {className: 'subject', textContent: m.subject}),
      el('time', {textContent: ago(m.ts), title: m.ts}),
      el('div', {className: 'body', textContent: m.body}));
    item.addEventListener('click', () => {
      if (openMail.has(m.id)) openMail.delete(m.id); else openMail.add(m.id);
      item.classList.toggle('open');
    });
    list.append(item);
  }
  if (!shown.length) list.append(el('li', {className: 'hint', textContent: 'まだメールはありません。'}));
}

// Graph ------------------------------------------------------------------
// The small graph above the mail and the Planetarium share one model (web/graph.js).

const graph = OrreryGraph.createModel();
const miniGraph = OrreryGraph.createView($('orrery'), graph, {onPick: pickInGraph});
const planetarium = OrreryGraph.createView($('planetarium-graph'), graph, {large: true, onPick: pickInGraph});

function pickRemote(name) { mailFilter = name; refreshMail().catch(() => {}); }

/** Narrow the mail to the agent, and show it if it runs here. */
function pickInGraph(agent) {
  if (!agent) return;
  mailFilter = agent.name;
  $('planetarium').close();
  if (agentNamed(agent.name)) select(agent.name);
  refreshMail().catch(() => {});
}

function openPlanetarium() {
  if ($('planetarium').open) return;
  $('planetarium').showModal();
  miniGraph.stop();
  planetarium.start();
  planetarium.reset();
}

$('planetarium-btn').addEventListener('click', openPlanetarium);
$('graph-expand').addEventListener('click', openPlanetarium);
$('planetarium').addEventListener('close', () => { planetarium.stop(); miniGraph.start(); });
$('planetarium-close').addEventListener('click', () => $('planetarium').close());
$('planetarium-reset').addEventListener('click', () => planetarium.reset());
miniGraph.start();

// State ------------------------------------------------------------------

let lastAdaptersSig = '';
let lastModelsSig = '';
function renderAdapters() {
  const list = adapterList();
  const sig = list.map((a) => `${a.id}:${a.label}`).join('\n');
  const form = $('create-form');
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
  const form = $('create-form');
  const field = $('model-field');
  if (!form || !field) return;
  const adapter = adapterOf(form.elements.program.value);
  const supported = Boolean(adapter && adapter.supports_model);
  field.hidden = !supported;
  if (!supported) return;
  const input = form.elements.model;
  if (input) input.placeholder = adapter.model_placeholder || '';
  const hint = $('model-hint');
  if (hint) hint.textContent = adapter.model_hint || '';
  const models = Array.isArray(adapter.models) ? adapter.models : [];
  const sig = `${adapter.id}\n${models.join('\n')}`;
  if (sig === lastModelsSig) return;
  lastModelsSig = sig;
  const datalist = $('model-options');
  if (datalist) datalist.replaceChildren(...models.map((m) => el('option', {value: m})));
}

async function refresh() {
  if (reorderPending) return;
  const seq = ++stateSeq;
  try {
    const nextState = await api('GET', '/api/state');
    if (reorderPending || seq !== stateSeq) return;
    state = nextState;
  } catch (error) {
    showNotice(`host に接続できません: ${error.message}`);
    return;
  }
  if (state.agy_hub === false || state.agy_hub === 'other') {
    const message = state.agy_hub === 'other'
      ? 'Antigravity の orrery-hub が、このフォルダではない hub を起動する設定になっています。'
      : 'Antigravity に orrery-hub が登録されていません。';
    showNotice(message, 'REGISTER', async () => {
      await api('POST', '/api/agy/register-hub');
      refresh();
    });
  } else {
    showNotice('');
  }
  if (selected && !current()) selected = null;
  if (!selected && state.agents.length) selected = state.agents[0].name;
  renderAdapters();
  renderSummary();
  renderRoster();
  renderStage();
  graph.setState(state);
  graph.select(selected);
  OrreryGraph.legend($('planetarium-legend'), graph);
  refreshMail().catch(() => {});
}

function showNotice(text, label, action) {
  const box = $('notice');
  box.replaceChildren();
  box.hidden = !text;
  if (!text) return;
  box.append(el('span', {textContent: text}));
  if (label) {
    const button = el('button', {className: 'btn accent', textContent: label});
    button.addEventListener('click', () => action().catch((e) => alert(e.message)));
    box.append(button);
  }
}

// Actions ----------------------------------------------------------------

$('filter').addEventListener('input', renderRoster);

$('new-agent').addEventListener('click', () => {
  $('create-error').hidden = true;
  syncModelField();
  $('create').showModal();
});

$('create-form').elements.program.addEventListener('change', () => {
  $('create-form').elements.model.value = '';  // Another CLI does not know that model.
  syncModelField();
});

$('create-form').addEventListener('submit', async (event) => {
  if (event.submitter && event.submitter.value === 'cancel') return;
  event.preventDefault();
  const form = new FormData(event.target);
  try {
    // A blank name is fine: the host then picks a scientist's name.
    const created = await api('POST', '/api/agents', {
      name: form.get('name').trim(), program: form.get('program'), cwd: form.get('cwd').trim(),
      model: (form.get('model') || '').trim(),
      resume: form.get('resume') === 'on', start: true, ...size(),
    });
    $('create').close();
    event.target.reset();
    syncModelField();
    selected = created.name;
    await refresh();
  } catch (error) {
    $('create-error').textContent = error.message;
    $('create-error').hidden = false;
  }
});

// 参照…: the host opens Windows' own folder dialog on this desktop (a page
// cannot learn a folder's full path itself). It starts from what is typed,
// else the folder of the agent on stage.
$('browse').addEventListener('click', async () => {
  const input = $('create-form').elements.cwd;
  const button = $('browse');
  button.disabled = true;
  $('create-error').hidden = true;
  try {
    const {path} = await api('POST', '/api/pick-folder', {initial: input.value.trim() || (current() || {}).cwd || ''});
    if (path) input.value = path;
  } catch (error) {
    $('create-error').textContent = error.message;
    $('create-error').hidden = false;
  } finally {
    button.disabled = false;
  }
});

async function act(path, body) {
  try { await api('POST', path, body); } catch (error) { alert(error.message); }
  refresh();
}

$('mode-term').addEventListener('click', () => {
  stageMode = 'terminal';
  renderStage();
  const view = currentView();
  if (view) requestAnimationFrame(() => fitView(view));
});
$('mode-history').addEventListener('click', () => {
  stageMode = 'history';
  historySig = '';
  renderStage();
  refreshHistory(true);
});

$('btn-copy-name').addEventListener('click', async () => {
  const agent = current();
  if (!agent) return;
  if (await copyText(agent.name)) flashCopied($('btn-copy-name'));
});
$('btn-start').addEventListener('click', () => act(`/api/agents/${encodeURIComponent(selected)}/start`, {resume: false, ...size()}));
$('btn-resume').addEventListener('click', () => act(`/api/agents/${encodeURIComponent(selected)}/start`, {resume: true, ...size()}));
$('btn-stop').addEventListener('click', () => act(`/api/agents/${encodeURIComponent(selected)}/stop`));
$('btn-remove').addEventListener('click', async () => {
  const name = selected;
  if (!confirm(`${name} を roster から外します。動いていれば停止します。`)) return;
  try { await api('DELETE', `/api/agents/${encodeURIComponent(name)}`); } catch (error) { alert(error.message); }
  detach(name);
  selected = null;
  refresh();
});

// Pane resizers ----------------------------------------------------------

/**
 * Let a separator set the CSS length ``property``, and remember it.
 * ``axis`` is 'x' or 'y'; ``sign`` is -1 where moving right or down makes the pane smaller.
 */
function makeResizer(resizer, {pane, property, storage, axis, sign, standard, min, max}) {
  const root = document.documentElement;
  const at = (event) => (axis === 'x' ? event.clientX : event.clientY);
  const size = () => pane.getBoundingClientRect()[axis === 'x' ? 'width' : 'height'];
  const [less, more] = axis === 'x' ? ['ArrowLeft', 'ArrowRight'] : ['ArrowUp', 'ArrowDown'];
  const saved = () => Number(localStorage.getItem(storage));
  let drag = null;  // {id, from, size, last}

  const apply = (px) => {
    const value = Math.round(Math.max(min, Math.min(Math.max(min, max()), px)));
    root.style.setProperty(property, `${value}px`);
    return value;
  };
  const restore = () => apply(saved() >= min ? saved() : standard);  // NaN and 0 are not.
  const stop = (event) => {
    if (!drag || event.pointerId !== drag.id) return;
    resizer.classList.remove('dragging');
    document.body.classList.remove('resizing', axis);
    if (drag.last !== null) localStorage.setItem(storage, String(drag.last));
    drag = null;
  };

  resizer.addEventListener('pointerdown', (event) => {
    if (event.button !== 0 || document.body.classList.contains('resizing')) return;  // One at a time.
    event.preventDefault();
    drag = {id: event.pointerId, from: at(event), size: size(), last: null};
    resizer.classList.add('dragging');
    document.body.classList.add('resizing', axis);
    try { resizer.setPointerCapture(event.pointerId); } catch (_) {}
  });
  resizer.addEventListener('pointermove', (event) => {
    if (drag && event.pointerId === drag.id) drag.last = apply(drag.size + sign * (at(event) - drag.from));
  });
  resizer.addEventListener('pointerup', stop);
  resizer.addEventListener('pointercancel', stop);
  resizer.addEventListener('lostpointercapture', stop);  // E.g. hidden by a narrower window.
  resizer.addEventListener('dblclick', () => {
    localStorage.removeItem(storage);
    apply(standard);
  });
  resizer.addEventListener('keydown', (event) => {
    if (event.key !== less && event.key !== more) return;
    event.preventDefault();
    localStorage.setItem(storage, String(apply(size() + sign * (event.key === more ? 20 : -20))));
  });
  window.addEventListener('resize', restore);
  restore();
}

makeResizer($('mail-resizer'), {
  pane: document.querySelector('.pane.mail'), property: '--mail-w', storage: 'orrery-win.mail-width',
  axis: 'x', sign: -1, standard: 300, min: 200, max: () => Math.min(720, window.innerWidth - 270 - 320),
});
makeResizer($('graph-resizer'), {
  pane: document.querySelector('.mini-graph'), property: '--graph-h', storage: 'orrery-win.graph-height',
  axis: 'y', sign: 1, standard: 190, min: 80, max: () => window.innerHeight - 300,  // Some mail stays in view.
});

tick();
setInterval(tick, 1000);
refresh();
setInterval(refresh, 2000);
