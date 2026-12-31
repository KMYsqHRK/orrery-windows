'use strict';
// ORRERY for Windows: roster, one live terminal per agent, a composer, and
// the agents' mail. The host owns the terminals; this page only views them,
// so reloading it never stops an agent.

const $ = (id) => document.getElementById(id);
const ACTIVITY = {
  idle: 'waiting', busy: 'working', attention: 'needs you', starting: 'starting',
  stopped: 'stopped', exited: 'exited',
};
const WAITING = {
  'not running': 'not running', 'typing a notice': 'typing a notice', busy: 'until its work is done',
  'needs you': 'until you have answered it', starting: 'until it has started',
  'you typed in this terminal': 'you typed in this terminal; until it waits again',
  settling: 'in a moment', 'wake limit reached': 'hourly wake limit reached',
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
let historyOf = '';           // Whose conversation the history view holds.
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
  btn.title = 'Copied';
  btn._copyTimer = setTimeout(() => {
    btn.innerHTML = COPY_ICON;
    btn.classList.remove('copied');
    btn.title = 'Copy agent name';
  }, ms);
}

function makeCopyButton(name) {
  const btn = el('button', {
    type: 'button',
    className: 'copy-btn',
    title: 'Copy agent name',
    ariaLabel: `Copy ${name}`,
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
function effortOf(agent) { return agent.effort_used || agent.effort || ''; }
function shortModel(agent) { return modelOf(agent).split('/').pop() || modelOf(agent); }
function agentNamed(name) { return state.agents.find((a) => same(a.name, name)) || null; }
// Agents on paired PCs, named bob@pc2. Nothing here runs them; that PC may let this one look.
function remoteAgents() { return Array.isArray(state.remote_agents) ? state.remote_agents : []; }
function currentRemote() { return remoteAgents().find((a) => same(a.name, selected)) || null; }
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
    showNotice(`Could not save the order: ${error.message}`);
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
    if (agent.paused) badges.append(el('span', {className: 'tag warn', textContent: 'PAUSED', title: 'Hourly wake limit reached. It resumes by itself later.'}));
    if (agent.queued) badges.append(el('span', {className: 'tag', textContent: `✉ ${agent.queued}`,
      title: `Mail held back: ${WAITING[agent.waiting] || agent.waiting || 'until it waits for input'}`}));
    if (agent.unread) badges.append(el('span', {className: 'badge', textContent: agent.unread, title: 'Unread mail'}));
    const engineRow = el('span', {className: 'chips-row'},
      styledChip(agent.program, engineLabel(agent.program)));
    if (modelOf(agent) || effortOf(agent)) {
      engineRow.append(el('span', {className: 'chip model',
        title: `Model: ${modelOf(agent) || 'default'}${effortOf(agent) ? ` · effort: ${effortOf(agent)}` : ''}`},
      el('span', {textContent: shortModel(agent) || 'default'}), OrreryLauncher.pips(effortOf(agent))));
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
      list.append(el('li', {className: 'cards-sep', textContent: peer, title: `Paired PC: ${peer}`}));
    }
    const card = el('li', {
      className: `card remote${agent.connected ? '' : ' offline'}${same(agent.name, selected) ? ' selected' : ''}`,
      title: `Show ${agent.name}: conversation, screen and mail`,
    },
      face(agent.name),
      el('span', {className: 'cname-row'},
        el('span', {className: 'cname', textContent: agent.name}),
        makeCopyButton(agent.name)),
      el('span', {className: 'line'},
        styledChip(agent.program || '', engineLabel(agent.program) || 'AGENT'),
        el('span', {className: `dot ${agent.connected ? 'idle' : 'stopped'}`}),
        el('span', {className: 'text', textContent: agent.connected ? 'connected' : 'offline'})));
    card.addEventListener('click', () => pickRemote(agent.name));
    list.append(card);
  }
}

function renderStage() {
  const agent = current();
  const remote = currentRemote();
  const shown = agent || remote ? (agent || remote).name.toLowerCase() : '';
  if (historyOf !== shown) {  // At once: until the next answer, or without one, it is still the other agent's.
    historyOf = shown;
    historySig = '';
    $('history-view').replaceChildren();
  }
  $('stage-title').textContent = agent ? agent.name : remote ? remote.name : '—';
  document.querySelector('.pane.stage').classList.toggle('remote', Boolean(remote));
  $('stage-peer').hidden = !remote;
  $('stage-peer').textContent = remote ? `on ${remote.peer}` : '';
  const copyBtn = $('btn-copy-name');
  copyBtn.hidden = !agent && !remote;
  if ((agent || remote) && !copyBtn.classList.contains('copied')) {
    copyBtn.innerHTML = COPY_ICON;
    copyBtn.setAttribute('aria-label', `Copy ${(agent || remote).name}`);
  }
  $('stage-meta').textContent = agent
    ? [programLabel(agent.program), modelOf(agent), effortOf(agent), ACTIVITY[stateOf(agent)] || stateOf(agent), agent.cwd]
      .filter(Boolean).join(' · ')
    : '';
  const running = agent && agent.status === 'running';
  $('btn-start').hidden = !agent || running;
  $('btn-resume').hidden = !agent || running;
  $('btn-stop').hidden = !running;
  $('btn-remove').hidden = !agent;
  $('composer').hidden = !running;
  const adapter = agent || remote ? adapterOf((agent || remote).program) : null;
  const canHistory = Boolean(adapter && adapter.supports_history);
  $('stage-mode').hidden = !canHistory;
  $('mode-term').textContent = remote ? 'SCREEN' : 'TERMINAL';
  for (const [key, view] of terminals) view.el.hidden = !same(key, selected);
  if (remote) {
    renderRemoteStage(remote, canHistory);
    renderRemoteControls(remote);
    return;
  }
  for (const id of ['remote-ask', 'remote-composer', 'remote-result']) $(id).hidden = true;
  remoteAsked = $('remote-ask-text').textContent = '';
  $('remote-ask-keys').replaceChildren();
  $('remote-note').hidden = $('remote-screen').hidden = true;
  remoteView = null;  // Nothing of it is kept once another agent is on stage.
  $('remote-screen').textContent = '';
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
  if (agent) attach(agent.name);
  if (stageMode === 'history' && agent) refreshHistory();
}

async function refreshHistory(force = false) {
  const agent = current();
  if (!agent || stageMode !== 'history') return;
  try {
    const data = await api('GET', `/api/agents/${encodeURIComponent(agent.name)}/history?limit=120`);
    if (!same(agent.name, selected)) return;  // Another agent is on stage by now.
    renderHistory(agent.name, 'YOU', data.messages || [], force);
  } catch (_) {}
}

function renderHistory(name, user, msgs, force) {
  const box = $('history-view');
  const last = msgs[msgs.length - 1];
  const sig = `${name}:${msgs.length}:${last ? last.ts + (last.text || '').length + (last.tools || []).length : ''}`;
  if (!force && sig === historySig) return;
  historySig = sig;
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
  const prevScrollTop = box.scrollTop;
  box.replaceChildren();
  if (!msgs.length) {
    box.append(el('p', {className: 'h-empty', textContent: name.includes('@') ? 'No conversation yet.'
      : 'No conversation yet. Send a prompt and it shows up here.'}));
    return;
  }
  msgs.forEach((m, idx) => {
    if (m.role === 'system') {
      box.append(el('div', {className: 'h-sys', textContent: m.text}));
      return;
    }
    const card = el('div', {className: `h-msg ${m.role}`});
    const who = m.role === 'user' ? user : name;
    card.append(el('div', {className: 'h-meta'}, el('span', {textContent: who}), m.ts ? el('span', {textContent: ago(m.ts)}) : null));
    if (m.text) card.append(el('div', {textContent: m.text}));
    if (m.tools && m.tools.length) {
      const tkey = `${name}:${idx}:${m.ts || ''}`;
      const det = el('details', {className: 'h-tools', open: openHistoryTools.has(tkey)});
      det.addEventListener('toggle', () => {
        if (det.open) openHistoryTools.add(tkey); else openHistoryTools.delete(tkey);
      });
      det.append(el('summary', {textContent: `Tool calls (${m.tools.length})`}));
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
}

// Agents on paired PCs ----------------------------------------------------
// This host asks the other PC for the one on stage; that PC decides whether to answer.

const REMOTE_EVERY = 3000;
let remoteMode = 'history';  // 'history' | 'terminal': that PC's screen as text.
let remoteView = null;       // {name, data, problem}
let remoteAsking = null;     // The view being asked for.
let remoteTurn = 0;          // Only the answer to the latest request counts.

/** Why there is nothing, or nothing new, to see: what to say, and a command that helps. */
function remoteProblem(problem, peer) {
  switch (problem) {
    case 'no_access': return [`${peer} does not let this PC see its conversations and screens. To allow it, run this on ${peer}, and read the warning it shows before you answer:`,
      `python hub\\cli.py peer access ${state.node || '<name of this PC>'} full`];
    case 'no_such_agent': return [`This agent is no longer in the roster of ${peer}.`];
    case 'not_paired': return [`${peer} is not paired with this PC.`];
    case 'outdated': return [`ORRERY on ${peer} is too old for this. Update it there and restart its host. Mail works as before.`];
    case 'offline': return [`Cannot reach ${peer}. Check that it is on and connected to the network.`];
    case 'untrusted': return [`${peer} does not accept the connection from this PC. Unless its host is just restarting, run this here to see why:`,
      'python hub\\cli.py peer status'];
    case 'failed': return [`Could not load this from ${peer}. Trying again by itself.`];
    // Not an answer of the view: this page is newer than its host, or the host is gone.
    default: return ['Could not load this from the host on this PC. If ORRERY was just updated, restart the host here.'];
  }
}

function renderRemoteStage(remote, canHistory) {
  if (!remoteView || !same(remoteView.name, remote.name)) {
    remoteView = {name: remote.name, data: null, problem: ''};
    askRemote();
  }
  const {data, problem} = remoteView;
  const history = canHistory && remoteMode === 'history' && !(data && !data.supported);
  $('stage-mode').hidden = !canHistory || Boolean(data && !data.supported);
  $('mode-term').classList.toggle('on', !history);
  $('mode-history').classList.toggle('on', history);
  $('terminals').hidden = true;
  $('history-view').hidden = !history;
  $('remote-screen').hidden = history;
  const activity = data && (data.status === 'running' ? data.activity : data.status);
  $('stage-meta').textContent = [programLabel(remote.program),
    activity && (activity === 'attention' ? `needs an answer on ${remote.peer}` : ACTIVITY[activity] || activity),
    data && !data.operable && 'view only until ORRERY is updated and restarted on both PCs'].filter(Boolean).join(' · ');

  const note = $('remote-note');
  const [text, command] = problem ? remoteProblem(problem, remote.peer) : [''];
  const shown = text + (problem && data ? ' (Below is what was loaded last.)' : '');
  note.hidden = !problem;
  if (note.dataset.shown !== shown + command) {  // Leave a selection in it alone.
    note.dataset.shown = shown + command;
    note.replaceChildren(shown, ...(command ? [el('br'), el('code', {textContent: command})] : []));
  }
  if (!data) {
    historySig = '';
    $('history-view').replaceChildren(el('p', {className: 'h-empty', textContent: problem ? 'Nothing to show.' : 'Loading…'}));
    $('remote-screen').textContent = problem ? '' : 'Loading…';
    return;
  }
  if (history) renderHistory(remote.name, 'USER', data.messages, false);
  const screen = data.rows.join('\n').trimEnd() || '(the screen is empty)';
  if ($('remote-screen').textContent !== screen) $('remote-screen').textContent = screen;
}

// Operating them ..........................................................
// Everything here names the other PC, and shares no input with the agents of this one.

const ANSWER_PAUSE = 800;       // A question that just came up is not answered by a click meant for the last one.
const remoteDrafts = new Map(); // lower-case name -> {text, id}: id only while it is unknown whether it was done.
let remoteDraftOf = '';         // Whose draft is in the box.
let remoteAsked = '';           // The mark of the question on show.
let remoteResult = null;        // {name, text}
let remoteBusy = false;

function operationId() {
  return [...crypto.getRandomValues(new Uint8Array(16))].map((n) => n.toString(16).padStart(2, '0')).join('');
}

function remoteDraft(name) {
  const key = name.toLowerCase();
  if (!remoteDrafts.has(key)) remoteDrafts.set(key, {text: '', id: ''});
  return remoteDrafts.get(key);
}

function renderRemoteControls(remote) {
  const {data} = remoteView;
  const operable = Boolean(data && data.operable && data.status === 'running');
  const asking = operable && Boolean(data.question && data.seen);
  const composer = $('remote-composer'), prompt = $('remote-prompt');
  composer.hidden = !operable || asking;
  if (remoteDraftOf !== remote.name) {
    remoteDraftOf = remote.name;
    prompt.value = remoteDraft(remote.name).text;
    prompt.placeholder = `Runs on ${remote.peer}, not on this PC. ⏎ sends, ⇧⏎ starts a new line, Esc interrupts.`;
    $('remote-composer-name').textContent = remote.name;
    $('remote-send').textContent = `SEND TO ${remote.peer} ⏎`;
  }
  prompt.readOnly = $('remote-send').disabled = $('remote-interrupt').disabled = remoteBusy;

  $('remote-ask').hidden = !asking;
  if (!asking) remoteAsked = '';
  else if (remoteAsked !== data.seen) renderQuestion(remote, data);
  for (const button of $('remote-ask-keys').children) button.disabled = remoteBusy || Date.now() < Number(button.dataset.from);

  const result = remoteResult && same(remoteResult.name, remote.name) ? remoteResult.text : '';
  $('remote-result').hidden = !result;
  if ($('remote-result').textContent !== result) $('remote-result').textContent = result;
}

function renderQuestion(remote, {question, seen}) {
  remoteAsked = seen;
  $('remote-ask-title').textContent = `${remote.name} asks. Your answer takes effect on ${remote.peer}:`;
  $('remote-ask-text').textContent = question;
  const numbers = new Set(question.split('\n').map((line) => /^[\s│]*(?:[❯>]\s*)?([1-9])\.\s/.exec(line)).filter(Boolean).map((m) => m[1]));
  const keys = [...[...numbers].sort().map((n) => [n, n]), ...(/\(y\/n\)/i.test(question) ? [['Y', 'y'], ['N', 'n']] : []),
    ['↑', '\x1b[A'], ['↓', '\x1b[B'], ['⏎ ENTER', '\r'], ['ESC', '\x1b']];
  $('remote-ask-keys').replaceChildren(...keys.map(([label, key]) => {
    const button = el('button', {type: 'button', className: 'btn', textContent: label});
    button.dataset.from = Date.now() + ANSWER_PAUSE;
    button.addEventListener('click', () => operate(remote, {kind: 'answer', key, seen}));
    return button;
  }));
  setTimeout(() => { if (remoteAsked === seen) renderStage(); }, ANSWER_PAUSE + 20);
}

/** What became of an operation that did not simply go through. */
function operationProblem(problem, peer, kind) {
  switch (problem) {
    case 'needs_answer': return 'Not sent: the agent is asking something. Answer that first.';
    case 'not_entered': return 'A question came up while your prompt was being typed there, so Enter was not pressed. The text may still be in its prompt box: look at SCREEN before you send it again.';
    case 'no_question': return 'Nothing was pressed: the question is gone.';
    case 'changed': return 'Nothing was pressed: the question changed, or someone pressed a key there. Look at it again.';
    case 'not_running': return `Not done: the agent is not running on ${peer}.`;
    case 'bad_request': return 'Not done: this cannot be sent.';
    case 'no_access': case 'no_such_agent': case 'not_paired': case 'outdated': case 'offline': case 'untrusted':
      return `Not done. ${remoteProblem(problem, peer).join(' ')}`;
    default: return `No answer came back, so it is not known whether ${peer} did this. Look at the conversation or SCREEN first.${kind === 'submit' ? ` If you send the same text again, ${peer} recognizes it and does not run it twice.` : ''}`;
  }
}
const NOT_DONE = new Set(['needs_answer', 'not_entered', 'no_question', 'changed', 'not_running', 'bad_request', 'no_access',
  'no_such_agent', 'not_paired', 'outdated', 'offline', 'untrusted']);

/** Resolves to '' when done, else to why not; never tries again by itself. */
async function operate(remote, operation) {
  if (remoteBusy) return 'busy';
  remoteBusy = true;
  remoteResult = null;
  renderStage();
  let problem = '';
  try {
    await api('POST', `/api/remote/${encodeURIComponent(remote.name)}/act`, {id: operationId(), ...operation});
  } catch (error) {
    problem = NOT_DONE.has(error.message) ? error.message : 'unknown';
    remoteResult = {name: remote.name, text: operationProblem(problem, remote.peer, operation.kind)};
  }
  await new Promise((resolve) => setTimeout(resolve, 300));  // The CLI there draws what came of it.
  if (remoteView && same(remoteView.name, remote.name)) await askRemote(true);
  remoteBusy = false;
  renderStage();
  return problem;
}

$('remote-prompt').addEventListener('input', () => {
  // Another text is another operation.
  remoteDrafts.set(remoteDraftOf.toLowerCase(), {text: $('remote-prompt').value, id: ''});
});

$('remote-composer').addEventListener('submit', async (event) => {
  event.preventDefault();
  const remote = currentRemote();
  if (!remote || remoteBusy || !same(remote.name, remoteDraftOf)) return;
  const draft = remoteDraft(remote.name);
  if (!draft.text.trim()) return;
  draft.id = draft.id || operationId();
  const problem = await operate(remote, {kind: 'submit', id: draft.id, text: draft.text});
  if (!problem) draft.text = '';
  if (problem !== 'unknown') draft.id = '';
  if (same(remoteDraftOf, remote.name)) $('remote-prompt').value = draft.text;
});

$('remote-prompt').addEventListener('keydown', (event) => {
  if (event.isComposing) return;
  if (event.key === 'Enter' && !event.shiftKey) {
    event.preventDefault();
    $('remote-composer').requestSubmit();
  } else if (event.key === 'Escape') {
    event.preventDefault();
    $('remote-interrupt').click();
  }
});

$('remote-interrupt').addEventListener('click', () => {
  const remote = currentRemote();
  if (remote) operate(remote, {kind: 'interrupt'});
});

/** ``anew``: what is being loaded already may be from before. */
async function askRemote(anew = false) {
  const view = remoteView;
  if (!view || document.hidden || (remoteAsking === view && anew !== true)) return;
  remoteAsking = view;
  const turn = ++remoteTurn;
  try {
    const data = await api('GET', `/api/remote/${encodeURIComponent(view.name)}/view`);
    if (turn !== remoteTurn) return;
    view.data = data;
    view.problem = '';
  } catch (error) {
    if (turn !== remoteTurn) return;
    view.problem = error.message || 'host';
    // No longer ours to see. After other problems, what was seen last stays.
    if (['no_access', 'no_such_agent', 'not_paired'].includes(view.problem)) view.data = null;
  } finally {
    if (turn === remoteTurn) remoteAsking = null;
  }
  if (remoteView === view) renderStage();
}

function select(name) {
  if (!same(name, selected)) {  // These were about the other agent.
    hideNote();
    remoteResult = null;
  }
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
  note.textContent = sent ? '📎 Image attached to the agent\'s prompt. Write on and send.'
    : 'Could not attach the image (not connected to the terminal).';
  note.hidden = false;
  clearTimeout(noteTimer);
  noteTimer = setTimeout(hideNote, 6000);
});

$('btn-interrupt').addEventListener('click', () => send(currentView(), {type: 'interrupt'}));

// Mail -------------------------------------------------------------------

let lastMail = '';
async function refreshMail() {
  if (remoteAgents().length && !document.hidden) {
    api('GET', '/api/remote-mail').then(({mail}) => graph.addRemoteMail(mail)).catch(() => {});
  }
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
  if (!shown.length) list.append(el('li', {className: 'hint', textContent: 'No mail yet.'}));
}

// Graph ------------------------------------------------------------------
// The small graph above the mail and the Planetarium share one model (web/graph.js).

const graph = OrreryGraph.createModel();
const miniGraph = OrreryGraph.createView($('orrery'), graph, {onPick: pickInGraph});
const planetarium = OrreryGraph.createView($('planetarium-graph'), graph, {large: true, onPick: pickInGraph});

function pickRemote(name) {
  mailFilter = name;
  select(name);
  refreshMail().catch(() => {});
}

/** Narrow the mail to the agent, and put it on stage. */
function pickInGraph(agent) {
  if (!agent) return;
  mailFilter = agent.name;
  $('planetarium').close();
  if (agentNamed(agent.name) || remoteAgents().some((a) => same(a.name, agent.name))) select(agent.name);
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

async function refresh() {
  if (reorderPending) return;
  const seq = ++stateSeq;
  try {
    const nextState = await api('GET', '/api/state');
    if (reorderPending || seq !== stateSeq) return;
    state = nextState;
  } catch (error) {
    showNotice(`Cannot reach the host: ${error.message}`);
    return;
  }
  if (state.agy_hub === false || state.agy_hub === 'other') {
    const message = state.agy_hub === 'other'
      ? 'orrery-hub in Antigravity is set to start the hub of another folder.'
      : 'orrery-hub is not registered in Antigravity.';
    showNotice(message, 'REGISTER', async () => {
      await api('POST', '/api/agy/register-hub');
      refresh();
    });
  } else {
    showNotice('');
  }
  if (selected && !current() && !currentRemote()) selected = null;
  if (!selected && state.agents.length) selected = state.agents[0].name;
  launcher.update(state);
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

const launcher = OrreryLauncher.mount($('create'), {
  async create(values) {
    // A blank name is fine: the host then picks a scientist's name.
    const created = await api('POST', '/api/agents', {...values, start: true, ...size()});
    selected = created.name;
    refresh();
  },
  // The host opens Windows' own folder dialog on this desktop (a page cannot
  // learn a folder's full path itself). It starts from what is typed, else the
  // folder of the agent on stage.
  async pickFolder(typed) {
    return (await api('POST', '/api/pick-folder', {initial: typed || (current() || {}).cwd || ''})).path;
  },
});
$('new-agent').addEventListener('click', () => launcher.open());

async function act(path, body) {
  try { await api('POST', path, body); } catch (error) { alert(error.message); }
  refresh();
}

$('mode-term').addEventListener('click', () => {
  if (currentRemote()) remoteMode = 'terminal'; else stageMode = 'terminal';
  renderStage();
  const view = currentView();
  if (view) requestAnimationFrame(() => fitView(view));
});
$('mode-history').addEventListener('click', () => {
  historySig = '';
  if (currentRemote()) {
    remoteMode = 'history';
    renderStage();
    $('history-view').scrollTop = $('history-view').scrollHeight;
    return;
  }
  stageMode = 'history';
  renderStage();
  refreshHistory(true);
});

$('btn-copy-name').addEventListener('click', async () => {
  const agent = current() || currentRemote();
  if (!agent) return;
  if (await copyText(agent.name)) flashCopied($('btn-copy-name'));
});
$('btn-start').addEventListener('click', () => act(`/api/agents/${encodeURIComponent(selected)}/start`, {resume: false, ...size()}));
$('btn-resume').addEventListener('click', () => act(`/api/agents/${encodeURIComponent(selected)}/start`, {resume: true, ...size()}));
$('btn-stop').addEventListener('click', () => act(`/api/agents/${encodeURIComponent(selected)}/stop`));
$('btn-remove').addEventListener('click', async () => {
  const name = selected;
  if (!confirm(`Remove ${name} from the roster? If it is running, it will be stopped.`)) return;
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
setInterval(askRemote, REMOTE_EVERY);
document.addEventListener('visibilitychange', () => askRemote());
