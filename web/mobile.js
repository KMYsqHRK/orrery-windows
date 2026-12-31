'use strict';

const $ = (id) => document.getElementById(id);
const ACTIVITY = {
  idle: 'waiting', busy: 'working', attention: 'needs you', starting: 'starting',
  stopped: 'stopped', exited: 'exited',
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
    className: 'm-copy-btn',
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
function remoteAgents() { return Array.isArray(state.remote_agents) ? state.remote_agents : []; }
function currentRemote() { return remoteAgents().find((a) => same(a.name, selected)) || null; }
function stateOf(agent) { return agent.status === 'running' ? agent.activity : agent.status; }
/** The model an agent answers with, else the one it was created with. */
function modelOf(agent) { return agent.model_used || agent.model || ''; }
function effortOf(agent) { return agent.effort_used || agent.effort || ''; }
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
  if (tab === 'chat') refreshChat(true); else renderChatHeader();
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
    remote.dismiss();
    $('m-history').replaceChildren();  // Until its own is here, or if it never comes.
    $('m-screen').textContent = '';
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
    attn ? el('span', {style: 'color:var(--amber);font-weight:600', textContent: `· ${attn} need you`}) : null,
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
  $('m-agents-empty').hidden = state.agents.length + remoteAgents().length > 0;
  for (const agent of state.agents) {
    const hay = `${agent.name} ${programLabel(agent.program)} ${modelOf(agent)} ${agent.cwd}`.toLowerCase();
    if (q && !hay.includes(q)) continue;
    const s = stateOf(agent);
    const running = agent.status === 'running';
    const card = el('li', {
      className: `m-card${same(agent.name, selected) ? ' selected' : ''}${s === 'attention' ? ' attention' : ''}`,
    });
    const subParts = [shortModel(agent), effortOf(agent), folderName(agent.cwd)].filter(Boolean);
    const top = el('div', {className: 'm-card-top'},
      face(agent),
      el('div', {className: 'm-card-info'},
        el('div', {className: 'm-card-name'},
          el('span', {className: 'm-card-name-text', textContent: agent.name}),
          makeCopyButton(agent.name),
          styledPill(agent.program),
          s === 'attention' ? el('span', {className: 'm-pill attn', textContent: 'needs you'}) : null,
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
  renderRemoteAgents(list, q);
}

function renderRemoteAgents(list, q) {
  const shown = remoteAgents().filter((a) => !q || `${a.name} ${programLabel(a.program)}`.toLowerCase().includes(q))
    .sort((a, b) => a.peer.localeCompare(b.peer) || a.name.localeCompare(b.name));
  let peer = null;
  for (const agent of shown) {
    if (agent.peer !== peer) {
      peer = agent.peer;
      list.append(el('li', {className: 'm-peer-head', textContent: `on ${peer}`}));
    }
    const card = el('li', {
      className: `m-card remote${agent.connected ? '' : ' offline'}${same(agent.name, selected) ? ' selected' : ''}`,
    }, el('div', {className: 'm-card-top'},
      face(agent),
      el('div', {className: 'm-card-info'},
        el('div', {className: 'm-card-name'},
          el('span', {className: 'm-card-name-text', textContent: agent.name}), makeCopyButton(agent.name), styledPill(agent.program)),
        el('div', {className: 'm-card-foot'},
          el('span', {className: `dot ${agent.connected ? 'idle' : 'stopped'}`}),
          el('span', {textContent: agent.connected ? 'connected' : 'offline'})),
      ),
    ));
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

function renderQuickButtons(attnText, program) {
  const permission = OrreryRemote.permissionKeys(attnText);
  const nums = permission ? [] : detectOptionNumbers(attnText);
  const enter = program === 'opencode' ? '' : '\r';  // There a number answers at once; Enter would answer the next question.
  const sig = `${permission ? 'permission' : nums.join(',')}|${enter}`;
  if (sig === quickSig) return;
  quickSig = sig;
  const row = $('m-quick-row');
  const nodes = [el('span', {className: 'm-quick-label', textContent: 'Needs you'})];
  for (const n of nums) {
    const btn = el('button', {
      type: 'button',
      className: n === 1 ? 'm-qbtn accent' : 'm-qbtn',
      textContent: String(n),
    });
    btn.dataset.input = `${n}${enter}`;
    nodes.push(btn);
  }
  for (const [label, seq, cls, aria] of permission ? permission.map(([label, key]) =>
    [label, key, key === '\r' ? 'm-qbtn accent' : 'm-qbtn danger', '']) : [
    ['↑', '\x1b[A', 'm-qbtn', 'Up'],
    ['↓', '\x1b[B', 'm-qbtn', 'Down'],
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
  const agent = current(), there = currentRemote();
  const copyBtn = $('m-btn-copy-name');
  if (there) {
    if (activeTab === 'chat') renderRemoteChat(there);
    else hideRemoteChat();  // It is not kept up to date there, so it must not be there on coming back.
    return;
  }
  hideRemoteChat();
  if (!agent) {
    $('m-chat-name').textContent = 'No agent selected';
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
    copyBtn.setAttribute('aria-label', `Copy ${agent.name}`);
  }
  $('m-chat-status').textContent = ACTIVITY[s] || s;
  $('m-chat-dot').className = `dot ${s}`;
  $('m-btn-resume').hidden = running;
  $('m-btn-start').hidden = running;
  $('m-composer').hidden = !running;

  $('m-view-history').disabled = false;
  if (!userPickedView) {
    const adapter = adapterOf(agent.program);
    chatView = (adapter && adapter.supports_history) ? 'history' : 'screen';
  }
  const showQuick = running && s === 'attention';
  $('m-quick').hidden = !showQuick;
  const attnText = (agent.attention_text || '').trim();
  if (showQuick) renderQuickButtons(attnText, agent.program);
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

// An agent on another PC (web/remote.js). Everything here names that PC, and
// shares no input with the agents of this one.

const remote = OrreryRemote.create({api, node: () => state.node, changed: () => renderChatHeader()});
const REMOTE_PARTS = ['m-remote-bar', 'm-remote-note', 'm-remote-result', 'm-remote-ask', 'm-remote-composer'];
let remoteDraftOf = '';  // Whose draft is in the box.
let remoteAsked = '';    // The mark of the question on show.

function hideRemoteChat() {
  remote.show(null);
  for (const id of REMOTE_PARTS) $(id).hidden = true;
  remoteAsked = $('m-remote-ask-text').textContent = '';
  $('m-remote-ask-keys').replaceChildren();
}

function renderRemoteChat(agent) {
  const {data, problem} = remote.show(agent);
  const adapter = adapterOf(agent.program);
  const canHistory = Boolean(adapter && adapter.supports_history) && !(data && !data.supported);
  if (!canHistory) chatView = 'screen';
  else if (!userPickedView) chatView = 'history';
  for (const id of ['m-btn-resume', 'm-btn-start', 'm-quick', 'm-attn-preview', 'm-composer']) $(id).hidden = true;

  const activity = data && (data.status === 'running' ? data.activity : data.status);
  const copyBtn = $('m-btn-copy-name');
  $('m-chat-name').textContent = agent.name;
  copyBtn.hidden = false;
  if (!copyBtn.classList.contains('copied')) {
    copyBtn.innerHTML = COPY_ICON;
    copyBtn.setAttribute('aria-label', `Copy ${agent.name}`);
  }
  $('m-chat-status').textContent = '';
  $('m-chat-dot').className = `dot ${activity || (agent.connected ? '' : 'stopped')}`;
  $('m-remote-bar').hidden = false;
  $('m-remote-bar').replaceChildren(el('b', {textContent: `on ${agent.peer}`}), ['', programLabel(agent.program),
    activity && (ACTIVITY[activity] || activity),
    data && !data.operable && 'view only until ORRERY is updated and restarted on both PCs'].filter((x) => x || x === '').join(' · '));

  const [why, command] = problem ? OrreryRemote.viewProblem(problem, agent.peer, state.node) : [''];
  const note = $('m-remote-note'), said = why + (problem && data ? ' (Below is what was loaded last.)' : '');
  note.hidden = !problem;
  if (note.dataset.shown !== said + command) {  // Leave a selection in it alone.
    note.dataset.shown = said + command;
    note.replaceChildren(said, ...(command ? [el('code', {textContent: command})] : []));
  }

  $('m-view-history').disabled = !canHistory;
  $('m-view-history').classList.toggle('on', chatView === 'history');
  $('m-view-screen').classList.toggle('on', chatView === 'screen');
  $('m-history').hidden = chatView !== 'history';
  $('m-screen').hidden = chatView !== 'screen';
  const box = chatView === 'history' ? $('m-history') : $('m-screen'), height = box.clientHeight;
  renderRemoteControls(agent);  // First, since what it shows takes room from the box.
  if (data && chatView === 'history') showMessages(agent.name, 'USER', data);
  else if (data) showScreen(agent.name, data.rows);
  else {
    const text = problem ? 'Nothing to show.' : 'Loading…';
    historySig = screenSig = '';
    $('m-history').replaceChildren(el('p', {className: 'm-empty', textContent: text}));
    $('m-screen').textContent = text;
    $('m-jump-bottom').hidden = true;
  }
  if (data && pinnedBottom && box.clientHeight !== height) scrollToBottom(box);
}

function renderRemoteControls(agent) {
  const question = remote.question(), prompt = $('m-remote-prompt');
  if (remoteDraftOf !== agent.name) {
    remoteDraftOf = agent.name;
    setRemotePrompt(remote.draft(agent.name));
    prompt.placeholder = `Runs on ${agent.peer}…`;
    $('m-remote-to').textContent = `To ${agent.name}. Runs on ${agent.peer}, not on this PC.`;
  }
  $('m-remote-composer').hidden = !remote.operable() || Boolean(question);
  prompt.readOnly = $('m-remote-send').disabled = $('m-remote-stop').disabled = remote.busy;

  $('m-remote-ask').hidden = !question;
  if (!question) remoteAsked = '';
  else if (remoteAsked !== question.seen) {
    const {text, seen} = question;
    remoteAsked = seen;
    $('m-remote-ask-title').textContent = `${agent.name} asks. Your answer takes effect on ${agent.peer}:`;
    $('m-remote-ask-text').textContent = text;
    $('m-remote-ask-text').scrollTop = 0;  // What it is about comes first.
    $('m-remote-ask-keys').replaceChildren(...OrreryRemote.answerKeys(text).map(([label, key]) => {
      const button = el('button', {type: 'button', className: `m-qbtn${key === '\x1b' ? ' danger' : ''}`, textContent: label});
      button.addEventListener('click', () => remote.operate(agent, {kind: 'answer', key, seen}));
      return button;
    }));
  }
  for (const button of $('m-remote-ask-keys').children) button.disabled = !question || !question.ready;

  const result = remote.result();
  $('m-remote-result').hidden = !result;
  if ($('m-remote-result').textContent !== result) $('m-remote-result').textContent = result;
}

function setRemotePrompt(text) {
  $('m-remote-prompt').value = text;
  growPrompt($('m-remote-prompt'));
}

function growPrompt(box) {
  box.style.height = 'auto';
  if (box.value) box.style.height = `${Math.min(box.scrollHeight, 110)}px`;
}

function scrollToBottom(box) {
  box.scrollTop = box.scrollHeight;
  pinnedBottom = true;
  $('m-jump-bottom').hidden = true;
}

async function refreshChat(force = false) {
  if (activeTab !== 'chat') return;
  if (currentRemote()) {
    if (force) renderChatHeader();
    remote.ask();
    return;
  }
  const agent = current(), view = chatView;
  if (!agent) return;
  const gone = () => !same(agent.name, selected) || chatView !== view;  // Another one was picked meanwhile.
  if (view === 'history') {
    try {
      const data = await api('GET', `/api/agents/${encodeURIComponent(agent.name)}/history?limit=120`);
      if (gone()) return;
      if (!data.supported && !userPickedView) {
        chatView = 'screen';
        renderChatHeader();
        refreshChat(true);
        return;
      }
      showMessages(agent.name, 'YOU', data, force);
    } catch (_) {}
  } else {
    try {
      const data = await api('GET', `/api/agents/${encodeURIComponent(agent.name)}/screen`);
      if (!gone()) showScreen(agent.name, data.rows || [], force);
    } catch (_) {
      if (!gone()) $('m-screen').textContent = '(not running)';
    }
  }
}

function showScreen(name, rows, force = false) {
  const pre = $('m-screen');
  const text = rows.join('\n').trimEnd() || '(the screen is empty)';
  const sig = `${name}:${text}`;
  if (!force && sig === screenSig) return;
  screenSig = sig;
  pre.textContent = text;
  if (pinnedBottom || force) scrollToBottom(pre);
}

function showMessages(name, user, data, force = false) {
  const box = $('m-history');
  const msgs = data.messages || [];
  const last = msgs[msgs.length - 1];
  const sig = `${name}:${msgs.length}:${last ? `${last.ts}:${(last.text || '').length}:${(last.tools || []).length}` : ''}`;
  if (!force && sig === historySig) return;
  historySig = sig;
  const prevScrollTop = box.scrollTop;
  box.replaceChildren();
  if (!msgs.length) {
    box.append(el('p', {
      className: 'm-empty',
      textContent: data.supported
        ? 'No conversation yet.\nSend a prompt below, or see the live screen in the Screen tab.'
        : 'No history view for this agent. See the Screen tab.',
    }));
    return;
  }
  msgs.forEach((m, idx) => {
    if (m.role === 'system') {
      box.append(el('div', {className: 'm-sys', textContent: m.text}));
      return;
    }
    const card = el('div', {className: `m-msg ${m.role}`});
    card.append(el('div', {className: 'm-msg-meta'},
      el('span', {textContent: m.role === 'user' ? user : name}),
      m.ts ? el('span', {textContent: ago(m.ts)}) : null,
    ));
    // Only the agent's replies are Markdown; a user's own text (pasted code, <tags>)
    // stays verbatim as it was typed.
    if (m.text) card.append(m.role === 'assistant'
      ? el('div', {className: 'md', innerHTML: OrreryMd.render(m.text)})
      : el('div', {textContent: m.text}));
    if (m.tools && m.tools.length) {
      const tkey = `${name}:${idx}:${m.ts || ''}`;
      const det = el('details', {className: 'm-tools', open: openTools.has(tkey)});
      det.addEventListener('toggle', () => {
        if (det.open) openTools.add(tkey); else openTools.delete(tkey);
      });
      det.append(el('summary', {textContent: `Tools (${m.tools.length})`}));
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
}

async function refreshMail() {
  if (remoteAgents().length && !document.hidden) {
    api('GET', '/api/remote-mail').then(({mail}) => graph.addRemoteMail(mail)).catch(() => {});
  }
  try {
    const data = await api('GET', '/api/mail/recent?limit=80');
    mailMessages = data.messages || [];
    graph.addMail(mailMessages);
    renderMail();
  } catch (_) {}
}

function renderMail() {
  const names = ['ALL', ...state.agents.map((a) => a.name)];
  // Of the many on other PCs, only the one in the chat.
  names.push(...remoteAgents().filter((a) => same(a.name, selected) || a.name === mailFilter).map((a) => a.name));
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
      el('div', {className: 'm-mail-body md', innerHTML: OrreryMd.render(m.body)}),
    );
    item.addEventListener('click', (e) => {
      if (e.target.closest('a')) return;  // A link inside the body opens, it does not close the mail.
      if (openMail.has(m.id)) openMail.delete(m.id); else openMail.add(m.id);
      item.classList.toggle('open');
    });
    list.append(item);
  }
}

async function refresh() {
  try {
    state = await api('GET', '/api/state');
  } catch (_) {
    return;
  }
  if (selected && !current() && !currentRemote()) selected = null;
  if (!selected && state.agents.length) selected = state.agents[0].name;
  launcher.update(state);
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
    if (agent) selectAgent(agent.name);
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
promptEl.addEventListener('input', () => growPrompt(promptEl));

$('m-remote-prompt').addEventListener('input', () => {
  remote.edit(remoteDraftOf, $('m-remote-prompt').value);
  growPrompt($('m-remote-prompt'));
});

$('m-remote-composer').addEventListener('submit', async (event) => {
  event.preventDefault();
  const agent = currentRemote();
  if (!agent || remote.busy || !same(agent.name, remoteDraftOf)) return;
  pinnedBottom = true;
  await remote.submit(agent);
  if (same(remoteDraftOf, agent.name)) setRemotePrompt(remote.draft(agent.name));
});

$('m-remote-stop').addEventListener('click', () => {
  const agent = currentRemote();
  if (agent) remote.operate(agent, {kind: 'interrupt'});
});

$('m-remote-prompt').addEventListener('keydown', (event) => {
  if (event.isComposing || event.keyCode === 229) return;
  if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
    event.preventDefault();
    $('m-remote-composer').requestSubmit();
  } else if (event.key === 'Escape') {
    event.preventDefault();
    if ($('m-remote-prompt').value) $('m-remote-prompt').blur(); else $('m-remote-stop').click();
  }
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
  if (activeTab === 'chat' && event.key === '/') {
    const box = [promptEl, $('m-remote-prompt')].find((b) => !b.closest('form').hidden);
    if (box) {
      event.preventDefault();
      box.focus();
      return;
    }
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
  const agent = current() || currentRemote();
  if (!agent) return;
  if (await copyText(agent.name)) flashCopied($('m-btn-copy-name'));
});

const launcher = OrreryLauncher.mount($('m-create'), {
  async create(values) {
    const created = await api('POST', '/api/agents', {...values, start: true, rows: 30, cols: 100});
    selectAgent(created.name, true);
    refresh();
  },
});
$('m-new-btn').addEventListener('click', () => launcher.open());

if (new URLSearchParams(location.search).get('agent')) {
  switchTab('chat');
}
refresh();
setInterval(refresh, 2500);
