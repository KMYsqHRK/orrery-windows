'use strict';
// The agents as a graph: the small one above the mail, the Planetarium, and
// the phone's. Written for this app; it borrows ORRERY's idea (a cloud per
// computer, comets for mail), not its code.
//
//   const model = OrreryGraph.createModel();
//   const view = OrreryGraph.createView(svg, model, {large, onPick});
//   model.setState(state);      after every /api/state
//   model.addMail(messages);    after every /api/mail/recent
//   view.start(); view.stop();  a view that is not on screen should not run
//
// The motion is a sketch of physics, no more: agents push each other off
// their own cell, mail pulls two together, and each computer has a place
// that draws its agents in. It cools down, and then only drifts a little.
window.OrreryGraph = (function () {
  const NS = 'http://www.w3.org/2000/svg';
  const LINK_LIFE = 30 * 60 * 1000;   // How long a mail keeps two agents tied.
  const COMET_AGE = 60 * 1000;        // Older mail does not fly any more.
  const COMET_MS = 1100;
  const MAX_COMETS = 8;
  const LOCAL_COLOR = '242 182 90';
  const PEER_COLORS = ['98 194 202', '164 152 234', '226 130 150', '140 190 110', '110 160 230', '214 150 220'];
  const SMALL = {r: 11, cellW: 60, cellH: 46, font: 9, chars: 11, blob: 50, maxZoom: 1.2, drift: 1.5, specks: 9, large: false};
  const LARGE = {r: 26, cellW: 122, cellH: 112, font: 14, chars: 14, blob: 118, maxZoom: 1.35, drift: 4, specks: 22, large: true};
  const still = window.matchMedia('(prefers-reduced-motion: reduce)');
  let serial = 0;

  const key = (name) => String(name || '').toLowerCase();
  const bare = (name) => String(name).split('@')[0];
  const clamp = (value, low, high) => Math.max(low, Math.min(high, value));

  function hash(text) {
    let value = 2166136261;
    for (const ch of text) value = Math.imul(value ^ ch.codePointAt(0), 16777619);
    return value >>> 0;
  }

  /** Numbers in 0..1 that are the same for the same text. */
  function random(text) {
    let seed = hash(text);
    return () => {
      seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
      return seed / 4294967296;
    };
  }

  function svg(tag, attrs, ...children) {
    const node = document.createElementNS(NS, tag);
    for (const [name, value] of Object.entries(attrs || {})) node.setAttribute(name, value);
    node.append(...children);
    return node;
  }

  function short(text, limit) {
    const chars = [...String(text)];
    return chars.length <= limit ? chars.join('') : `${chars.slice(0, limit - 1).join('')}…`;
  }

  // Model ------------------------------------------------------------------

  function createModel() {
    const listeners = new Set();
    const links = new Map();   // "a\nb" -> {a, b, ts}
    const seen = new Set();    // Mail ids.
    let primed = false;        // The first list is history: nothing flies.
    const model = {
      agents: new Map(), groups: new Map(), links, selected: null,

      setState(state) {
        const adapters = new Map((state.adapters || []).map((a) => [a.id, a]));
        const provider = (program) => (adapters.get(program) || {}).provider_badge || {};
        const peers = [...new Set((state.remote_agents || []).map((a) => a.peer))].sort();
        // By name, so that a computer keeps its colour when another one joins.
        const taken = new Set();
        model.groups = new Map([['', {id: '', label: peers.length ? state.node || 'this PC' : '', color: LOCAL_COLOR, online: true}]]);
        for (const peer of peers) {
          let index = hash(peer) % PEER_COLORS.length;
          for (let i = 0; i < PEER_COLORS.length && taken.has(index); i++) index = (index + 1) % PEER_COLORS.length;
          taken.add(index);
          model.groups.set(peer, {id: peer, label: peer, color: PEER_COLORS[index], online: false});
        }
        const next = new Map();
        for (const a of state.agents || []) {
          const activity = a.status === 'running' ? a.activity : a.status;
          next.set(key(a.name), {
            name: a.name, group: '', portrait: a.portrait, provider: provider(a.program),
            work: activity === 'busy' || activity === 'starting', ask: activity === 'attention',
            off: a.status !== 'running', note: (a.cwd || '').split(/[\\/]/).filter(Boolean).pop() || '',
            model: [(a.model_used || a.model || '').split('/').pop() || a.model_used || a.model, a.effort_used || a.effort].filter(Boolean).join(' · '),
          });
        }
        for (const a of state.remote_agents || []) {
          if (a.connected) model.groups.get(a.peer).online = true;
          next.set(key(a.name), {
            name: a.name, group: a.peer, portrait: a.portrait, provider: provider(a.program),
            work: false, ask: false, off: !a.connected, note: '', model: '',
          });
        }
        if (!next.size || ![...next.values()].some((a) => a.group === '')) model.groups.delete('');
        model.agents = next;
        for (const listener of listeners) listener.changed();
      },

      addMail(messages) {
        const now = Date.now();
        const flights = [];
        for (const m of [...messages].sort((a, b) => a.id - b.id)) {
          if (seen.has(m.id)) continue;
          seen.add(m.id);
          const ts = Date.parse(m.ts), from = key(m.sender);
          if (!Number.isFinite(ts)) continue;
          for (const to of new Set(String(m.recipients || '').split(', ').map(key))) {
            if (!to || to === from) continue;
            const id = [from, to].sort().join('\n');
            const link = links.get(id);
            if (!link || link.ts < ts) links.set(id, {a: from, b: to, ts});
            if (primed && now - ts < COMET_AGE) {
              flights.push({from, to, subject: m.subject, urgent: m.importance === 'high' || m.importance === 'urgent'});
            }
          }
        }
        primed = true;
        if (!flights.length && !links.size) return;
        for (const listener of listeners) listener.mail(flights);
      },

      select(name) {
        if (model.selected === key(name)) return;
        model.selected = key(name);
        for (const listener of listeners) listener.changed();
      },

      listen(listener) { listeners.add(listener); },
    };
    return model;
  }

  // View -------------------------------------------------------------------

  function createView(root, model, {large = false, zoom = large, onPick = () => {}} = {}) {
    const size = large ? LARGE : SMALL;
    const id = `og${++serial}`;
    const nodes = new Map();    // key -> body with its elements
    const clouds = new Map();   // group id -> {anchor, elements}
    const lines = new Map();    // link id -> path
    const comets = [];
    const pointers = new Map();
    const camera = {k: 1, x: 0, y: 0, ready: false};
    let width = 0, height = 0, heat = 0, frame = null, running = false, last = 0;
    let moved = false;          // The person set the camera; leave it alone.
    let press = null, pinch = null;

    const defs = svg('defs', {}, svg('clipPath', {id: `${id}-face`, clipPathUnits: 'objectBoundingBox'},
      svg('circle', {cx: .5, cy: .5, r: .5})));
    const layer = {};
    const world = svg('g', {});
    for (const name of ['clouds', 'links', 'labels', 'nodes', 'comets']) {
      world.append(layer[name] = svg('g', {class: `og-${name}`}));
    }
    root.classList.add('og', large ? 'og-large' : 'og-small');
    root.replaceChildren(defs, world);
    if (zoom) root.classList.add('og-zoom');

    // Elements ..............................................................

    /** The id of the gradient in this colour: a computer's place in the list may change, its fill must not. */
    function glow(color) {
      const name = `${id}-${color.replaceAll(' ', '-')}`;
      if (!defs.querySelector(`#${name}`)) {
        const fill = svg('radialGradient', {id: name}, svg('stop', {offset: 0, 'stop-opacity': .3}),
          svg('stop', {offset: .45, 'stop-opacity': .13}), svg('stop', {offset: 1, 'stop-opacity': 0}));
        for (const stop of fill.children) stop.style.stopColor = `rgb(${color})`;
        defs.append(fill);
      }
      return name;
    }

    function build(agent, name) {
      const r = size.r, group = model.groups.get(agent.group);
      const next = random(name);
      let dots = '';
      for (let i = 0; i < size.specks; i++) {  // Denser near the middle, like the cloud itself.
        const angle = next() * Math.PI * 2, far = size.blob * .8 * Math.sqrt(-Math.log(1 - next() * .9) / 2.3);
        dots += `M${(Math.cos(angle) * far).toFixed(1)} ${(Math.sin(angle) * far).toFixed(1)}h.01`;
      }
      const at = clouds.get(agent.group).anchor;
      const turn = nodes.size * 2.4, out = size.cellW * .45 * Math.sqrt(nodes.size + .5);
      const node = {
        name, x: at.x + Math.cos(turn) * out, y: at.y + Math.sin(turn) * out, vx: 0, vy: 0, dx: 0, dy: 0,
        phase: [next() * 6.3, next() * 6.3], pace: .25 + next() * .25, group: agent.group, signature: '',
        blob: svg('circle', {class: 'og-blob', r: size.blob}),
        specks: svg('path', {class: 'og-specks', d: dots}),
        el: svg('g', {class: 'og-node', tabindex: 0, role: 'button', 'data-agent': agent.name}),
      };
      node.el.addEventListener('keydown', (event) => {
        if (event.key !== 'Enter' && event.key !== ' ') return;
        event.preventDefault();
        onPick(model.agents.get(name));
      });
      layer.clouds.append(node.blob, node.specks);
      layer.nodes.append(node.el);
      paint(node, agent, group, r);
      return node;
    }

    function paint(node, agent, group, r) {
      const signature = JSON.stringify([agent, group, model.selected === node.name]);
      if (signature === node.signature) return;
      node.signature = signature;
      node.blob.setAttribute('fill', `url(#${glow(group.color)})`);
      node.specks.style.stroke = `rgb(${group.color})`;
      for (const el of [node.blob, node.specks]) el.classList.toggle('off', !group.online);
      node.el.setAttribute('class', `og-node${agent.off ? ' off' : ''}${agent.work ? ' work' : ''}${agent.ask ? ' ask' : ''}`);
      node.el.style.setProperty('--pc', group.color);
      const status = agent.ask ? 'needs you' : agent.work ? 'working' : agent.off ? (agent.group ? 'offline' : 'stopped') : agent.group ? 'connected' : 'waiting';
      node.el.setAttribute('aria-label', `${agent.name}, ${status}`);
      const parts = [
        svg('title', {}, [agent.name, agent.note, agent.model || agent.provider.label, status].filter(Boolean).join(' · ')),
        svg('circle', {class: 'og-hit', r: r * 1.35}),
      ];
      if (model.selected === node.name) parts.push(svg('circle', {class: 'og-selected', r: r * 1.42}));
      parts.push(svg('circle', {class: 'og-back', r}));
      if (agent.portrait) {
        parts.push(svg('image', {
          href: `/portraits/${encodeURIComponent(agent.portrait)}.png`, x: -r, y: -r, width: r * 2, height: r * 2,
          'clip-path': `url(#${id}-face)`, preserveAspectRatio: 'xMidYMid slice',
        }));
      } else {
        parts.push(svg('text', {class: 'og-initial', y: r * .35, 'font-size': r}, bare(agent.name)[0].toUpperCase()));
      }
      parts.push(svg('circle', {class: 'og-ring', r: r + 1}));
      if (agent.work) {
        parts.push(svg('g', {class: 'og-orbit'}, svg('circle', {class: 'og-track', r: r * 1.25}),
          svg('circle', {class: 'og-electron', cx: r * 1.25, r: r * .13})));
      }
      const b = r * .4;
      const badge = svg('g', {class: 'og-badge', transform: `translate(${r * .74} ${r * .74})`}, svg('circle', {r: b}));
      if (agent.provider.asset) {
        badge.append(svg('image', {href: `/icons/${agent.provider.asset}.svg`, x: -b * .62, y: -b * .62, width: b * 1.24, height: b * 1.24}));
      } else {
        badge.append(svg('text', {y: b * .35, 'font-size': b}, agent.provider.compact || '?'));
      }
      parts.push(badge);
      if (agent.ask) {
        parts.push(svg('g', {class: 'og-ask', transform: `translate(${r * .8} ${-r * .8})`},
          svg('circle', {r: r * .42}), svg('text', {y: r * .24, 'font-size': r * .66}, '!')));
      }
      parts.push(svg('text', {class: 'og-name', y: r + size.font * 1.35, 'font-size': size.font}, short(bare(agent.name), size.chars)));
      if (large) {
        [agent.model, agent.note].filter(Boolean).forEach((text, i) => {
          parts.push(svg('text', {class: 'og-note', y: r + size.font * (2.4 + i * .95), 'font-size': size.font * .74}, short(text, 26)));
        });
      }
      node.el.replaceChildren(...parts);
    }

    // Layout ................................................................

    /** Where each computer's agents gather: side by side, or in a ring from three on. */
    function place() {
      const count = new Map();
      for (const agent of model.agents.values()) count.set(agent.group, (count.get(agent.group) || 0) + 1);
      const groups = [...model.groups.values()].filter((g) => count.has(g.id));
      for (const [groupId, cloud] of clouds) {
        if (count.has(groupId)) continue;
        cloud.label.remove();
        clouds.delete(groupId);
      }
      const cell = Math.sqrt(size.cellW * size.cellH);
      const radius = groups.map((g) => cell * (.35 + .62 * Math.sqrt(count.get(g.id))));
      const total = radius.reduce((sum, value) => sum + value * 2, 0) + size.cellW * .3 * groups.length;
      let along = -total / 2;
      groups.forEach((group, i) => {
        const span = radius[i] * 2 + size.cellW * .3, middle = along + span / 2;
        along += span;
        let anchor;
        if (groups.length < 3) anchor = width >= height ? {x: middle, y: 0} : {x: 0, y: middle};
        else {
          const turn = middle / total * Math.PI * 2, ring = total / Math.PI / 2 * 1.15;
          anchor = {x: Math.cos(turn) * ring, y: Math.sin(turn) * ring};
        }
        if (!clouds.has(group.id)) {
          const label = svg('text', {class: 'og-pc', 'font-size': size.font * (large ? 1 : .95)});
          layer.labels.append(label);
          clouds.set(group.id, {label});
        }
        const cloud = clouds.get(group.id);
        cloud.anchor = anchor;
        cloud.pull = .035 * Math.min(1, 3 / Math.sqrt(count.get(group.id)));  // A crowd needs room.
        cloud.label.textContent = group.label && (group.online ? group.label : `${group.label} (offline)`);
        cloud.label.style.fill = `rgb(${group.color})`;
        cloud.label.classList.toggle('off', !group.online);
      });
    }

    function step() {
      const list = [...nodes.values()];
      const alone = clouds.size === 1;
      const stretch = alone ? clamp(Math.sqrt(width / Math.max(1, height)), .7, 1.5) : 1;
      for (let i = 0; i < list.length; i++) {
        const a = list[i], {anchor: at, pull} = clouds.get(a.group);
        a.vx += (at.x - a.x) * pull / stretch * heat;
        a.vy += (at.y - a.y) * pull * stretch * heat;
        for (let j = 0; j < i; j++) {
          const b = list[j];
          let x = (a.x - b.x) / size.cellW, y = (a.y - b.y) / size.cellH;
          let apart = Math.hypot(x, y);
          if (apart < .01) { x = .01 * (i % 2 ? 1 : -1); y = .01; apart = .014; }
          const reach = a.group === b.group ? 1.45 : 2;
          if (apart >= reach) continue;
          const push = (reach - apart) / apart * .16 * heat;
          a.vx += x * push * size.cellW; a.vy += y * push * size.cellH;
          b.vx -= x * push * size.cellW; b.vy -= y * push * size.cellH;
        }
      }
      for (const link of model.links.values()) {
        const a = nodes.get(link.a), b = nodes.get(link.b);
        if (!a || !b) continue;
        const x = b.x - a.x, y = b.y - a.y, far = Math.hypot(x, y) || 1;
        const pull = Math.max(0, far - size.cellW * 1.25) / far * (a.group === b.group ? .03 : .012) * heat;
        a.vx += x * pull; a.vy += y * pull; b.vx -= x * pull; b.vy -= y * pull;
      }
      for (const node of list) {
        if (press && press.node === node && press.dragging) { node.vx = node.vy = 0; continue; }
        node.vx *= .72; node.vy *= .72;
        node.x += node.vx; node.y += node.vy;
      }
      heat = heat > .02 ? heat * .985 : 0;
    }

    function fit(ease) {
      if (!nodes.size || !width || !height) return;
      let left = Infinity, right = -Infinity, top = Infinity, bottom = -Infinity;
      for (const n of nodes.values()) {
        left = Math.min(left, n.x); right = Math.max(right, n.x);
        top = Math.min(top, n.y); bottom = Math.max(bottom, n.y);
      }
      left -= size.cellW * .55; right += size.cellW * .55;
      top -= size.r * 1.5 + size.font * 2.2; bottom += size.r + size.font * 3.7;
      const k = Math.min(width / (right - left), height / (bottom - top), size.maxZoom);
      const goal = {k, x: width / 2 - (left + right) / 2 * k, y: height / 2 - (top + bottom) / 2 * k};
      for (const part of ['k', 'x', 'y']) camera[part] += (goal[part] - camera[part]) * (camera.ready ? ease : 1);
      camera.ready = true;
    }

    // Drawing ...............................................................

    function curve(a, b) {
      const x = b.dx - a.dx, y = b.dy - a.dy;
      return {x: (a.dx + b.dx) / 2 - y * .14, y: (a.dy + b.dy) / 2 + x * .14};
    }

    function draw(now) {
      const drift = still.matches ? 0 : size.drift, t = now / 1000;
      const tops = new Map();
      for (const n of nodes.values()) {
        const held = press && press.node === n && press.dragging;
        n.dx = n.x + (held ? 0 : Math.sin(t * n.pace + n.phase[0]) * drift);
        n.dy = n.y + (held ? 0 : Math.cos(t * n.pace * .8 + n.phase[1]) * drift);
        const spot = `translate(${n.dx.toFixed(2)} ${n.dy.toFixed(2)})`;
        n.el.setAttribute('transform', spot);
        n.blob.setAttribute('transform', spot);
        n.specks.setAttribute('transform', `${spot} rotate(${drift ? (t * 3 * (n.phase[0] > 3 ? 1 : -1)).toFixed(1) : 0})`);
        const edge = tops.get(n.group) || {top: Infinity, sum: 0, count: 0};
        edge.top = Math.min(edge.top, n.y); edge.sum += n.x; edge.count += 1;
        tops.set(n.group, edge);
      }
      for (const [group, cloud] of clouds) {
        const edge = tops.get(group);
        if (!edge) continue;
        cloud.label.setAttribute('x', (edge.sum / edge.count).toFixed(1));
        cloud.label.setAttribute('y', (edge.top - size.r * 1.5 - size.font * .6).toFixed(1));
      }
      const clock = Date.now();
      for (const [linkId, link] of model.links) {
        const life = 1 - (clock - link.ts) / LINK_LIFE;
        const a = nodes.get(link.a), b = nodes.get(link.b);
        if (life <= 0) model.links.delete(linkId);
        let line = lines.get(linkId);
        if (life <= 0 || !a || !b) {
          if (line) { line.remove(); lines.delete(linkId); }
          continue;
        }
        if (!line) {
          line = svg('path', {class: 'og-link', 'data-a': link.a, 'data-b': link.b});
          layer.links.append(line);
          lines.set(linkId, line);
        }
        const c = curve(a, b);
        line.setAttribute('d', `M${a.dx.toFixed(1)} ${a.dy.toFixed(1)}Q${c.x.toFixed(1)} ${c.y.toFixed(1)} ${b.dx.toFixed(1)} ${b.dy.toFixed(1)}`);
        line.style.opacity = (.12 + .5 * life * life).toFixed(3);
      }
      for (const [linkId, line] of lines) if (!model.links.has(linkId)) { line.remove(); lines.delete(linkId); }
      for (let i = comets.length - 1; i >= 0; i--) if (!fly(comets[i], now)) comets.splice(i, 1);
      world.setAttribute('transform', `translate(${camera.x.toFixed(2)} ${camera.y.toFixed(2)}) scale(${camera.k.toFixed(4)})`);
    }

    function fly(comet, now) {
      const a = nodes.get(comet.from), b = nodes.get(comet.to);
      if (comet.start === null) comet.start = now;
      const t = (now - comet.start) / COMET_MS;
      if (!a || !b || t >= 1.6) { comet.el.remove(); return false; }
      if (t < 0) return true;
      comet.el.style.display = '';
      const at = (u) => {
        const c = curve(a, b), v = 1 - u;
        return [v * v * a.dx + 2 * v * u * c.x + u * u * b.dx, v * v * a.dy + 2 * v * u * c.y + u * u * b.dy];
      };
      const ease = (u) => { const v = clamp(u, 0, 1); return v * v * (3 - 2 * v); };
      const [x, y] = at(ease(t));
      let tail = '';
      for (let i = 0; i <= 6; i++) tail += `${i ? 'L' : 'M'}${at(ease(t - i * .035)).map((v) => v.toFixed(1)).join(' ')}`;
      comet.tail.setAttribute('d', tail);
      comet.head.setAttribute('transform', `translate(${x.toFixed(1)} ${y.toFixed(1)})`);
      comet.head.style.opacity = comet.tail.style.opacity = t < 1 ? 1 : 0;
      const wave = clamp((t - .95) / .6, 0, 1);  // A ripple where it arrives.
      comet.wave.setAttribute('r', (size.r * (1 + wave * 1.1)).toFixed(1));
      comet.wave.setAttribute('transform', `translate(${b.dx.toFixed(1)} ${b.dy.toFixed(1)})`);
      comet.wave.style.opacity = t < .95 ? 0 : (1 - wave).toFixed(2);
      return true;
    }

    function launch(flight, index) {
      const target = model.agents.get(flight.to), source = model.agents.get(flight.from);
      if (still.matches || !target || !source || comets.length >= MAX_COMETS) return;
      const color = `rgb(${model.groups.get(source.group).color})`;
      const comet = {
        from: flight.from, to: flight.to, start: null,
        tail: svg('path', {class: 'og-tail'}), wave: svg('circle', {class: 'og-wave'}),
        head: svg('g', {}, svg('circle', {class: 'og-head', r: size.r * (flight.urgent ? .24 : .17)})),
      };
      if (large) comet.head.append(svg('text', {class: 'og-subject', x: 10, y: -8}, short(flight.subject || '', 40)));
      comet.el = svg('g', {class: 'og-comet'}, comet.tail, comet.head, comet.wave);
      comet.el.style.color = color;
      comet.el.style.display = 'none';
      comet.start = performance.now() + index * 180;
      layer.comets.append(comet.el);
      comets.push(comet);
    }

    // Loop ..................................................................

    function tick(now) {
      frame = running ? requestAnimationFrame(tick) : null;
      const busy = heat > 0 || comets.length || press || pinch;
      if (!busy && (still.matches || now - last < (large ? 40 : 66))) return;
      last = now;
      if (heat > 0) step();
      if (!moved && !(press && press.dragging)) fit(.12);
      draw(now);
    }

    function warm(amount) {
      heat = Math.max(heat, amount);
      if (still.matches) {  // Straight to the result.
        while (heat > 0) step();
        if (!moved) fit(1);
        draw(0);
      }
    }

    function changed() {
      if (!running) return;
      const before = `${[...clouds.keys()]}|${[...nodes.keys()]}`;
      place();
      for (const [name, node] of nodes) {
        if (model.agents.has(name) && model.agents.get(name).group === node.group) continue;
        for (const el of [node.el, node.blob, node.specks]) el.remove();
        nodes.delete(name);
      }
      for (const [name, agent] of model.agents) {
        if (!nodes.has(name)) nodes.set(name, build(agent, name));
        else paint(nodes.get(name), agent, model.groups.get(agent.group), size.r);
      }
      if (before !== `${[...clouds.keys()]}|${[...nodes.keys()]}`) warm(1);
    }

    /** Take the size on the page: null if it is the same, else whether it turned on its side. */
    function measure() {
      const box = root.getBoundingClientRect();
      if (!box.width || !box.height || (box.width === width && box.height === height)) return null;
      const turned = (width >= height) !== (box.width >= box.height);
      width = box.width; height = box.height;
      root.setAttribute('viewBox', `0 0 ${width} ${height}`);
      return turned;
    }

    function resize() {
      if (!running) return;  // start() measures.
      const turned = measure();
      if (turned === null) return;
      place();
      if (nodes.size) warm(turned ? 1 : .1);
    }

    // Pointer ...............................................................

    const local = (event) => {
      const box = root.getBoundingClientRect();
      return {x: event.clientX - box.left, y: event.clientY - box.top};
    };

    function zoomAt(point, factor) {
      const k = clamp(camera.k * factor, .25, 4);
      camera.x = point.x - (point.x - camera.x) * k / camera.k;
      camera.y = point.y - (point.y - camera.y) * k / camera.k;
      camera.k = k;
      moved = true;
      last = 0;
      if (still.matches) draw(0);
    }

    /** Between the first two fingers. */
    function span() {
      const [a, b] = [...pointers.values()];
      return {far: Math.hypot(a.x - b.x, a.y - b.y) || 1, x: (a.x + b.x) / 2, y: (a.y + b.y) / 2};
    }

    /** End a press; an agent that was being moved settles where it is. */
    function release() {
      const done = press;
      press = null;
      if (done && done.node && done.dragging) warm(.6);
      return done;
    }

    root.addEventListener('pointerdown', (event) => {
      if (event.button) return;
      const el = event.target.closest('.og-node'), point = local(event);
      pointers.set(event.pointerId, point);
      try { root.setPointerCapture(event.pointerId); } catch (_) {}
      if (pointers.size === 1) {
        press = {id: event.pointerId, node: el ? nodes.get(key(el.dataset.agent)) : null, from: point, at: point, dragging: false};
        return;
      }
      release();  // A second finger never picks or moves an agent.
      if (zoom) pinch = span();
    });
    root.addEventListener('pointermove', (event) => {
      if (!pointers.has(event.pointerId)) return;
      const point = local(event);
      pointers.set(event.pointerId, point);
      if (pinch) {
        const next = span();
        camera.x += next.x - pinch.x; camera.y += next.y - pinch.y;
        zoomAt(next, next.far / pinch.far);
        pinch = next;
        return;
      }
      if (!press || press.id !== event.pointerId) return;
      if (!press.dragging && Math.hypot(point.x - press.from.x, point.y - press.from.y) < 6) return;
      press.dragging = true;
      if (press.node) {
        press.node.x = (point.x - camera.x) / camera.k;
        press.node.y = (point.y - camera.y) / camera.k;
        if (still.matches) draw(0);  // The others make room when it is let go.
        else warm(.35);
      } else if (zoom) {
        camera.x += point.x - press.at.x; camera.y += point.y - press.at.y;
        moved = true;
        if (still.matches) draw(0);
      }
      press.at = point;
    });
    const lift = (event) => {
      if (!pointers.delete(event.pointerId)) return;
      if (pinch) {  // Go on with the fingers that are left.
        pinch = pointers.size > 1 ? span() : null;
        if (!pinch) {
          const [[pointerId, point]] = pointers;
          press = {id: pointerId, node: null, from: point, at: point, dragging: true};
        }
        return;
      }
      if (!press || press.id !== event.pointerId) return;
      const done = release();
      if (done.node && !done.dragging && event.type === 'pointerup') onPick(model.agents.get(done.node.name));
    };
    root.addEventListener('pointerup', lift);
    root.addEventListener('pointercancel', lift);
    if (zoom) {
      root.addEventListener('wheel', (event) => {
        event.preventDefault();
        zoomAt(local(event), Math.exp(-event.deltaY * (event.deltaMode ? .05 : .0015)));
      }, {passive: false});
    }

    const view = {
      start() {
        if (running) return;
        running = true;
        const turned = measure();
        changed();  // First, so that no one is left from a computer that went away meanwhile.
        if (turned !== null && nodes.size) warm(turned ? 1 : .1);
        if (still.matches) {  // Nothing else would draw the mail that came meanwhile.
          if (!moved) fit(1);
          draw(0);
        }
        frame = requestAnimationFrame(tick);
      },
      stop() {
        running = false;
        if (frame !== null) cancelAnimationFrame(frame);
        frame = null;
        press = pinch = null;
        pointers.clear();
        for (const comet of comets.splice(0)) comet.el.remove();
      },
      /** Show everything again. */
      reset() {
        moved = false;
        last = 0;
        if (still.matches) { fit(1); draw(0); }
      },
    };
    model.listen({
      changed,
      mail(flights) {
        if (!running) return;
        if (flights.length) warm(.4);
        else if (still.matches) draw(0);
        flights.forEach(launch);
      },
    });
    new ResizeObserver(resize).observe(root);
    return view;
  }

  /** Which colour is which computer; empty while there is only one. */
  function legend(box, model) {
    const groups = model.groups.size > 1 ? [...model.groups.values()] : [];
    box.replaceChildren(...groups.map((group) => {
      const item = document.createElement('span'), dot = document.createElement('i');
      dot.style.background = `rgb(${group.color})`;
      item.append(dot, group.online ? group.label : `${group.label} (offline)`);
      return item;
    }));
  }

  return {createModel, createView, legend};
})();
