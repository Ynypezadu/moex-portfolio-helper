// Расставляем оригинальные элементы до подключения их обработчиков.
(() => {
  const $ = sel => document.querySelector(sel);
  const all = sel => Array.from(document.querySelectorAll(sel));
  const move = (dest, ...selectors) => {
    const node = $(dest);
    if (node) for (const selector of selectors) node.append(...all(selector));
  };
  const make = (tag, text, cls) => {
    const node = document.createElement(tag);
    node.textContent = text;
    if (cls) node.className = cls;
    return node;
  };
  move('#tools', '#btn-upload', '#file-input');
  if ($('#btn-music')) move('#tools', '#btn-music', '#music-data', '#bg-music');
  all('.topbar-actions button').forEach(b => {
    b.append(make('span', b.getAttribute('aria-label') || b.title));
    b.addEventListener('click', () => $('#extras').hidePopover());
    $('#extras').append(b);
  });
  all('#tools [popovertarget]').forEach(button => {
    const panel = document.getElementById(button.getAttribute('popovertarget'));
    let openAt;
    function align() {
      openAt = window.scrollY;
      const r = button.getBoundingClientRect();
      panel.style.top = Math.min(r.bottom + 5, Math.max(8, innerHeight - panel.offsetHeight - 8)) + 'px';
      panel.style.right = Math.max(10, Math.min(innerWidth - panel.offsetWidth - 10, innerWidth - r.right)) + 'px';
    }
    panel.addEventListener('beforetoggle', () => { openAt = window.scrollY; });
    // Раскрытие журнала меняет габариты меню. toggle у details не всплывает.
    panel.addEventListener('toggle', () => { if (panel.matches(':popover-open')) align(); }, true);
    window.addEventListener('resize', align);
    window.addEventListener('scroll', () => { if (panel.matches(':popover-open') && Math.abs(scrollY - openAt) > 5) panel.hidePopover(); }, {passive:true});
  });
  $('#local-day').textContent = new Intl.DateTimeFormat('ru-RU', {
    weekday:'long', day:'numeric', month:'long', timeZone:'Asia/Yekaterinburg'
  }).format(new Date());
  move('#diagnostics', '.topbar-meta .status-line', '.topbar-meta .next-analysis', '.topbar-meta .task-failures');
  $('#extras').append($('#diagnostics'));
  move('#system-line', '.topbar-meta .status-problem:not(summary)');
  move('#messages', '.wrap > .banner', '#action-feedback');
  move('#equity', '.hero-main', '.accounts-strip');
  move('#metrics', '.hero-mini');
  if (!$('#welcome')) move('#equity', '.bybit-mini');
  // Итог открывает разбивку своего счёта. Отдельные строки можно смотреть по одной.
  let visibleBalance = null;
  let revealed = [];
  function conceal() {
    for (const item of revealed) {
      item.classList.remove('revealed');
      item.firstElementChild.setAttribute('aria-hidden', 'true');
      item.removeAttribute('title');
    }
    revealed = [];
    visibleBalance = null;
  }
  for (const amount of all('.balance')) {
    const total = amount.closest('.hero-value');
    const crypto = amount.closest('.bybit-mini .mini-value');
    const group = total ? [amount, ...all('#equity .acc-val .balance')]
      : crypto ? all('.bybit-mini .balance') : [amount];
    function reveal() {
      if (visibleBalance === amount || document.hidden) return;
      conceal();
      visibleBalance = amount;
      revealed = group;
      for (const item of group) {
        item.classList.add('revealed');
        item.firstElementChild.removeAttribute('aria-hidden');
      }
      if (amount.dataset.hint) amount.title = amount.dataset.hint;
    }
    const hide = () => { if (visibleBalance === amount) conceal(); };
    const triggers = [amount];
    if (total || crypto) {
      triggers.push((total || crypto).querySelector('small'));
      triggers.push(total ? $('.hero-main .section-title') : $('.bybit-mini .eyebrow'));
    }
    for (const trigger of triggers.filter(Boolean)) {
      trigger.addEventListener('pointerenter', e => { if (e.pointerType === 'mouse') reveal(); });
      trigger.addEventListener('pointerleave', hide);
    }
    amount.addEventListener('pointerdown', e => {
      if (e.pointerType === 'mouse') return;
      e.preventDefault();
      amount.setPointerCapture(e.pointerId);
      reveal();
    });
    amount.addEventListener('pointerup', e => { if (e.pointerType !== 'mouse') hide(); });
    amount.addEventListener('pointercancel', hide);
    amount.addEventListener('lostpointercapture', hide);
    amount.addEventListener('focus', () => { if (amount.matches(':focus-visible')) reveal(); });
    amount.addEventListener('blur', hide);
    amount.addEventListener('keydown', e => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); reveal(); }
    });
  }
  document.addEventListener('keydown', e => { if (e.key === 'Escape') conceal(); });
  document.addEventListener('visibilitychange', conceal);
  window.addEventListener('blur', conceal);
  window.addEventListener('pagehide', conceal);
  move('#market', '#index-spark', '#imoex-data', '#imoex-day-data', '#extra-curves-data', '#market-regime');
  all('#market button[data-years]').forEach(button => {
    const n = button.dataset.years;
    if (/^\d+$/.test(n)) button.textContent = n + (n === '5' ? ' л' : ' г');
    button.setAttribute('aria-label',button.textContent + ' · ' + button.title);
  });
  if (!$('#market').childElementCount) $('#market').hidden = true;
  if ($('#market-regime')) $('#market-regime').textContent = $('#market-regime').textContent.replace(/[🐻🐂]/gu, '').trim();
  if ($('#welcome')) {
    $('#equity').hidden = true;
    $('#metrics').hidden = !$('.bybit-mini');
    all('#metrics .mini-card:not(.bybit-mini)').forEach(card => card.hidden = true);
    if ($('#metrics').hidden) $('.summary-grid').hidden = true;
  }
  move('#today', '#portfolio-alerts', '#market-ideas', '#account-plan > .offer-warning', '#account-plan > .section-sub');
  move('#plan-slot', '#acc-mobile-bar', '.accounts-grid');
  move('#rail', '#target-portfolio', '#calendar');
  move('#follow-up', '#tax', '#trades', '#pick-mutes');
  $('#account-plan')?.remove();
  if (!$('.accounts-grid')) {
    $('#acc-mobile-bar')?.remove();
    $('#plan-slot').hidden = true;
  }
  if (!$('#today').childElementCount) $('#today').hidden = true;
  const tax = $('#tax');
  if (tax?.dataset.archived === 'true') {
    tax.hidden = true;
    const restore = make('button', 'Налоговый отчёт ' + tax.dataset.year);
    restore.type = 'button';
    restore.onclick = () => {
      $('#extras').hidePopover();
      tax.hidden = false;
      const toggle = $('#tax-toggle');
      if (toggle.getAttribute('aria-expanded') === 'false') toggle.click();
      toggle.focus({preventScroll:true});
      tax.scrollIntoView({block:'start'});
    };
    $('#extras').append(restore);
  }
  move('#dashboard', '#portfolio-block');
  if ($('#welcome')) $('#portfolio-block').hidden = true;
  else if ($('.alloc-legend')) {
    const distribution = make('details', '', 'distribution');
    distribution.append(make('summary','Суммы по классам активов'));
    $('#portfolio-block .table-wrap')?.before(distribution);
    move('.distribution', '.hero-upper > p', '.alloc-legend');
  }
  $('.topbar').remove();
  $('.overview').remove();
  $('.boards')?.remove();
  // Отчёт и доступный бюджет находятся у названия соответствующего счёта.
  all('.account-col').forEach(col => {
    const head = col.querySelector('h2');
    const isIis = col.dataset.accGroup === 'iis3';
    if (isIis) head.textContent = 'ИИС-3';
    head.prepend(make('span', isIis ? 'И' : 'Б', 'account-symbol'));
    const available = [...col.querySelectorAll('.section-sub')].find(p => p.textContent.trim().startsWith('Доступно ≈'));
    if (available) {
      head.append(make('span', available.textContent, 'available'));
      available.remove();
    }
    const groups = col.querySelectorAll('.account-group');
    groups.forEach((group,i) => {
      const title = group.querySelector('.account-group-title');
      if (group.querySelector('.bond-row,button') || group.querySelector('.count')) {
        title.prepend(make('span',i === 0 ? '↙' : '↗','direction'));
      } else {
        title.remove();
        if (i && !group.querySelector('.section-sub,details')) group.remove();
      }
    });
    if (groups[0]?.querySelector('.no-buy') && !col.querySelector('.bond-row,.account-group-title') &&
        (!groups[1]?.isConnected || groups[1].querySelector('.no-sale'))) {
      groups[0].querySelector('.no-buy').textContent = 'Покупок и продаж по плану нет.';
      groups[1]?.querySelector('.no-sale')?.remove();
    }
    if (groups[1] && !groups[1].textContent.trim()) groups[1].remove();
  });
  // Сводка и компактный календарь используют одно расписание, включая повторные запросы.
  const totals = $('#calendar .cal-total');
  if (totals) {
    $('#calendar .section-head')?.after(totals);
    if (totals.firstElementChild?.firstChild) totals.firstElementChild.firstChild.textContent = '';
  }
  $('#search-input')?.setAttribute('aria-keyshortcuts', '/');
  if ($('#search-input')) $('#search-input').title = 'Поиск по названию, тикеру или ISIN · клавиша /';
  all('.bond-cell[title]:not(:first-child)').forEach(cell => {
    if (!cell.title || cell.title.endsWith(' шт.')) return;
    const hint = make('button', 'i', 'hint');
    hint.type = 'button';
    hint.setAttribute('aria-label', 'Как рассчитано значение');
    hint.onclick = () => {
      const pop = $('#field-help');
      pop.querySelector('p').textContent = cell.title;
      pop.showModal();
    };
    cell.querySelector('i')?.append(hint);
  });

  const dialog = $('#ldv-editor');
  const field = dialog.querySelector('input');
  const error = dialog.querySelector('[role=alert]');
  window.editLdv = (btn, isin, name, currentDate) => {
    $('#ldv-name').textContent = name;
    field.value = currentDate;
    error.textContent = '';
    const reset = dialog.querySelector('.btn-quiet');
    reset.hidden = !currentDate;
    async function save(date) {
      const buttons = dialog.querySelectorAll('button');
      buttons.forEach(b => b.disabled = true);
      try {
        const res = await fetch('/api/ldv/' + encodeURIComponent(isin), {method:'POST',
          headers:{'Content-Type':'application/json','X-Requested-With':'XMLHttpRequest'},
          body:JSON.stringify({buy_date:date})});
        if (!res.ok) { error.textContent = await errorText(res, 'Не удалось сохранить дату'); return; }
        dialog.close();
        reloadWithContext(btn, 'Дата обновлена');
      } catch { error.textContent = 'Нет связи с сервером. Повторите ещё раз.'; }
      finally { buttons.forEach(b => b.disabled = false); }
    }
    reset.onclick = () => save('');
    dialog.querySelector('form').onsubmit = e => { e.preventDefault(); save(field.value); };
    dialog.showModal();
  };

  window.deskReady = saved => {
    const table = $('#portfolio-table');
    if (!table) return;
    const original = [...table.tBodies[0].rows];
    const headings = [...table.tHead.rows[0].cells];
    for (const row of original) if (row.dataset.type) {
      [...row.cells].forEach((cell, index) => { cell.dataset.caption = headings[index].textContent; });
    }
    const collator = new Intl.Collator('ru', {numeric:true});
    function sort(column, ascending) {
      const read = row => {
        if (column === 0) return row.dataset.name;
        const value = row.cells[column].textContent.trim();
        if (column === 1) return row.cells[column].hasAttribute('data-rank') ? Number(row.cells[column].dataset.rank) : null;
        const num = parseFloat(value.replace(/[\s▲▼]/g,'').replace('−','-').replace(',','.'));
        return Number.isFinite(num) ? num : null;
      };
      const compare = (a,b) => {
        const l = read(a), r = read(b);
        if (l === null || r === null) return Number(l === null) - Number(r === null);
        return (ascending ? 1 : -1) * (column === 0 ? collator.compare(l,r) : l-r);
      };
      const body = table.tBodies[0];
      if (table.classList.contains('is-flat')) {
        body.append(...original.filter(row => !row.dataset.type), ...original.filter(row => row.dataset.type).sort(compare));
      } else {
      let group = [];
      // Сортировка внутри счёта сохраняет принадлежность каждой позиции.
      for (const row of original) {
        if (row.dataset.type) group.push(row);
        else { body.append(...group.sort(compare),row); group = []; }
      }
      body.append(...group.sort(compare));
      }
      headings.forEach(h => h.removeAttribute('aria-sort'));
      headings[column].setAttribute('aria-sort', ascending ? 'ascending' : 'descending');
    }
    const refreshSort = () => {
      const col = headings.findIndex(head => head.hasAttribute('aria-sort'));
      if (col >= 0) sort(col, headings[col].getAttribute('aria-sort') === 'ascending');
    };
    $('#search-input').addEventListener('input',refreshSort);
    table.addEventListener('desk-filter',refreshSort);
    headings.forEach((head, i) => {
      const button = make('button',head.textContent,'sort-head');
      button.type = 'button';
      button.onclick = () => sort(i, head.getAttribute('aria-sort') === 'descending' || (!head.hasAttribute('aria-sort') && i < 2));
      head.replaceChildren(button);
    });
    if (!saved && location.hash === '#portfolio-block') setExpanded(true);
    document.addEventListener('keydown', e => {
      if (e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey || $('dialog[open]') ||
          e.target.matches('input, textarea, select, [contenteditable]') || $('#portfolio-block').hidden) return;
      if (e.key === '/' || e.code === 'Slash' && !e.shiftKey) {
        e.preventDefault();
        setExpanded(true);
        $('#search-input').focus();
      }
    });
  };
})();

document.querySelectorAll('.report-dialog').forEach(dialog => {
  dialog.addEventListener('close', () => { dialog.querySelector('.journal-text').scrollTop = 0; });
});
