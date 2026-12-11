(() => {
  const $ = (s) => document.querySelector(s);
  const state = { tab: 'fit', sector: '', jobs: [], sources: [], marks: load() };
  const DAY = 86400000;

  function load() { try { return JSON.parse(localStorage.getItem('radar-marks') || '{}'); } catch { return {}; } }
  function save() { try { localStorage.setItem('radar-marks', JSON.stringify(state.marks)); } catch {} }
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const fmt = (iso) => { if (!iso) return ''; const d = new Date(iso); return isNaN(d) ? iso : d.toLocaleDateString('tr-TR', { day: 'numeric', month: 'short', year: 'numeric' }); };
  const isNew = (j) => Date.now() - new Date(j.first_seen).getTime() < 3 * DAY;

  // GitHub düzenleme linkleri (site X.github.io/repo adresindeyse)
  function repoLinks() {
    const m = location.hostname.match(/^([^.]+)\.github\.io$/);
    const repo = location.pathname.split('/').filter(Boolean)[0];
    if (!m || !repo) return null;
    const base = `https://github.com/${m[1]}/${repo}`;
    return { sources: `${base}/edit/main/config/sources.txt`, filters: `${base}/edit/main/config/filters.json`, run: `${base}/actions/workflows/update.yml` };
  }

  async function init() {
    try {
      const [j, s] = await Promise.all([
        fetch('data/jobs.json', { cache: 'no-store' }).then((r) => r.json()),
        fetch('data/status.json', { cache: 'no-store' }).then((r) => r.json()).catch(() => ({ sources: [] })),
      ]);
      state.jobs = j.jobs || [];
      state.sources = s.sources || [];
      $('#updated').textContent = j.updated ? `Son güncelleme: ${new Date(j.updated).toLocaleString('tr-TR')}` : 'Henüz veri yok';
    } catch (e) {
      $('#updated').textContent = 'Veri henüz oluşmadı — ilk güncelleme çalışınca dolacak.';
    }
    const companies = [...new Set(state.jobs.map((x) => x.company))].sort((a, b) => a.localeCompare(b, 'tr'));
    $('#company').insertAdjacentHTML('beforeend', companies.map((c) => `<option>${esc(c)}</option>`).join(''));
    const roles = [...new Set(state.jobs.map((x) => x.role).filter(Boolean))].sort((a, b) => a.localeCompare(b, 'tr'));
    $('#role').insertAdjacentHTML('beforeend', roles.map((c) => `<option>${esc(c)}</option>`).join(''));
    const links = repoLinks();
    if (links) { $('#edit-sources').href = links.sources; $('#edit-filters').href = links.filters; $('#run-now').href = links.run; }
    else { ['#edit-sources', '#edit-filters', '#run-now'].forEach((id) => $(id).removeAttribute('href')); }
    bind();
    render();
  }

  function bind() {
    document.querySelectorAll('.tab').forEach((b) => b.addEventListener('click', () => {
      document.querySelectorAll('.tab').forEach((x) => x.classList.toggle('active', x === b));
      state.tab = b.dataset.tab;
      render();
    }));
    ['#q', '#company', '#role', '#sort', '#onlyNew', '#hideDone'].forEach((id) => $(id).addEventListener('input', render));
    $('#sectors').addEventListener('click', (e) => {
      const b = e.target.closest('[data-sector]');
      if (!b) return;
      state.sector = b.dataset.sector;
      render();
    });
    $('#list').addEventListener('click', (e) => {
      const b = e.target.closest('[data-mark]');
      if (!b) return;
      const id = b.dataset.id, kind = b.dataset.mark;
      const cur = state.marks[id] || {};
      cur[kind] = !cur[kind];
      state.marks[id] = cur;
      save();
      render();
    });
  }

  function filtered() {
    const q = $('#q').value.trim().toLocaleLowerCase('tr');
    const co = $('#company').value;
    const onlyNew = $('#onlyNew').checked;
    const hideDone = $('#hideDone').checked;
    let list = state.jobs.filter((j) => state.tab === 'all' || j.fit);
    if (state.sector) list = list.filter((j) => (j.sector || 'Diğer') === state.sector);
    const role = $('#role').value;
    if (role) list = list.filter((j) => j.role === role);
    if (co) list = list.filter((j) => j.company === co);
    if (onlyNew) list = list.filter(isNew);
    if (hideDone) list = list.filter((j) => !(state.marks[j.id] || {}).seen && !(state.marks[j.id] || {}).applied && !j.applied);
    if (q) list = list.filter((j) => [j.title, j.company, j.location, ...(j.req || []), ...(j.tags || []).map((t) => t.t)].join(' ').toLocaleLowerCase('tr').includes(q));
    const sort = $('#sort').value;
    list = [...list].sort((a, b) =>
      sort === 'cv' ? (b.cv || 0) - (a.cv || 0) || String(b.first_seen).localeCompare(String(a.first_seen))
      : sort === 'company' ? a.company.localeCompare(b.company, 'tr') || a.title.localeCompare(b.title, 'tr')
        : sort === 'posted' ? String(b.posted).localeCompare(String(a.posted))
          : String(b.first_seen).localeCompare(String(a.first_seen)));
    return list;
  }

  function card(j) {
    const m = Object.assign({}, state.marks[j.id] || {}); if (j.applied) m.applied = true;
    const tags = (j.tags || []).map((t) => `<span class="tag ${t.k}">${esc(t.t)}</span>`).join('');
    const req = (j.req || []).length ? `<details><summary>Şartlardan satırlar</summary><ul>${j.req.map((r) => `<li>${esc(r)}</li>`).join('')}</ul></details>` : '';
    return `<article class="card ${m.seen || m.applied ? 'done' : ''}">
      <h3><a href="${esc(j.url)}" target="_blank" rel="noopener">${esc(j.title)}</a>${isNew(j) ? '<span class="badge">YENİ</span>' : ''}</h3>
      <div class="meta">${esc(j.company)} · ${esc(j.location)}${j.posted ? ' · ' + esc(fmt(j.posted)) : ''}</div>
      <div class="meta" style="margin-top:4px">${j.sector ? `<span class="pill">${esc(j.sector)}</span>` : ''}${j.role ? `<span class="pill">${esc(j.role)}</span>` : ''}<span class="cvbar" title="CV'ndeki deneyim ve becerilerle örtüşme">CV uyumu <i><b style="width:${j.cv || 0}%"></b></i> %${j.cv || 0}</span></div>
      <div class="tags">${tags}</div>
      ${req}
      <div class="actions">
        <a class="btn" href="${esc(j.url)}" target="_blank" rel="noopener">İlana git</a>
        <button class="btn ghost ${m.seen ? 'on' : ''}" data-mark="seen" data-id="${esc(j.id)}">${m.seen ? 'Görüldü ✓' : 'Görüldü'}</button>
        <button class="btn ghost ${m.applied ? 'on' : ''}" data-mark="applied" data-id="${esc(j.id)}">${m.applied ? 'Başvurdum ✓' : 'Başvurdum'}</button>
      </div>
    </article>`;
  }

  function render() {
    $('#c-fit').textContent = state.jobs.filter((j) => j.fit).length;
    $('#c-all').textContent = state.jobs.length;
    $('#c-src').textContent = state.sources.length;
    const isSrc = state.tab === 'sources';
    $('#jobs-view').hidden = isSrc;
    $('#sources-view').hidden = !isSrc;
    if (isSrc) return renderSources();
    renderSectors();
    const list = filtered();
    $('#hint').textContent = state.tab === 'fit'
      ? `${list.length} ilan · İstanbul (Avrupa), deneyim ≤ 3 yıl, ek dil/PLC şartı yok, ofis ağırlıklı roller`
      : `${list.length} ilan · filtresiz tüm İstanbul/Türkiye ilanları`;
    $('#list').innerHTML = list.length ? list.map(card).join('') : '<p class="empty">Bu filtrelerle ilan yok.</p>';
  }

  function renderSectors() {
    const base = state.jobs.filter((j) => state.tab === 'all' || j.fit);
    const counts = {};
    base.forEach((j) => { const k = j.sector || 'Diğer'; counts[k] = (counts[k] || 0) + 1; });
    const order = ['Medikal Cihaz', 'İlaç & Klinik Araştırma', 'Teknoloji & IT', 'Enerji & Endüstri', 'Tüketim Ürünleri (FMCG)', 'Bankacılık & Finans', 'Lojistik', 'Oyun & Dijital', 'Diğer'];
    const names = Object.keys(counts).sort((a, b) => (order.indexOf(a) + 99 * (order.indexOf(a) < 0)) - (order.indexOf(b) + 99 * (order.indexOf(b) < 0)));
    const chip = (key, label, n) => `<button class="chip ${state.sector === key ? 'active' : ''}" data-sector="${esc(key)}">${esc(label)} <span class="count">${n}</span></button>`;
    $('#sectors').innerHTML = chip('', 'Tüm sektörler', base.length) + names.map((k) => chip(k, k, counts[k])).join('');
  }

  function renderSources() {
    const good = (s) => s.ok || s.kept;
    const rows = [...state.sources].sort((a, b) => (good(a) === good(b) ? b.count - a.count : good(a) ? -1 : 1));
    const bySector = {};
    rows.forEach((r) => { (bySector[r.sector || 'Diğer'] ||= []).push(r); });
    const one = (s) => `<div class="src ${s.ok ? '' : 'bad'}">
      <div><strong>${esc(s.name)}</strong> <span class="meta">· ${esc(s.kind)}</span>
        ${s.ok ? (s.via ? `<div class="meta">${esc(s.via)}</div>` : '') : s.kept
          ? `<div class="meta">Otomatik taramada erişilemedi; son tarayıcı taramasındaki ilanlar gösteriliyor.</div>`
          : `<div class="err">Hata: ${esc(s.error)} — linki kontrol et</div>`}</div>
      <span class="n">${s.ok || s.kept ? s.count + ' ilan' : 'çalışmadı'}</span></div>`;
    $('#sources').innerHTML = rows.length
      ? Object.entries(bySector).map(([sec, list]) => `<div class="src-sector">${esc(sec)}</div>` + list.map(one).join('')).join('')
      : '<p class="empty">Kaynak durumu ilk güncellemeden sonra görünecek.</p>';
  }

  init();
})();
