'use strict';
// An agent on a paired PC, seen and operated from here: what the desktop's page
// and the phone's have in common. It draws nothing.
//
//   const remote = OrreryRemote.create({api, node: () => name of this PC, changed});
//   remote.show(agent);   the agent on stage, or null; loads it if it is another one
//   remote.ask();         load it again; changed() is called when there is news
//   remote.question()     what to answer; not ready until the view is fresh, and a moment after
//   remote.view           {name, data, problem} of the agent on stage, or null
//
// Nothing here sends an operation again by itself. One whose answer got lost
// keeps its id, so that the person may send it again without it being done twice.
window.OrreryRemote = (function () {
  const ANSWER_PAUSE = 800;  // A question that just came up is not answered by a tap meant for the last one.
  const NOT_DONE = new Set(['needs_answer', 'not_entered', 'no_question', 'changed', 'not_running', 'bad_request', 'no_access',
    'no_such_agent', 'not_paired', 'outdated', 'offline', 'untrusted']);

  const key = (name) => String(name || '').toLowerCase();

  /** Why there is nothing to see, and a command that helps, if one does. */
  function viewProblem(problem, peer, node) {
    switch (problem) {
      case 'no_access': return [`${peer} does not let this PC see its conversations and screens. To allow it, run this on ${peer}, and read the warning it shows before you answer:`,
        `python hub\\cli.py peer access ${node || '<name of this PC>'} full`];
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

  /** What became of an operation that did not simply go through. */
  function operationProblem(problem, peer, node, kind) {
    switch (problem) {
      case 'needs_answer': return 'Not sent: the agent is asking something. Answer that first.';
      case 'not_entered': return 'A question came up while your prompt was being typed there, so Enter was not pressed. The text may still be in its prompt box: look at SCREEN before you send it again.';
      case 'no_question': return 'Nothing was pressed: the question is gone.';
      case 'changed': return 'Nothing was pressed: the question changed, or someone pressed a key there. Look at it again.';
      case 'not_running': return `Not done: the agent is not running on ${peer}.`;
      case 'bad_request': return 'Not done: this cannot be sent.';
      case 'no_access': case 'no_such_agent': case 'not_paired': case 'outdated': case 'offline': case 'untrusted':
        return `Not done. ${viewProblem(problem, peer, node).join(' ')}`;
      default: return `No answer came back, so it is not known whether ${peer} did this. Look at the conversation or SCREEN first.${kind === 'submit' ? ` If you send the same text again, ${peer} recognizes it and does not run it twice.` : ''}`;
    }
  }

  /**
   * OpenCode's permission prompt: its options stand side by side without numbers, and which one is
   * chosen shows only by its colour. Enter takes the first, Esc rejects; no arrows, so it stays so.
   */
  function permissionKeys(question) {
    return /^[\s┃]*Allow once\s+(?:Always allow|Allow always)\s+Reject\b/m.test(question)
      ? [['Allow once', '\r'], ['Reject', '\x1b']] : null;
  }

  /** The keys worth a button for this question: [label, key]. */
  function answerKeys(question) {
    const permission = permissionKeys(question);
    if (permission) return permission;
    const numbers = new Set(question.split('\n').map((line) => /^[\s│]*(?:[❯>]\s*)?([1-9])\.\s/.exec(line)).filter(Boolean).map((m) => m[1]));
    return [...[...numbers].sort().map((n) => [n, n]), ...(/\(y\/n\)/i.test(question) ? [['Y', 'y'], ['N', 'n']] : []),
      ['↑', '\x1b[A'], ['↓', '\x1b[B'], ['⏎ ENTER', '\r'], ['ESC', '\x1b']];
  }

  function operationId() {  // Not randomUUID(): over plain http there is none.
    return [...crypto.getRandomValues(new Uint8Array(16))].map((n) => n.toString(16).padStart(2, '0')).join('');
  }

  function create({api, node, changed}) {
    const drafts = new Map();  // key -> {text, id}: id only while it is unknown whether it was done.
    let asking = null;         // The view being asked for.
    let turn = 0;              // Only the answer to the latest request counts.
    let result = null;         // {name, text}: what became of the last operation, if there is something to say.
    let fresh = false;         // Whether the view is what is there now, as far as we know.
    let asked = '', readyAt = 0;  // The mark of the question on show, and when it may be answered.

    const on = (name) => Boolean(remote.view) && key(remote.view.name) === key(name);

    const remote = {
      view: null, busy: false,

      show(agent) {
        if (!agent) {
          remote.view = null;  // Nothing of it is kept once another agent is on stage.
          asked = '';
        } else if (!on(agent.name)) {
          remote.view = {name: agent.name, data: null, problem: ''};
          fresh = false;
          asked = '';
          remote.ask();
        }
        return remote.view;
      },

      /** ``anew``: what is being loaded already may be from before. */
      async ask(anew = false) {
        const view = remote.view;
        if (!view || document.hidden || (asking === view && !anew)) return;
        asking = view;
        const mine = ++turn;
        try {
          const data = await api('GET', `/api/remote/${encodeURIComponent(view.name)}/view`);
          if (mine !== turn) return;
          view.data = data;
          view.problem = '';
          if (!fresh) asked = '';  // Nobody was looking: even the same question gets its pause again.
          fresh = true;
        } catch (error) {
          if (mine !== turn) return;
          fresh = false;
          view.problem = error.message || 'host';
          // No longer ours to see. After other problems, what was seen last stays.
          if (['no_access', 'no_such_agent', 'not_paired'].includes(view.problem)) view.data = null;
        } finally {
          if (mine === turn) asking = null;
        }
        if (remote.view === view) changed();
      },

      operable() {
        const data = remote.view && remote.view.data;
        return Boolean(data && data.operable && data.status === 'running');
      },

      /** The question to answer: {text, seen, ready}, or null. */
      question() {
        const data = remote.operable() ? remote.view.data : {};
        if (!data.question || !data.seen) {
          asked = '';
          return null;
        }
        if (asked !== data.seen) {
          asked = data.seen;
          readyAt = Date.now() + ANSWER_PAUSE;
          setTimeout(() => { if (asked === data.seen) changed(); }, ANSWER_PAUSE + 20);
        }
        return {text: data.question, seen: data.seen, ready: fresh && !remote.busy && Date.now() >= readyAt};
      },

      /** For when another agent is picked: what became of the last operation is no news any more. */
      dismiss() { result = null; },
      result() { return result && on(result.name) ? result.text : ''; },

      draft(name) { return (drafts.get(key(name)) || {text: ''}).text; },
      /** Another text is another operation. */
      edit(name, text) { drafts.set(key(name), {text, id: ''}); },

      /** Resolves to '' when done, else to why not. */
      async operate(agent, operation) {
        if (remote.busy) return 'busy';
        remote.busy = true;
        result = null;
        changed();
        let problem = '';
        try {
          await api('POST', `/api/remote/${encodeURIComponent(agent.name)}/act`, {id: operationId(), ...operation});
        } catch (error) {
          problem = NOT_DONE.has(error.message) ? error.message : 'unknown';
          result = {name: agent.name, text: operationProblem(problem, agent.peer, node(), operation.kind)};
        }
        await new Promise((resolve) => setTimeout(resolve, 300));  // The CLI there draws what came of it.
        if (on(agent.name)) await remote.ask(true);
        remote.busy = false;
        changed();
        return problem;
      },

      /** Send the agent's draft; it is emptied when that is done. */
      async submit(agent) {
        const draft = drafts.get(key(agent.name));
        if (remote.busy || !draft || !draft.text.trim()) return 'busy';
        draft.id = draft.id || operationId();
        const problem = await remote.operate(agent, {kind: 'submit', id: draft.id, text: draft.text});
        if (!problem) draft.text = '';
        if (problem !== 'unknown') draft.id = '';
        return problem;
      },
    };

    document.addEventListener('visibilitychange', () => {
      if (document.hidden) {  // Who comes back must not answer what was there before.
        fresh = false;
        asking = null;
        turn++;
        changed();
      } else {
        remote.ask(true);
      }
    });
    return remote;
  }

  return {create, viewProblem, answerKeys, permissionKeys};
})();
