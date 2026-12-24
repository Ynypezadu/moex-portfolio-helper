// Интерактивный масштабируемый граф устройства агента Autemn.
(() => {
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const STATE_LABELS = {
    active: 'Работает',
    disabled: 'Отключено',
    optional_off: 'Опц. не подключено',
    warn: 'Внимание',
  };

  const CARD_W = 244;
  const CARD_H = 60;
  const COL_GAP = 94;
  const ROW_GAP = 14;
  const COL_HEAD_H = 54;
  const PAD_X = 28;
  const PAD_Y = 24;

  let graphData = null;
  let currentFilter = 'all';
  let selectedId = null;
  let hoverId = null;
  let viewBox = { x: 0, y: 0, w: 1200, h: 720 };
  let baseBounds = { w: 1200, h: 720 };
  let nodePos = new Map();
  let nodes = new Map();
  let local = false;
  let request;
  const pointers = new Map();
  let didDrag = false;
  let initialized = false;

  const el = id => document.getElementById(id);

  function svgEl(tag, attrs = {}, text = null) {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v !== null && v !== undefined) node.setAttribute(k, String(v));
    }
    if (text !== null && text !== undefined) node.textContent = String(text);
    return node;
  }

  function truncate(str, maxLen) {
    const s = String(str || '').trim();
    return s.length > maxLen ? s.slice(0, maxLen - 1) + '…' : s;
  }

  function setViewBox(vb) {
    viewBox = vb;
    el('scheme-svg').setAttribute('viewBox', [vb.x, vb.y, vb.w, vb.h].join(' '));
    const pct = el('scheme-zoom-pct');
    if (pct && baseBounds.w > 0) {
      pct.textContent = Math.round((baseBounds.w / viewBox.w) * 100) + '%';
    }
  }

  function fitView() {
    setViewBox({ x: 0, y: 0, w: baseBounds.w, h: baseBounds.h });
  }

  // Матрица учитывает свободные поля по краям SVG при preserveAspectRatio.
  function zoomBy(factor, point, dx = 0, dy = 0) {
    const matrix = el('scheme-svg').getScreenCTM();
    if (!matrix?.a || !Number.isFinite(factor) || factor <= 0) return;
    const { x, y, w, h } = viewBox;
    const anchor = point ? point.matrixTransform(matrix.inverse()) : { x: x + w / 2, y: y + h / 2 };
    const ratio = Math.max(baseBounds.w / 6, Math.min(baseBounds.w * 2, w / factor)) / w;
    setViewBox({
      x: x + (anchor.x - x) * (1 - ratio) - dx * ratio / matrix.a,
      y: y + (anchor.y - y) * (1 - ratio) - dy * ratio / matrix.d,
      w: w * ratio, h: h * ratio,
    });
  }

  function matchesFilter(node) {
    if (currentFilter === 'active' || currentFilter === 'warn') return node.state === currentFilter;
    if (currentFilter === 'off') return node.state === 'disabled' || node.state === 'optional_off';
    return true;
  }

  function renderSummary(summary) {
    const { active = 0, warn = 0, disabled = 0, optional_off = 0 } = summary || {};
    const counts = { all: nodes.size, active, warn, off: disabled + optional_off };
    for (const btn of document.querySelectorAll('[data-scheme-filter]')) {
      const key = btn.dataset.schemeFilter;
      const count = btn.querySelector('span') || document.createElement('span');
      count.textContent = counts[key];
      btn.append(count);
      if (key === 'off') btn.title = `Отключено: ${disabled} · Не подключено: ${optional_off}`;
    }
  }

  function renderInspector(node) {
    const box = el('scheme-inspector');
    if (!box) return;
    box.replaceChildren();
    box.scrollTop = 0;
    if (!node || !graphData) {
      const p = document.createElement('p');
      p.className = 'muted';
      p.textContent = 'Нажмите на любой блок схемы, чтобы увидеть, что он делает, что включено сейчас и с чем он связан.';
      box.append(p);
      return;
    }

    const head = document.createElement('div');
    head.className = 'scheme-insp-head';
    const title = document.createElement('strong');
    title.textContent = node.title;
    const badge = document.createElement('span');
    badge.className = `scheme-insp-badge is-${node.state}`;
    badge.textContent = STATE_LABELS[node.state] || node.state;
    const fact = document.createElement('span');
    fact.textContent = node.fact;
    const focus = document.createElement('button');
    focus.type = 'button';
    focus.className = 'btn btn-quiet btn-sm';
    focus.id = 'scheme-focus';
    focus.textContent = local ? '← Вся схема' : 'Только связи';
    focus.onclick = () => {
      local = !local;
      setFilter('all');
      renderGraph(graphData);
      el('scheme-focus')?.focus({ preventScroll: true });
    };
    head.append(focus, title, badge, fact);

    const how = document.createElement('p');
    how.textContent = `${node.short} ${node.how}`;

    const meta = document.createElement('div');
    meta.className = 'scheme-insp-meta';
    const sched = document.createElement('span');
    sched.textContent = `Когда: ${node.schedule}`;
    meta.append(sched);
    if (node.modules && node.modules.length) {
      const mods = document.createElement('span');
      mods.textContent = `Файлы: ${node.modules.join(', ')}`;
      meta.append(mods);
    }
    if (node.toggle_hint) {
      const tog = document.createElement('span');
      tog.textContent = `Управление: ${node.toggle_hint}`;
      meta.append(tog);
    }

    box.append(head, how, meta);

    const byId = Object.fromEntries(graphData.nodes.filter(matchesFilter).map(n => [n.id, n]));
    const incoming = (graphData.edges || []).filter(e => e.to === node.id && byId[e.from]);
    const outgoing = (graphData.edges || []).filter(e => e.from === node.id && byId[e.to]);

    const addLinks = (label, list, key) => {
      if (!list.length) return;
      const row = document.createElement('div');
      row.className = 'scheme-insp-links';
      const lbl = document.createElement('span');
      lbl.className = 'muted';
      lbl.textContent = label;
      row.append(lbl);
      const seen = new Set();
      for (const edge of list) {
        const target = byId[edge[key]];
        if (!target || seen.has(target.id)) continue;
        seen.add(target.id);
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'scheme-link-chip';
        btn.textContent = edge.label ? `${target.title} (${edge.label})` : target.title;
        btn.addEventListener('click', () => {
          selectNode(target.id, true);
          el('scheme-svg').querySelector('.is-selected')?.focus({ preventScroll: true });
        });
        row.append(btn);
      }
      box.append(row);
    };

    addLinks('Откуда берёт:', incoming, 'from');
    addLinks('Куда отдаёт:', outgoing, 'to');
  }

  function applyHighlight() {
    const svg = el('scheme-svg');
    if (!svg || !graphData) return;
    const focusId = local ? selectedId : hoverId || selectedId;
    const connected = new Set();
    if (focusId) {
      connected.add(focusId);
      for (const e of graphData.edges || []) {
        if (e.from === focusId) connected.add(e.to);
        if (e.to === focusId) connected.add(e.from);
      }
    }

    for (const g of svg.querySelectorAll('.scheme-node')) {
      const nid = g.getAttribute('data-node-id');
      g.classList.toggle('is-selected', nid === selectedId);
      const dimByFocus = Boolean(focusId && !connected.has(nid));
      g.classList.toggle('is-dim', dimByFocus);
    }

    for (const path of svg.querySelectorAll('.scheme-edge')) {
      const src = path.getAttribute('data-from');
      const dst = path.getAttribute('data-to');
      const isIn = Boolean(focusId && dst === focusId);
      const isOut = Boolean(focusId && src === focusId);
      path.classList.toggle('is-in', isIn);
      path.classList.toggle('is-out', isOut);
      path.classList.toggle('is-dim', Boolean(focusId) && !isIn && !isOut);
      if (isIn) path.setAttribute('marker-end', 'url(#scheme-arrow-in)');
      else if (isOut) path.setAttribute('marker-end', 'url(#scheme-arrow-out)');
      else path.setAttribute('marker-end', 'url(#scheme-arrow)');
    }
  }

  function selectNode(id, centerOnNode = false) {
    hoverId = null;
    selectedId = id;
    const node = nodes.get(id);
    if (local || (node && !nodePos.has(id))) {
      if (!node) local = false;
      setFilter('all');
      renderGraph(graphData);
      return;
    }
    renderInspector(node);
    applyHighlight();
    if (centerOnNode && node) {
      const p = nodePos.get(id);
      setViewBox({ ...viewBox, x: p.x + (CARD_W - viewBox.w) / 2, y: p.y + (CARD_H - viewBox.h) / 2 });
    }
  }

  function setFilter(value) {
    currentFilter = value;
    for (const btn of document.querySelectorAll('[data-scheme-filter]')) {
      btn.setAttribute('aria-pressed', String(btn.dataset.schemeFilter === value));
    }
  }

  function columns(data) {
    const items = data.nodes.filter(matchesFilter);
    if (!local) return data.columns.map(c => ({
      ...c, items: items.filter(n => n.column === c.id)
    })).filter(c => c.items.length);

    const inputs = new Set(), outputs = new Set();
    for (const edge of data.edges) {
      if (edge.to === selectedId) inputs.add(edge.from);
      if (edge.from === selectedId) outputs.add(edge.to);
    }
    return [
      { title: 'Получает от', items: items.filter(n => inputs.has(n.id)) },
      { title: 'В центре', items: [nodes.get(selectedId)] },
      { title: 'Передаёт в', items: items.filter(n => outputs.has(n.id) && !inputs.has(n.id)) },
    ];
  }

  function renderGraph(data, keepZoom = false) {
    const previous = baseBounds;
    graphData = data;
    hoverId = null;
    nodes = new Map(data.nodes.map(n => [n.id, n]));
    if (!nodes.has(selectedId) || !matchesFilter(nodes.get(selectedId))) {
      selectedId = null;
      local = false;
    }
    renderSummary(data.summary);

    const svg = el('scheme-svg');
    if (!svg) return;
    svg.replaceChildren();

    const defs = svgEl('defs');
    const mkArrow = (id, clsColor) => {
      const m = svgEl('marker', {
        id,
        viewBox: '0 0 10 10',
        refX: '8.5',
        refY: '5',
        markerWidth: '6',
        markerHeight: '6',
        orient: 'auto-start-reverse',
      });
      m.append(svgEl('path', { d: 'M 0 1.5 L 8.5 5 L 0 8.5 z', fill: clsColor }));
      return m;
    };
    defs.append(
      mkArrow('scheme-arrow', 'var(--axis)'),
      mkArrow('scheme-arrow-in', 'var(--accent)'),
      mkArrow('scheme-arrow-out', 'var(--brand)'),
    );
    svg.append(defs);

    const cols = columns(data);
    const maxRows = Math.max(local ? 5 : 1, ...cols.map(c => c.items.length));
    const stride = CARD_H + ROW_GAP;
    baseBounds = {
      w: PAD_X * 2 + Math.max(1, cols.length) * (CARD_W + COL_GAP) - COL_GAP,
      h: PAD_Y * 2 + COL_HEAD_H + maxRows * stride - ROW_GAP,
    };
    nodePos.clear();
    const colLayer = svgEl('g', { class: 'scheme-cols' });
    if (!cols.length) colLayer.append(svgEl('text', { x: PAD_X, y: 62, class: 'scheme-col-title' }, 'Нет подходящих механизмов'));
    cols.forEach((col, ci) => {
      const x = PAD_X + ci * (CARD_W + COL_GAP);
      colLayer.append(svgEl('text', { x, y: PAD_Y + 14, class: 'scheme-col-title' }, col.title));
      if (col.subtitle) colLayer.append(svgEl('text', { x, y: PAD_Y + 32, class: 'scheme-col-sub' }, col.subtitle));
      const offset = (maxRows - col.items.length) * stride / 2;
      col.items.forEach((node, ri) => {
        nodePos.set(node.id, { x, y: PAD_Y + COL_HEAD_H + offset + ri * stride });
      });
    });
    svg.append(colLayer);

    const edgeLayer = svgEl('g', { class: 'scheme-edges' });
    for (const edge of data.edges || []) {
      if (local && edge.from !== selectedId && edge.to !== selectedId) continue;
      const p1 = nodePos.get(edge.from);
      const p2 = nodePos.get(edge.to);
      if (!p1 || !p2) continue;
      const same = p1.x === p2.x;
      const forward = p1.x <= p2.x;
      const x1 = forward ? p1.x + CARD_W : p1.x;
      const y1 = p1.y + CARD_H / 2;
      const x2 = forward && !same ? p2.x : p2.x + CARD_W;
      const y2 = p2.y + CARD_H / 2;
      const dx = Math.max(44, Math.abs(x2 - x1) * 0.48);
      const c1x = forward ? x1 + dx : x1 - dx;
      const c2x = forward && !same ? x2 - dx : x2 + dx;
      const d = `M ${x1} ${y1} C ${c1x} ${y1}, ${c2x} ${y2}, ${x2} ${y2}`;
      const path = svgEl('path', {
        d,
        class: 'scheme-edge',
        'data-from': edge.from,
        'data-to': edge.to,
        'marker-end': 'url(#scheme-arrow)',
      });
      if (edge.label) path.append(svgEl('title', {}, `${edge.label}`));
      edgeLayer.append(path);
    }
    svg.append(edgeLayer);

    const nodeLayer = svgEl('g', { class: 'scheme-nodes' });
    for (const node of data.nodes || []) {
      const pos = nodePos.get(node.id);
      if (!pos) continue;
      const g = svgEl('g', {
        class: `scheme-node is-${node.state}`,
        transform: `translate(${pos.x}, ${pos.y})`,
        'data-node-id': node.id,
        tabindex: '0',
        role: 'button',
        'aria-label': `${node.title}: ${node.fact}`,
      });
      g.append(svgEl('rect', { x: 0, y: 0, width: CARD_W, height: CARD_H, rx: 11, class: 'scheme-node-bg' }));
      g.append(svgEl('circle', { cx: 17, cy: 21, r: 4, class: 'scheme-node-dot' }));
      g.append(svgEl('text', { x: 29, y: 25, class: 'scheme-node-title' }, node.title));
      g.append(svgEl('text', { x: 13, y: 46, class: 'scheme-node-fact' }, node.fact));
      g.append(svgEl('title', {}, [node.title, node.fact, node.schedule].join(' · ')));

      g.addEventListener('click', e => {
        if ((didDrag && e.detail) || e.detail > 1) return;
        e.stopPropagation();
        selectNode(node.id, false);
        el('scheme-svg').querySelector('.is-selected')?.focus({ preventScroll: true });
      });
      g.addEventListener('keydown', e => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          selectNode(node.id, false);
          if (local) el('scheme-svg').querySelector('.is-selected')?.focus({ preventScroll: true });
        }
      });
      g.addEventListener('pointerenter', e => { if (!pointers.size && e.pointerType !== 'touch') { hoverId = node.id; applyHighlight(); } });
      g.addEventListener('pointerleave', () => { hoverId = null; applyHighlight(); });
      nodeLayer.append(g);
    }
    svg.append(nodeLayer);

    for (const label of nodeLayer.querySelectorAll('text')) {
      const limit = CARD_W - Number(label.getAttribute('x')) - 10;
      const full = label.textContent;
      let length = full.length;
      while (length > 1 && label.getComputedTextLength() > limit) {
        length = Math.min(length - 1, Math.floor(length * limit / label.getComputedTextLength()));
        label.textContent = truncate(full, length);
      }
    }
    if (!keepZoom || baseBounds.w !== previous.w || baseBounds.h !== previous.h) fitView();
    else setViewBox(viewBox);
    renderInspector(nodes.get(selectedId));
    applyHighlight();
  }

  async function loadGraph() {
    request?.abort();
    const controller = new AbortController();
    request = controller;
    const error = el('scheme-error');
    error.hidden = true;
    const button = el('scheme-refresh');
    button.textContent = 'Обновляю…';
    try {
      const resp = await fetch('/api/system-graph', { signal: controller.signal, headers: { Accept: 'application/json' } });
      if (!resp.ok) throw new Error('HTTP ' + resp.status);
      const data = await resp.json();
      if (controller.signal.aborted) return;
      const hadFocus = document.activeElement?.dataset.nodeId;
      renderGraph(data, true);
      if (hadFocus) [...el('scheme-svg').querySelectorAll('.scheme-node')].find(n => n.dataset.nodeId === hadFocus)?.focus();
    } catch (err) {
      if (controller.signal.aborted) return;
      error.hidden = false;
      error.textContent = 'Не удалось обновить схему. ' + (graphData ? 'Показаны прежние данные.' : 'Нажмите «Обновить».');
    } finally {
      if (request === controller) button.textContent = 'Обновить';
    }
  }

  function bindControls() {
    if (initialized) return;
    initialized = true;
    const stage = el('scheme-stage');
    const dialog = el('scheme-dialog');

    el('scheme-zoom-in')?.addEventListener('click', () => zoomBy(1.25));
    el('scheme-zoom-out')?.addEventListener('click', () => zoomBy(0.8));
    el('scheme-fit')?.addEventListener('click', fitView);
    el('scheme-refresh')?.addEventListener('click', () => loadGraph());

    for (const btn of document.querySelectorAll('[data-scheme-filter]')) {
      btn.addEventListener('click', () => {
        local = false;
        setFilter(btn.dataset.schemeFilter);
        if (graphData) renderGraph(graphData);
      });
    }

    stage.addEventListener('dblclick', e => e.preventDefault());
    // На macOS Safari отдаёт щипок трекпада как GestureEvent.
    let lastScale = null;
    stage.addEventListener('gesturestart', e => {
      e.preventDefault();
      lastScale = 1;
    }, { passive: false });
    stage.addEventListener('gesturechange', e => {
      e.preventDefault();
      if (pointers.size < 2 && lastScale && e.scale > 0) {
        zoomBy(e.scale / lastScale, new DOMPoint(e.clientX, e.clientY));
        lastScale = e.scale;
      }
    }, { passive: false });
    stage.addEventListener('gestureend', () => { lastScale = null; });
    stage.addEventListener('wheel', e => {
      e.preventDefault();
      if (lastScale) return;
      const unit = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? stage.clientHeight : 1;
      const step = -e.deltaY * unit * (e.ctrlKey ? 0.008 : 0.0013);
      if (step) zoomBy(Math.exp(Math.max(-0.12, Math.min(0.12, step))), new DOMPoint(e.clientX, e.clientY));
    }, { passive: false });

    for (const event of ['selectstart', 'dragstart', 'mousedown']) {
      stage.addEventListener(event, e => e.preventDefault());
    }
    stage.addEventListener('click', e => {
      if (!didDrag && e.detail < 2 && !e.target.closest('.scheme-node')) selectNode(null);
    });

    function gesture() {
      const [a, b] = pointers.values();
      if (!b) return { center: a, distance: 0 };
      return { center: new DOMPoint((a.x + b.x) / 2, (a.y + b.y) / 2), distance: Math.hypot(a.x - b.x, a.y - b.y) };
    }
    stage.addEventListener('pointerdown', e => {
      if (e.button !== 0 || pointers.size >= 2) return;
      didDrag = pointers.size > 0;
      pointers.set(e.pointerId, new DOMPoint(e.clientX, e.clientY));
      (e.target.closest('.scheme-node') || stage).setPointerCapture(e.pointerId);
    });
    stage.addEventListener('pointermove', e => {
      if (!pointers.has(e.pointerId)) return;
      const before = gesture();
      const pt = new DOMPoint(e.clientX, e.clientY);
      if (!didDrag && Math.hypot(pt.x - before.center.x, pt.y - before.center.y) < 4) return;
      didDrag = true;
      if (hoverId) { hoverId = null; applyHighlight(); }
      stage.classList.add('is-dragging');
      pointers.set(e.pointerId, pt);
      const after = gesture();
      zoomBy(before.distance && after.distance ? after.distance / before.distance : 1,
        before.center, after.center.x - before.center.x, after.center.y - before.center.y);
    });
    const finish = e => {
      pointers.delete(e.pointerId);
      if (!pointers.size) stage.classList.remove('is-dragging');
    };
    for (const event of ['pointerup', 'pointercancel', 'lostpointercapture']) stage.addEventListener(event, finish);
    dialog.addEventListener('close', () => {
      request?.abort();
      lastScale = null;
      pointers.clear();
      stage.classList.remove('is-dragging');
    });

    dialog?.addEventListener('keydown', e => {
      if (e.key === '+' || e.key === '=') { e.preventDefault(); zoomBy(1.2); }
      else if (e.key === '-' || e.key === '_') { e.preventDefault(); zoomBy(0.84); }
      else if (e.key === '0') { e.preventDefault(); fitView(); }
    });
  }

  function openSchemeDialog() {
    const dialog = el('scheme-dialog');
    if (!dialog) return;
    bindControls();
    if (!dialog.open) dialog.showModal();
    loadGraph();
  }

  window.openSchemeDialog = openSchemeDialog;
})();
