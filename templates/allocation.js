  // Стрелки доступны и для категорий с нулевой долей.
  function drawTargetDonut() {
    const svg = document.getElementById('target-donut');
    if (!svg) return;
    const card = JSON.parse(document.getElementById('target-card-data').textContent);
    const buckets = card.buckets || [];
    if (!buckets.length) return;
    const box = svg.closest('#target-portfolio');
    const info = box.querySelector('.ring-focus');
    const detail = box.querySelector('.ring-detail');
    const largest = buckets.reduce((best,b,i) =>
      Math.abs(b.gap_pp || 0) > Math.abs(buckets[best]?.gap_pp || 0) ? i : best, -1);
    const series = [...buckets];
    if (card.crypto_core) series.push({...card.crypto_core, name:'Bybit · отдельно', separate:true});
    const fmt = n => n == null ? '—' : Number(n).toLocaleString('ru-RU', {maximumFractionDigits:1});
    const palette = [
      ['#31cfbd','#007f77'], ['#77bfff','#3364ce'], ['#657ad8','#343477'],
      ['#ad9bf9','#7453be'], ['#9fdc7c','#2e965c'], ['#ffb571','#dc633b'], ['#ffe483','#c89515']
    ];
    const node = (tag, attrs, parent=svg) => {
      const el = document.createElementNS(svg.namespaceURI,tag);
      for (const [k,v] of Object.entries(attrs)) el.setAttribute(k,v);
      parent.append(el);
      return el;
    };
    const defs = node('defs',{});
    const paths = [];
    let pinned = -1;
    function select(i) {
      const index = i < 0 ? largest : i;
      const b = series[index];
      const line = (parent, tag, text) => {
        const el = document.createElement(tag);
        el.textContent = text;
        parent.append(el);
      };
      info.replaceChildren();
      detail.replaceChildren();
      const fact = b?.fact == null ? '—' : (b.is_estimate ? '≈' : '') + fmt(b.fact) + '%';
      line(info,'b',i < 0 ? fmt(card.imbalance_pp) : fact);
      line(info,'small',i < 0 ? 'п.п. всего' : 'в портфеле');
      info.setAttribute('aria-description', (i < 0 ? 'Общее отклонение' : b.name) + '. Следующая категория');
      if (b) {
        const target = (b.target_text || fmt(b.target) + '%').replace(' (bear)','');
        detail.style.setProperty('--swatch', b.separate ? 'var(--muted)' : palette[index%palette.length][0]);
        line(detail,'small',i < 0 ? 'Макс. отклонение' : 'Доля портфеля');
        line(detail,'strong',b.name);
        if (!b.separate) {
          const gap = b.gap_pp || 0;
          line(detail,'b',(gap < 0 ? '−' : gap > 0 ? '+' : '') + fmt(Math.abs(gap)) + ' п.п.');
        }
        line(detail,'span',fact + ' · цель ' + target);
        if (b.separate && b.is_estimate) line(detail,'small','Данные неполные');
      } else {
        line(detail,'strong','Все доли в пределах целей');
      }
      for (const el of paths) {
        el.classList.toggle('muted-arc', i >= 0 && !b.separate && Number(el.dataset.index) !== i);
        el.classList.toggle('active-arc',Number(el.dataset.index) === i);
        el.classList.toggle('leading-arc',i < 0 && Number(el.dataset.index) === largest);
      }
    }
    function pin(i) { pinned = i; select(i); }
    function step(n) {
      const count = series.length + 1; // включая общий итог
      pin((pinned + 1 + n + count) % count - 1);
    }
    info.addEventListener('click', () => step(1));
    box.addEventListener('keydown', e => {
      if (!e.target.closest('.target-donut-wrap')) return;
      if (e.key === 'Escape') pin(-1);
      if (['ArrowLeft','ArrowRight'].includes(e.key)) { e.preventDefault(); step(e.key === 'ArrowLeft' ? -1 : 1); }
    });
    const layers = [['fact',97,23],['target',77,9]];
    const xy = (r,a) => [120+r*Math.sin(a),120-r*Math.cos(a)].join(' ');
    for (let i=0; i<100; i++) {
      const angle = i*Math.PI/50;
      node('path',{d:'M '+xy(i%5 ? 115 : 113,angle)+' L '+xy(117,angle),
        stroke:'var(--muted)', 'stroke-width':i%5 ? .55 : 1, opacity:i%5 ? .24 : .54});
    }
    buckets.forEach((b,i) => {
      const colors = palette[i%palette.length];
      const g = node('linearGradient',{id:'share-'+i,gradientUnits:'userSpaceOnUse',x1:35,x2:205,y1:15,y2:210},defs);
      node('stop',{offset:'0%', 'stop-color':colors[0]},g);
      node('stop',{offset:'100%', 'stop-color':colors[1]},g);
    });
    for (const [key,r,w] of layers) {
      const vals = buckets.map(b => Math.max(0,Number(b[key]) || 0));
      const total = vals.reduce((a,b) => a+b,0);
      node('circle',{cx:120,cy:120,r,fill:'none',stroke:'var(--surface-2)','stroke-width':w});
      if (!total) continue;
      let a = 0;
      vals.forEach((v,i) => {
        if (!v) return;
        const span = 2*Math.PI*v/total, gap = Math.min(0.023,span*.14);
        const start = a+gap, end = a+span-gap;
        a += span;
        const path = node('path',{
          d:'M '+xy(r,start)+' A '+r+' '+r+' 0 '+(end-start>Math.PI?1:0)+' 1 '+xy(r,end),
          stroke:'url(#share-'+i+')', 'stroke-width':w, fill:'none', 'data-index':i,
          pathLength:1, class:'share-arc '+key
        });
        paths.push(path);
        path.addEventListener('pointerenter',e => { if (e.pointerType === 'mouse') select(i); });
        path.addEventListener('pointerleave',e => { if (e.pointerType === 'mouse') select(pinned); });
        path.onclick = () => pin(pinned === i ? -1 : i);
      });
    }
    svg.onclick = e => { if (!e.target.dataset.index) pin(-1); };
    select(-1);
  }
