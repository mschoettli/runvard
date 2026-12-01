'use strict';

globalThis.RunvardMapDetails = {
  create({getState, getTopology, t, el, icon, deviceIcon, decorateSymbol, kindLabel, label, status, date, originLabel, groupLabel, request, refresh, onSelection, revealNode}) {
    const dialog = document.getElementById('details');
    const viewport = document.getElementById('viewport');
    const narrow = window.matchMedia('(max-width: 760px)');
    const drafts = new Map();
    const expanded = new Set();
    const saving = new Set();
    const feedback = new Map();
    let selected = '';

    const heading = el('header', 'detail-heading');
    const symbol = el('span', 'node-icon');
    const title = el('h2');
    title.id = 'detail-title';
    title.tabIndex = -1;
    const back = el('button', 'detail-close btn ghost');
    back.type = 'button';
    back.onclick = close;
    heading.append(symbol, title, back);
    const body = el('div', 'detail-body');
    const facts = el('div', 'detail-facts');
    const pathSection = el('section', 'detail-path');
    const connections = el('section', 'detail-connections');
    const editArea = el('div', 'detail-edit');
    const notice = el('p', 'detail-feedback hint');
    notice.setAttribute('role', 'status');
    body.append(facts, pathSection, connections, editArea, notice);
    dialog.append(heading, body);

    function close() {
      if (!selected) return;
      const previous = selected;
      selected = '';
      dialog.close();
      const returnId = onSelection('') || previous;
      const node = Array.from(viewport.querySelectorAll('.node')).find(button => button.dataset.id === returnId);
      (node || viewport).focus({preventScroll: true});
    }

    function present() {
      if (narrow.matches) dialog.showModal();
      else dialog.show();
    }

    function select(id) {
      if (!getState().devices.some(device => device.id === id)) return;
      if (selected !== id) {
        selected = id;
        onSelection(id);
        render(true);
      }
      if (!dialog.open) present();
      body.scrollTop = 0;
      dialog.scrollTop = 0;
      title.focus({preventScroll: true});
    }

    dialog.addEventListener('cancel', event => {
      event.preventDefault();
      close();
    });
    document.addEventListener('keydown', event => {
      if (event.key !== 'Escape' || !dialog.open || event.defaultPrevented) return;
      const modal = document.querySelector('dialog:modal');
      if (modal && modal !== dialog) return;
      event.preventDefault();
      close();
    });
    narrow.addEventListener('change', () => {
      if (!dialog.open) return;
      const focused = dialog.contains(document.activeElement) ? document.activeElement : title;
      dialog.close();
      present();
      focused.focus({preventScroll: true});
    });

    function renderFacts(device, topology, byId, links, path) {
      const badge = el('div', 'detail-status');
      badge.append(el('i', 'status-dot ' + status(device)), el('span', '', t(status(device))));
      const kind = [kindLabel(device), device.room].filter(Boolean).join(' · ');
      facts.replaceChildren(badge, el('div', 'device-kind', kind));
      let parentId = path.at(-2);
      let uplink = links.find(link => parentId && (link.source === parentId || link.target === parentId));
      if (!parentId) {
        const direct = links.filter(link => link.origin === 'local' && link.target === device.id && link.type === 'wlan');
        if (direct.length === 1) {
          uplink = direct[0];
          parentId = uplink.source;
        }
      }
      const medium = topology.deviceMedia[device.id];
      const kindOfLink = medium === 'unknown' && uplink ? uplink.type : medium;
      const parent = byId.get(parentId);
      const accessPoint = kindOfLink === 'wlan' && (uplink?.origin === 'local' || ['gateway','repeater','router','accesspoint'].includes(topology.deviceKinds[parentId]));
      const origins = new Set(uplink?.origins);
      if (device.detected_connection_type === kindOfLink) origins.add('local');
      const values = [
        ['IP', device.ip], ['MAC', device.mac], ['IEEE', device.ieee],
        ['connectionType', groupLabel(kindOfLink)],
        [accessPoint ? 'accessPoint' : 'viaDevice', parent && label(parent)],
        ['origin', origins.size ? originLabel({origins:[...origins]}) : null],
        ['detectionSource', device.neighbor_state ? t('neighborOrigin') : null],
        ['manufacturer', device.manufacturer], ['model', device.model],
        ['battery', device.battery == null ? null : device.battery + ' %'], ['lqi', device.linkquality],
        ['lastSeen', device.last_seen ? date(device.last_seen) : null],
      ];
      for (const [key, value] of values) {
        if (value == null || value === '') continue;
        const address = ['IP', 'MAC', 'IEEE'].includes(key);
        const row = el('div', address ? 'kv mono' : 'kv');
        row.append(el('span', '', address ? key : t(key)), el('strong', '', String(value)));
        facts.append(row);
      }
    }

    function navigate(id) {
      revealNode(id);
      select(id);
    }

    function renderPath(device, byId, path, topology) {
      const focused = pathSection.contains(document.activeElement) ? document.activeElement.dataset.stop : '';
      const heading = el('h3','',t('connectionPath'));
      if (!path.length) {
        pathSection.replaceChildren(heading,el('p','hint',t('noKnownPath')));
        return;
      }
      const list = el('ol');
      let replacement;
      for (let i=0; i<path.length; i++) {
        const id = path[i];
        const other = byId.get(id);
        const row = el('li','path-stop');
        if (i) {
          const key = JSON.stringify([path[i-1],id].sort());
          row.dataset.type = topology.linkByKey.get(key)?.type || 'unknown';
        }
        const stop = el(id === device.id ? 'span' : 'button','',label(other));
        if (id === device.id) row.setAttribute('aria-current','true');
        else {
          stop.type = 'button';
          stop.dataset.stop = id;
          stop.onclick = () => navigate(id);
          if (focused === id) replacement = stop;
        }
        row.append(stop);
        list.append(row);
      }
      pathSection.replaceChildren(heading,list);
      if (focused) (replacement || title).focus({preventScroll:true});
    }

    function renderConnections(device, devices, links) {
      const list = el('div', 'neighbors');
      const focused = connections.contains(document.activeElement) ? document.activeElement.dataset.edge : '';
      let replacement;
      for (const edge of links) {
        const other = devices.get(device.id === edge.source ? edge.target : edge.source);
        if (!other) continue;
        const link = el('button', 'neighbor');
        link.type = 'button';
        link.dataset.edge = other.id;
        const copy = el('span');
        copy.append(el('strong', '', label(other)), el('small', '', originLabel(edge)));
        for (const direction of edge.directions) {
          const values = {from:label(devices.get(direction.source)),to:label(devices.get(direction.target)),value:direction.lqi};
          copy.append(el('small','direction-lqi',t('lqiDirection').replace(/\{(from|to|value)\}/g,(_,key) => values[key])));
        }
        link.append(icon(deviceIcon(other)), copy);
        link.onclick = () => navigate(other.id);
        if (link.dataset.edge === focused) replacement = link;
        list.append(link);
      }
      if (!list.childElementCount) {
        const empty = el('div', 'connection-empty');
        empty.append(icon('link'), el('p', '', t('noConnections')));
        list.append(empty);
      }
      connections.replaceChildren(el('h3', '', t('connections')), list);
      if (focused) (replacement || title).focus({preventScroll: true});
    }

    function field(form, name, caption, tag, value, options) {
      const wrapper = el('label');
      const input = el(tag);
      input.name = name;
      if (tag === 'select') {
        for (const [id, text] of options) input.append(new Option(text, id));
      } else {
        input.maxLength = name === 'notes' ? 1000 : 160;
      }
      input.value = value;
      wrapper.append(el('span', '', t(caption)), input);
      form.append(wrapper);
    }

    function renderEditor(device, state) {
      if (!state.can_edit) {
        editArea.replaceChildren(el('p', 'hint', t('readOnly')));
        return;
      }
      const id = device.id;
      const draft = drafts.get(id) || {};
      const editor = el('details', 'editor');
      editor.open = expanded.has(id);
      editor.ontoggle = () => {
        if (editor.isConnected) {
          if (editor.open) expanded.add(id);
          else expanded.delete(id);
        }
      };
      const disclosure = el('summary');
      disclosure.append(icon('edit'), el('span', '', t('edit')));
      const form = el('form');
      const parents = state.devices.filter(other => other.id !== id).map(other => [other.id, label(other)]);
      field(form, 'label', 'name', 'input', draft.label ?? device.label ?? '');
      field(form, 'room', 'room', 'input', draft.room ?? device.room ?? '');
      field(form, 'notes', 'notes', 'textarea', draft.notes ?? device.notes ?? '');
      field(form, 'parent', 'parent', 'select', draft.parent ?? device.parent ?? '', [['', t('none')], ...parents]);
      field(form, 'connection_type', 'connectionType', 'select', draft.connection_type ?? device.connection_type ?? 'unknown', [
        ['unknown', t('groupUnknown')], ['lan', t('groupLan')], ['wlan', t('groupWlan')],
      ]);
      form.oninput = event => {
        const {name, value} = event.target;
        const updates = {...drafts.get(id), [name]: value};
        drafts.set(id, updates);
        expanded.add(id);
        feedback.delete(id);
        notice.textContent = '';
      };
      const save = el('button', 'btn', t('save'));
      save.type = 'submit';
      save.disabled = saving.has(id);
      form.append(save);
      form.onsubmit = async event => {
        event.preventDefault();
        if (saving.has(id)) return;
        const changes = drafts.get(id) || {};
        saving.add(id);
        save.disabled = true;
        try {
          if (Object.keys(changes).length) await request('device', {id, ...changes});
          const remaining = {...drafts.get(id)};
          for (const [key, value] of Object.entries(changes)) {
            if (remaining[key] === value) delete remaining[key];
          }
          if (Object.keys(remaining).length) drafts.set(id, remaining);
          else {
            drafts.delete(id);
            expanded.delete(id);
            feedback.set(id, 'saved');
          }
          await refresh(true);
        } catch (err) {
          feedback.set(id, err.message === 'invalid' ? 'invalid' : 'error');
        } finally {
          saving.delete(id);
          if (selected === id) render(true);
        }
      };
      editor.append(disclosure, form);
      editArea.replaceChildren(editor);
    }

    function render(forceEditor = false) {
      if (!selected) return;
      const state = getState();
      const device = state.devices.find(item => item.id === selected);
      if (!device) { close(); return; }
      decorateSymbol(symbol,device);
      title.textContent = label(device);
      back.textContent = t('backToMap');
      const topology = getTopology();
      const byId = new Map(state.devices.map(other => [other.id,other]));
      const path = topology.pathTo(device.id);
      const links = topology.links.filter(link => link.source === device.id || link.target === device.id);
      renderFacts(device,topology,byId,links,path);
      renderPath(device,byId,path,topology);
      renderConnections(device,byId,links);
      // Polls can update the topology while someone types or uses a native select.
      // Keep the open editor mounted until a language, device or permission change.
      const editor = editArea.querySelector('details');
      if (forceEditor || !state.can_edit || !editor?.open) {
        const oldFocus = editArea.contains(document.activeElement) ? document.activeElement : null;
        const caret = typeof oldFocus?.selectionStart === 'number' ? [oldFocus.selectionStart, oldFocus.selectionEnd] : null;
        renderEditor(device, state);
        if (oldFocus) {
          const form = editArea.querySelector('form');
          const visibleEditor = editArea.querySelector('details')?.open;
          const next = (visibleEditor && form?.elements.namedItem(oldFocus.name)) || editArea.querySelector('summary') || title;
          next.focus({preventScroll: true});
          if (caret && next.setSelectionRange) next.setSelectionRange(...caret);
        }
      }
      const message = feedback.has(selected) ? t(feedback.get(selected)) : '';
      if (notice.textContent !== message) notice.textContent = message;
    }

    return {select, close, render};
  }
};
