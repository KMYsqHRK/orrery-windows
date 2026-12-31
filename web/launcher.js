/* The NEW AGENT panel of both pages: a card with the name and a row of chips,
   and under it the sheet of the chip that is open (model and effort, or folder).
   Laid out after ORRERY's own launcher; written for this project. */
'use strict';

const OrreryLauncher = (() => {
  const EFFORTS = ['low', 'medium', 'high', 'xhigh', 'max'];
  const ICONS = {
    folder: 'M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z',
    search: 'M17 11a6 6 0 1 1-12 0 6 6 0 0 1 12 0ZM20 20l-4.7-4.7',
    reset: 'M5 5v5h5M5.5 10a7 7 0 1 1 .3 5',
    history: 'M12 7v5l3 2M4 12a8 8 0 1 0 2.5-5.8L4 8.5M4 4v4.5h4.5',
    close: 'M6 6l12 12M18 6 6 18',
  };

  function el(tag, props = {}, ...children) {
    const node = Object.assign(document.createElement(tag), props);
    node.append(...children.filter((child) => child != null));
    return node;
  }

  function icon(name) {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    const path = document.createElementNS(ns, 'path');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('class', 'ol-icon');
    svg.setAttribute('aria-hidden', 'true');
    path.setAttribute('d', ICONS[name]);
    svg.append(path);
    return svg;
  }

  /** The maker's mark of a CLI, or its initials where there is none. */
  function brand(adapter) {
    const badge = (adapter && adapter.provider_badge) || {};
    return badge.asset ? el('img', {className: 'ol-brand', src: `/icons/${badge.asset}.svg`, alt: ''})
      : el('span', {className: 'ol-brand ol-initials', textContent: badge.compact || '?'});
  }

  /** Five bars, lit up to the effort. Null without one: nothing is known then. */
  function pips(effort) {
    if (!effort) return null;
    const lit = EFFORTS.indexOf(effort) + 1;  // "none" lights no bar.
    const box = el('span', {className: 'ol-pips'}, ...EFFORTS.map((_, i) => el('i', {className: i < lit ? 'on' : ''})));
    box.setAttribute('role', 'img');
    box.setAttribute('aria-label', `Effort: ${effort}`);
    return box;
  }

  function mount(dialog, {create, pickFolder}) {
    let adapters = [], folders = [], sig = '';
    let program = '', model = '', effort = '', sheet = '', busy = false;

    const name = el('input', {className: 'ol-name', name: 'name', autocomplete: 'off', spellcheck: false,
      pattern: '[A-Za-z][A-Za-z0-9_.\\-]{0,63}', placeholder: 'Name (blank: chosen for you)',
      title: 'Blank picks the name of a scientist. Otherwise start with a letter, then up to 63 letters, digits, _ . or -'});
    name.setAttribute('aria-label', 'Name');
    const cancel = el('button', {type: 'button', className: 'ol-round ol-close', title: 'Close'}, icon('close'));
    cancel.setAttribute('aria-label', 'Close');
    const chip = (kind) => {
      const button = el('button', {type: 'button', className: `ol-chip ol-chip-${kind}`});
      button.setAttribute('aria-expanded', 'false');
      button.addEventListener('click', () => openSheet(sheet === kind ? '' : kind));
      return button;
    };
    const chips = {model: chip('model'), folder: chip('folder')};
    const resume = el('button', {type: 'button', className: 'ol-chip', title: 'Continue the last conversation in that folder'},
      icon('history'), el('span', {textContent: 'Continue'}));
    resume.setAttribute('aria-pressed', 'false');
    resume.addEventListener('click', () => resume.setAttribute('aria-pressed', String(!resuming())));
    const resuming = () => resume.getAttribute('aria-pressed') === 'true';
    const submit = el('button', {type: 'submit', className: 'ol-submit', textContent: 'CREATE'});
    const error = el('p', {className: 'ol-error', hidden: true});
    error.setAttribute('role', 'alert');

    // Model and effort ---------------------------------------------------
    const tabs = el('div', {className: 'ol-tabs'});
    tabs.setAttribute('role', 'group');
    tabs.setAttribute('aria-label', 'CLI');
    const search = el('input', {type: 'search', autocomplete: 'off', spellcheck: false, maxLength: 200});
    search.setAttribute('aria-label', 'Search models or type a name');
    const models = el('div', {className: 'ol-list'});
    models.setAttribute('role', 'radiogroup');
    models.setAttribute('aria-label', 'Models');
    const hint = el('p', {className: 'ol-hint'});
    const range = el('input', {type: 'range', className: 'ol-range', min: 0, step: 1});
    range.setAttribute('aria-label', 'Effort');
    const stops = el('span', {className: 'ol-stops'});
    const word = el('span', {className: 'ol-word'});
    word.setAttribute('aria-hidden', 'true');
    const reset = el('button', {type: 'button', className: 'ol-round', title: 'Back to the default'}, icon('reset'));
    reset.setAttribute('aria-label', 'Back to the default effort');
    const slider = el('div', {className: 'ol-slider'}, stops, el('span', {className: 'ol-thumb'}), range);
    const effortRow = el('div', {className: 'ol-effort'}, el('span', {className: 'ol-label', textContent: 'Effort'}),
      slider, word, reset);

    // Folder -------------------------------------------------------------
    const path = el('input', {autocomplete: 'off', spellcheck: false, placeholder: 'C:\\path\\to\\project'});
    path.setAttribute('aria-label', 'Working folder (a path on the PC)');
    const browse = el('button', {type: 'button', className: 'ol-plain', textContent: 'Browse…', hidden: !pickFolder});
    const recent = el('div', {className: 'ol-list ol-folders'});

    const sheets = {
      model: el('section', {className: 'ol-card ol-sheet', hidden: true}, tabs,
        el('label', {className: 'ol-search'}, icon('search'), search), models, hint, effortRow),
      folder: el('section', {className: 'ol-card ol-sheet', hidden: true},
        el('div', {className: 'ol-path'}, el('label', {className: 'ol-search'}, icon('folder'), path), browse), recent),
    };
    sheets.model.setAttribute('aria-label', 'Model and effort');
    sheets.folder.setAttribute('aria-label', 'Working folder');
    const form = el('form', {method: 'dialog', className: 'ol-form'},
      el('div', {className: 'ol-card ol-main'}, name, cancel,
        el('div', {className: 'ol-row'}, chips.model, chips.folder, resume, submit), error),
      sheets.model, sheets.folder);
    dialog.classList.add('ol-dialog');
    dialog.setAttribute('aria-label', 'NEW AGENT');
    dialog.replaceChildren(form);

    const adapterOf = (id) => adapters.find((a) => a.id === id) || null;
    const choices = () => (adapterOf(program) || {}).models || [];
    const chosen = () => choices().find((m) => m.id === model) || null;
    function efforts() {
      const own = chosen();
      return (own ? own.efforts : (adapterOf(program) || {}).efforts) || [];
    }

    function openSheet(kind) {
      sheet = kind;
      for (const key of Object.keys(sheets)) {
        sheets[key].hidden = key !== kind;
        chips[key].setAttribute('aria-expanded', String(key === kind));
      }
      if (!kind) return;
      // Under its chip, as far as the card is wide.
      const card = form.firstElementChild;
      const left = chips[kind].offsetLeft - 10;
      sheets[kind].style.marginLeft = `${Math.max(0, Math.min(left, card.offsetWidth - sheets[kind].offsetWidth))}px`;
      if (kind === 'folder') path.focus();
    }

    function fail(message) {
      error.textContent = message || '';
      error.hidden = !message;
    }

    function choose(id) {
      model = id;
      if (!efforts().includes(effort)) effort = '';
      renderModels();
      renderEffort();
      renderChips();
    }

    function renderTabs() {
      tabs.replaceChildren(...adapters.map((a) => {
        const missing = a.available === false;
        const tab = el('button', {type: 'button', disabled: missing, title: missing ? `${a.label} (not found)` : a.label},
          brand(a), el('span', {textContent: a.label}));
        tab.setAttribute('aria-pressed', String(a.id === program));
        tab.addEventListener('click', () => {
          if (a.id === program) return;
          program = a.id;
          search.value = '';
          renderTabs();
          choose('');  // Another CLI does not know that model.
          tabs.querySelector('[aria-pressed=true]').focus();
        });
        return tab;
      }));
    }

    function row(id, label, note) {
      const input = el('input', {type: 'radio', name: 'ol-model', checked: id === model});
      input.addEventListener('change', () => {
        choose(id);
        const now = models.querySelector('input:checked');
        if (now) now.focus();
      });
      return el('label', {className: 'ol-item', title: id || label}, input, el('span', {className: 'ol-item-name', textContent: label}),
        note ? el('span', {className: 'ol-item-note', textContent: note}) : null);
    }

    function found() {
      const query = search.value.trim().toLowerCase();
      return choices().filter((m) => `${m.id} ${m.label}`.toLowerCase().includes(query));
    }

    function renderModels() {
      const adapter = adapterOf(program) || {}, typed = search.value.trim();
      const list = found(), rows = list.map((m) => row(m.id, m.label, m.label.toLowerCase() === m.id.toLowerCase() ? '' : m.id));
      if (!typed) rows.unshift(row('', 'Default', 'As the CLI is set'));
      if (model && !chosen() && model !== typed) rows.push(row(model, model, 'Name you typed'));
      if (typed && !list.some((m) => m.id === typed)) rows.push(row(typed, typed, 'Use this name'));
      const top = models.scrollTop;
      models.replaceChildren(...rows);
      models.scrollTop = top;
      models.hidden = search.parentElement.hidden = !adapter.supports_model;
      search.placeholder = adapter.model_placeholder || '';
      hint.textContent = adapter.model_hint || '';
      hint.hidden = !adapter.supports_model || !hint.textContent;
    }

    function renderEffort() {
      const levels = efforts(), at = levels.indexOf(effort), last = Math.max(1, levels.length - 1);
      effortRow.hidden = !levels.length;
      range.max = Math.max(0, levels.length - 1);
      range.value = at < 0 ? Math.floor(levels.length / 2) : at;
      range.setAttribute('aria-valuetext', effort || 'default');
      word.textContent = effort || 'default';
      reset.disabled = !effort;
      slider.classList.toggle('unset', at < 0);
      slider.style.setProperty('--at', at < 0 ? Number(range.value) / last : at / last);
      stops.replaceChildren(...levels.map((level, i) => {
        const stop = el('i', {className: i <= at ? 'on' : ''});
        stop.style.setProperty('--at', i / last);
        return stop;
      }));
    }

    function renderChips() {
      const adapter = adapterOf(program), own = chosen();
      const label = own ? own.label : model.split('/').pop() || model || (adapter ? adapter.label : 'Model');
      const about = [adapter && adapter.label, model || 'default model', effort && `effort ${effort}`].filter(Boolean).join(' · ');
      chips.model.replaceChildren(brand(adapter), el('span', {textContent: label}), ...[pips(effort)].filter(Boolean));
      chips.model.title = about;
      chips.model.setAttribute('aria-label', `Model and effort: ${about}`);
      const cwd = path.value.trim();
      chips.folder.replaceChildren(icon('folder'), el('span', {textContent: cwd.split(/[\\/]/).filter(Boolean).pop() || 'Choose a folder'}));
      chips.folder.title = cwd || 'Working folder';
      chips.folder.classList.toggle('missing', !cwd);
      submit.disabled = busy || !adapter;
    }

    function renderFolders() {
      recent.replaceChildren(...folders.map((cwd) => {
        const item = el('button', {type: 'button', className: 'ol-item', title: cwd},
          el('span', {className: 'ol-item-name', textContent: cwd.split(/[\\/]/).filter(Boolean).pop() || cwd}),
          el('span', {className: 'ol-item-note', textContent: cwd}));
        item.setAttribute('aria-pressed', String(cwd === path.value.trim()));
        item.addEventListener('click', () => { path.value = cwd; fail(''); renderFolders(); renderChips(); });
        return item;
      }));
    }

    /** The CLIs and folders of a new /api/state. What is chosen so far stays. */
    function update(state) {
      const next = JSON.stringify([state.adapters, (state.agents || []).map((a) => a.cwd)]);
      if (next === sig) return;
      sig = next;
      adapters = (state.adapters || []).map((a) => ({...a,
        models: (a.models || []).map((m) => (typeof m === 'string' ? {id: m, label: m, efforts: []} : m))}));
      folders = [...new Set((state.agents || []).map((a) => a.cwd).filter(Boolean))];
      if (!adapterOf(program)) program = (adapters.find((a) => a.available !== false) || adapters[0] || {id: ''}).id;
      renderTabs();
      choose(model);
      renderFolders();
    }

    function clear() {
      form.reset();
      model = effort = '';
      resume.setAttribute('aria-pressed', 'false');
      fail('');
      choose('');
      renderFolders();
    }

    search.addEventListener('input', renderModels);
    search.addEventListener('keydown', (event) => {
      if (event.key !== 'Enter' || event.isComposing || event.keyCode === 229) return;
      event.preventDefault();  // Takes the model; it does not create the agent yet.
      const typed = search.value.trim(), list = found();
      if (typed) choose((list.find((m) => m.id === typed) || (list.length === 1 ? list[0] : {id: typed})).id);
    });
    const pick = () => { effort = efforts()[Number(range.value)] || ''; renderEffort(); renderChips(); };
    range.addEventListener('input', pick);
    // On the default the thumb already rests on a level: choosing that one changes no value.
    range.addEventListener('pointerup', () => { if (!effort) pick(); });
    range.addEventListener('keydown', (event) => {
      const take = event.key === 'Enter' || event.key === ' ';
      if (take) event.preventDefault();
      // Nor does a key that points beyond the end where it rests.
      const at = Number(range.value);
      const beyond = (at === Number(range.max) && ['ArrowRight', 'ArrowUp', 'End'].includes(event.key))
        || (at === 0 && ['ArrowLeft', 'ArrowDown', 'Home'].includes(event.key));
      if (!effort && (take || beyond)) pick();
    });
    reset.addEventListener('click', () => { effort = ''; renderEffort(); renderChips(); range.focus(); });
    path.addEventListener('input', () => { fail(''); renderFolders(); renderChips(); });
    path.addEventListener('keydown', (event) => {
      if (event.key !== 'Enter' || event.isComposing || event.keyCode === 229) return;
      event.preventDefault();
      openSheet('');
      submit.focus();
    });
    browse.addEventListener('click', async () => {
      browse.disabled = true;
      fail('');
      try {
        const picked = await pickFolder(path.value.trim());
        if (picked) path.value = picked;
        renderFolders();
        renderChips();
      } catch (problem) {
        fail(problem.message);
      } finally {
        browse.disabled = false;
      }
    });
    cancel.addEventListener('click', () => dialog.close());
    dialog.addEventListener('cancel', (event) => {
      if (event.target !== dialog || !sheet) return;
      event.preventDefault();  // Esc closes the sheet first.
      const from = chips[sheet];
      openSheet('');
      from.focus();
    });
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (busy) return;
      if (!path.value.trim()) {
        openSheet('folder');
        fail('Choose a working folder.');
        return;
      }
      busy = true;
      renderChips();
      fail('');
      try {
        await create({name: name.value.trim(), program, model, effort, cwd: path.value.trim(), resume: resuming()});
        dialog.close();
        clear();
      } catch (problem) {
        fail(problem.message);
      } finally {
        busy = false;
        renderChips();
      }
    });

    return {
      update,
      open() {
        fail('');
        dialog.showModal();
        openSheet('');
        name.focus();
      },
    };
  }

  return {mount, pips};
})();
