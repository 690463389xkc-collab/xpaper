'use strict';

const $ = (selector, root = document) => root.querySelector(selector);
const esc = (text) => String(text ?? '').replace(/[&<>"']/g, (ch) => (
  { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));

const state = {
  papers: [], byId: new Map(), categories: [], settings: { roots: [], online: true, theme: 'light' }, scan: {},
  update: {}, version: '',
  view: 'all', query: '', sort: 'added',
  selected: new Set(), anchor: null, editing: null, shown: [], rev: -1, popover: null,
};
const native = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.xpaper;

// ── theme ───────────────────────────────────────────────────────────────────

// [value, name, page colour, accent] — colours repeat style.css, for the swatches in 设置.
const THEMES = [
  ['light', '浅色', '#ffffff', '#1f5fd0'], ['sepia', '护眼米色', '#f5efe1', '#9a5b1e'],
  ['dark', '深色', '#1e1e1e', '#6ea2ff'], ['navy', '深蓝', '#121c28', '#6db3ff'],
  ['forest', '墨绿', '#13201a', '#66cc99'], ['system', '跟随系统', 'linear-gradient(135deg, #ffffff 50%, #1e1e1e 50%)', '#1f5fd0'],
];
const DARK_THEMES = ['dark', 'navy', 'forest'];
const darkQuery = matchMedia('(prefers-color-scheme: dark)');
let nativeTheme = null;

function applyTheme() {
  let choice = state.settings.theme || 'light';
  if (!THEMES.some(([value]) => value === choice)) choice = 'light';
  document.documentElement.dataset.theme = choice === 'system' ? (darkQuery.matches ? 'dark' : 'light') : choice;
  try { localStorage.setItem('xpaper-theme', choice); } catch (error) { /* only speeds up the next start */ }
  if (!native) return;
  // The window's title bar and the reader tabs follow: appearance plus the page colour.
  const look = choice === 'system' ? 'system' : (DARK_THEMES.includes(choice) ? 'dark' : 'light');
  const background = getComputedStyle(document.body).backgroundColor;
  if (nativeTheme !== choice + look + background) {
    nativeTheme = choice + look + background;
    native.postMessage({ action: 'theme', theme: look, choice, background });   // choice: for 页面颜色 → 跟随主题
  }
}
darkQuery.addEventListener('change', applyTheme);

// ── server ──────────────────────────────────────────────────────────────────

async function api(method, path, body) {
  const reply = await fetch(path, {
    method,
    headers: body ? { 'Content-Type': 'application/json' } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await reply.json().catch(() => ({}));
  if (!reply.ok) throw new Error(data.error || '操作没有成功');
  return data;
}

async function act(method, path, body) {
  try {
    const data = await api(method, path, body);
    await load();
    return data;
  } catch (error) {
    toast(error.message);
    return null;
  }
}

let toastTimer = null;
function toast(message, duration = 3200) {
  const box = $('#toast');
  box.textContent = message;
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { box.hidden = true; }, duration);
}

async function load() {
  const data = await api('GET', '/api/library');
  Object.assign(state, { papers: data.papers, categories: data.categories, settings: data.settings, scan: data.scan,
    rev: data.rev, update: data.update || {}, version: data.version || '' });
  state.byId = new Map(data.papers.map((paper) => [paper.id, paper]));
  for (const paper of data.papers) {
    paper.hay = [paper.title, paper.authors.join(' '), paper.journal, paper.year || '', paper.doi, paper.abstract,
      paper.note, paper.categories.join(' '), paper.files.map((file) => file.path).join(' ')].join(' ').toLowerCase();
  }
  for (const id of [...state.selected]) if (!state.byId.has(id)) state.selected.delete(id);
  if (state.view.startsWith('cat:') && !state.categories.some((c) => c.name === state.view.slice(4))) state.view = 'all';
  applyTheme();
  render();
  noticeNew();
  tellUpdate();
}

// ── new papers notice ───────────────────────────────────────────────────────
// Entries this page has not seen before (found by a scan, or added by Claude) are listed
// bottom right until the user opens or dismisses them. Kept across restarts.

const NOTICE_ROWS = 5;
let knownIds = null;   // ids of every entry seen so far, literature and other PDFs alike
let freshIds = [];     // new literature not yet opened or dismissed

function recall(key) {
  try { return JSON.parse(localStorage.getItem(key)); } catch (error) { return null; }
}
function keep(key, value) {
  try { localStorage.setItem(key, JSON.stringify(value)); } catch (error) { /* then only this session remembers */ }
}

function noticeNew() {
  const ids = state.papers.map((paper) => paper.id);
  if (knownIds === null) {
    knownIds = new Set(recall('xpaper-known') || []);
    freshIds = recall('xpaper-new') || [];
    // First start, or a rebuilt library with all-new ids: nothing counts as new.
    if (!ids.some((id) => knownIds.has(id))) knownIds = new Set(ids);
  }
  for (const paper of state.papers) {
    if (!knownIds.has(paper.id) && paper.kind === 'paper') freshIds.push(paper.id);
  }
  knownIds = new Set(ids);
  setFresh(freshIds);
  keep('xpaper-known', ids);
}

function setFresh(ids) {
  freshIds = [...new Set(ids)].filter((id) => state.byId.has(id) && state.byId.get(id).kind === 'paper');
  keep('xpaper-new', freshIds);
  renderNotice();
}

function renderNotice() {
  const box = $('#notice');
  const papers = freshIds.map((id) => state.byId.get(id));
  const room = () => document.body.style.setProperty('--notice-space', box.hidden ? '0px' : `${box.offsetHeight + 16}px`);
  if (!papers.length) {
    box.hidden = true;
    room();   // the detail pane can scroll clear of the box
    return;
  }
  const meta = (paper) => [paper.files[0] && paper.files[0].place, paper.journal, paper.year].filter(Boolean).join(' · ');
  box.innerHTML = `<div class="head"><span>新收录 ${papers.length} 篇文献</span><button data-notice="close" title="知道了">×</button></div>
    ${papers.slice(0, NOTICE_ROWS).map((paper) => `<a data-notice-id="${paper.id}" title="查看这篇">
      <span class="t">${esc(paper.title)}</span><span class="m">${esc(meta(paper))}</span></a>`).join('')}
    ${papers.length > NOTICE_ROWS ? `<div class="more">还有 ${papers.length - NOTICE_ROWS} 篇</div>` : ''}`;
  box.hidden = false;
  room();
}

function showPaper(id) {
  const paper = state.byId.get(id);
  if (!paper) return;
  if (!state.shown.some((item) => item.id === id)) {   // not in the current list: show everything
    state.view = 'all';
    state.query = '';
    $('#search').value = '';
    render();
  }
  select(id);
  const row = $(`#list li[data-id="${id}"]`);
  if (row) row.scrollIntoView({ block: 'nearest' });
}

$('#notice').addEventListener('click', (event) => {
  if (event.target.closest('[data-notice="close"]')) return setFresh([]);
  const row = event.target.closest('[data-notice-id]');
  if (!row) return;
  showPaper(row.dataset.noticeId);
  setFresh(freshIds.filter((id) => id !== row.dataset.noticeId));
});

function listen() {
  const source = new EventSource('/api/events');
  source.onmessage = (event) => {
    const data = JSON.parse(event.data);
    state.scan = data.scan;
    renderScan();
    if (data.update && data.update.checked !== state.update.checked) {
      state.update = data.update;
      renderSide();
      tellUpdate();
    }
    if (data.rev !== state.rev) load().catch(() => {});
  };
}

// ── what is shown ───────────────────────────────────────────────────────────

const isRecent = (paper) => Date.parse(paper.added_at) > Date.now() - 30 * 864e5;
const selection = () => [...state.selected].filter((id) => state.byId.has(id));

function inView(paper) {
  const view = state.view;
  if (view === 'other') return paper.kind === 'other';
  if (paper.kind !== 'paper') return false;
  if (view === 'uncat') return paper.categories.length === 0;
  if (view === 'starred') return paper.starred;
  if (view === 'recent') return isRecent(paper);
  if (view.startsWith('cat:')) return paper.categories.includes(view.slice(4));
  if (view.startsWith('place:')) return paper.files.some((file) => file.place === view.slice(6));
  return true;
}

function visible() {
  const words = state.query.toLowerCase().split(/\s+/).filter(Boolean);
  const rows = state.papers.filter((paper) => inView(paper) && words.every((word) => paper.hay.includes(word)));
  if (state.sort === 'year') rows.sort((a, b) => (b.year || 0) - (a.year || 0) || a.title.localeCompare(b.title));
  else if (state.sort === 'title') rows.sort((a, b) => a.title.localeCompare(b.title, 'zh'));
  else rows.sort((a, b) => (a.added_at < b.added_at ? 1 : a.added_at > b.added_at ? -1 : 0));
  return rows;
}

function render() {
  renderSide();
  renderList();
  renderDetail();
  renderScan();
  if (state.popover) state.popover();
}

function renderSide() {
  const papers = state.papers.filter((paper) => paper.kind === 'paper');
  const link = (view, name, count, extra = '') =>
    `<a data-view="${esc(view)}" class="${state.view === view ? 'on' : ''}" title="${esc(name)}"><span class="name">${esc(name)}</span>${extra}<span class="n">${count}</span></a>`;

  $('#views').innerHTML = link('all', '全部文献', papers.length)
    + link('starred', '星标', papers.filter((paper) => paper.starred).length)
    + link('uncat', '未分类', papers.filter((paper) => !paper.categories.length).length)
    + link('recent', '最近 30 天', papers.filter(isRecent).length);

  if (!$('#cats input')) {
    $('#cats').innerHTML = state.categories.length
      ? state.categories.map((c) => link('cat:' + c.name, c.name, c.count,
        `<button class="more" data-menu="${esc(c.name)}" title="重命名或删除">⋯</button>`)).join('')
      : '<div class="side-empty">点 ＋ 新建，或把文献拖到分类上</div>';
  }

  const places = new Map();
  for (const paper of papers) {
    for (const place of new Set(paper.files.map((file) => file.place))) places.set(place, (places.get(place) || 0) + 1);
  }
  $('#places').innerHTML = [...places].sort((a, b) => b[1] - a[1])
    .map(([place, count]) => link('place:' + place, place, count)).join('');

  $('#extra').innerHTML = link('other', '其他 PDF', state.papers.length - papers.length)
    + '<a id="open-settings"><span class="name">设置</span></a>'
    + (state.update.newer ? `<a id="open-update" class="update"><span class="name">有新版本 ${esc(state.update.latest)}</span></a>` : '');
}

function rowHtml(paper) {
  const on = state.selected.has(paper.id) ? ' class="on"' : '';
  if (paper.kind === 'other') {
    const where = paper.files[0] ? paper.files[0].folder : '文件已不在磁盘上';
    return `<li data-id="${paper.id}"${on}><div class="t">${esc(paper.title)}</div><div class="m">${esc(where)}</div></li>`;
  }
  const who = paper.authors.length > 1 ? paper.authors[0] + ' 等' : (paper.authors[0] || '');
  let meta = [who, paper.journal, paper.year].filter(Boolean).join(' · ');
  if (!meta) meta = paper.files[0] ? paper.files[0].name : '文件已不在磁盘上';
  if (paper.files.length && paper.files.every((file) => file.role === 'si')) meta += ' · 仅附件';
  const cats = paper.categories.length ? `<div class="c">${esc(paper.categories.join(' · '))}</div>` : '';
  const star = `<button class="star${paper.starred ? ' on' : ''}" data-star="${paper.id}" title="${paper.starred ? '取消星标' : '加星标'}">${paper.starred ? '★' : '☆'}</button>`;
  return `<li data-id="${paper.id}"${on} draggable="true"><div class="head"><div class="t">${esc(paper.title)}</div>${star}</div><div class="m">${esc(meta)}</div>${cats}</li>`;
}

function renderList() {
  const list = $('#list');
  const top = list.scrollTop;
  state.shown = visible();
  const unit = state.view === 'other' ? '个文件' : '篇';
  $('#count').textContent = `${state.shown.length} ${unit}`;
  if (state.shown.length) {
    list.innerHTML = state.shown.map(rowHtml).join('');
  } else {
    const busy = state.scan.phase && state.scan.phase !== 'idle' && !state.papers.length;
    list.innerHTML = `<li class="empty">${busy ? '正在读取这台电脑上的 PDF…' : (state.query ? '没有匹配的文献' : '这里还没有文献')}</li>`;
  }
  list.scrollTop = top;
}

let fullRunning = null;   // was a full scan running at the last status update?

function renderScan() {
  const scan = state.scan || {};
  let text = '';
  if (scan.phase === 'full-walk') text = `全盘扫描：已查看 ${scan.total} 个文件夹，找到 ${scan.done} 个 PDF`;
  else if (scan.phase === 'walk') text = '正在查找 PDF…';
  else if (scan.phase === 'read') text = `正在读取 ${scan.done}/${scan.total}`;
  else if (scan.phase === 'lookup') text = '正在联网补全信息…';
  else if (scan.error) text = '扫描出错：' + scan.error;
  else if (scan.blocked && scan.blocked.length) text = '无法读取 ' + scan.blocked.join('、') + '（需在系统设置里允许访问）';
  if (scan.full && scan.phase !== 'full-walk' && text) text = '全盘扫描：' + text;
  $('#scan-status').innerHTML = esc(text) + (scan.full ? ' <button class="plain" id="full-stop">停止</button>' : '');
  if (fullRunning && !scan.full && scan.last_full) toast(fullSummary(scan.last_full), 9000);
  fullRunning = Boolean(scan.full);
}

function fullSummary(stats) {
  let text = stats.stopped ? '全盘扫描已停止' : '全盘扫描完成';
  text += stats.added ? `：新加入 ${stats.added} 个 PDF，其中文献 ${stats.papers} 篇` : '：没有发现新的 PDF';
  if (stats.cloud) text += `；${stats.cloud} 个 iCloud 文件没有下载到这台 Mac，已跳过`;
  if (stats.blocked && stats.blocked.length) text += `；无法读取 ${stats.blocked.join('、')}`;
  return text;
}

// ── detail ──────────────────────────────────────────────────────────────────

function filesHtml(paper) {
  if (!paper.files.length) return '<p class="muted">PDF 已不在磁盘上</p>';
  return paper.files.map((file, index) => `
    <div class="file">
      <div class="fname">${esc(file.name)}${file.role === 'si' ? '<span class="tag">附件</span>' : ''}${file.pages ? `<span class="tag">${file.pages} 页</span>` : ''}</div>
      <div class="fpath">${esc(file.folder)}</div>
      ${file.offline ? '<div class="muted">所在的硬盘没有连接</div>' : file.missing ? '<div class="muted">文件已不在这个位置</div>' : `<div class="acts">
        <button class="primary" data-act="read" data-i="${index}">阅读</button>
        <button data-act="open" data-i="${index}">用默认应用打开</button>
        <button data-act="reveal" data-i="${index}">在 Finder 中显示</button></div>`}
    </div>`).join('');
}

function renderDetail(force) {
  const box = $('#detail');
  const active = document.activeElement;
  if (!force && box.contains(active) && /^(INPUT|TEXTAREA)$/.test(active.tagName)) return;  // do not disturb typing
  const ids = selection();
  if (!ids.length) {
    box.innerHTML = '<div class="none">选一篇文献查看详情</div>';
    return;
  }
  const other = state.view === 'other';
  if (ids.length > 1) {
    box.innerHTML = `<h1>已选 ${ids.length} ${other ? '个文件' : '篇'}</h1>
      ${other ? '' : '<div class="chips"><button data-act="cats">＋ 分类</button><button data-act="star" data-on="1">★ 加星标</button><button data-act="star" data-on="0">取消星标</button></div>'}
      <div class="actions"><button data-act="${other ? 'unhide' : 'hide'}">${other ? '移入文献列表' : '移出文献列表'}</button></div>`;
    return;
  }
  const paper = state.byId.get(ids[0]);
  if (state.editing === paper.id) return renderForm(paper);
  if (paper.kind === 'other') {
    box.innerHTML = `<h1>${esc(paper.title)}</h1><h2>文件</h2>${filesHtml(paper)}
      <div class="actions"><button data-act="unhide">移入文献列表</button>${paper.files.some((f) => !f.missing) ? '' : '<button data-act="delete">从列表删除</button>'}</div>`;
    return;
  }
  const authors = paper.authors.length > 12
    ? paper.authors.slice(0, 12).join(', ') + ` 等 ${paper.authors.length} 人` : paper.authors.join(', ');
  const source = [esc(paper.journal), paper.year, paper.doi ? `<a data-act="doi">${esc(paper.doi)}</a>` : '']
    .filter(Boolean).join(' · ');
  const chips = paper.categories.map((name) =>
    `<span class="chip">${esc(name)}<button data-act="uncat" data-name="${esc(name)}" title="移出这个分类">×</button></span>`).join('');
  const gone = !paper.files.some((file) => !file.missing);
  box.innerHTML = `
    <div class="title-row"><h1>${esc(paper.title)}</h1>
      <button class="star big${paper.starred ? ' on' : ''}" data-act="star" data-on="${paper.starred ? 0 : 1}" title="${paper.starred ? '取消星标（S）' : '加星标（S）'}">${paper.starred ? '★' : '☆'}</button></div>
    ${authors ? `<p class="authors">${esc(authors)}</p>` : ''}
    ${source ? `<p class="source">${source}</p>` : ''}
    <div class="chips">${chips}<button data-act="cats">＋ 分类</button></div>
    <h2>摘要</h2>
    <p class="abstract">${paper.abstract ? esc(paper.abstract) : '<span class="muted">暂无摘要</span>'}</p>
    <h2>文件</h2>${filesHtml(paper)}
    <h2>备注</h2>
    <textarea id="note" rows="3" placeholder="写点备注…">${esc(paper.note)}</textarea>
    <div class="actions">
      <button data-act="edit">编辑信息</button>
      <button data-act="fetch" title="${paper.doi ? '按 DOI 重新获取标题、作者和摘要' : '按标题到 Crossref 查找这篇文献'}">${paper.doi ? '联网更新信息' : '按标题联网查找'}</button>
      <button data-act="hide" title="不删除文件，只是不再当作文献显示">移出文献列表</button>
      ${gone ? '<button data-act="delete">从列表删除</button>' : ''}
    </div>`;
}

function renderForm(paper) {
  $('#detail').innerHTML = `
    <div class="form">
      <label>标题</label><textarea id="f-title" rows="3">${esc(paper.title)}</textarea>
      <label>作者（用分号隔开）</label><textarea id="f-authors" rows="2">${esc(paper.authors.join('; '))}</textarea>
      <div class="row">
        <div><label>期刊</label><input type="text" id="f-journal" value="${esc(paper.journal)}"></div>
        <div style="flex: 0 0 90px"><label>年份</label><input type="text" id="f-year" value="${esc(paper.year || '')}"></div>
      </div>
      <label>DOI</label><input type="text" id="f-doi" value="${esc(paper.doi)}">
      <label>摘要</label><textarea id="f-abstract" rows="12">${esc(paper.abstract)}</textarea>
      <div class="actions"><button class="primary" data-act="save">保存</button><button data-act="cancel">取消</button></div>
    </div>`;
}

async function saveForm(paper) {
  const now = {
    title: $('#f-title').value.trim(),
    authors: $('#f-authors').value.split(/[;；\n]/).map((name) => name.trim()).filter(Boolean),
    journal: $('#f-journal').value.trim(),
    year: $('#f-year').value.trim(),
    doi: $('#f-doi').value.trim(),
    abstract: $('#f-abstract').value.trim(),
  };
  const changes = {};
  if (now.title !== paper.title) changes.title = now.title;
  if (now.authors.join(';') !== paper.authors.join(';')) changes.authors = now.authors;
  if (now.journal !== paper.journal) changes.journal = now.journal;
  if (now.year !== String(paper.year || '')) changes.year = now.year;
  if (now.doi !== paper.doi) changes.doi = now.doi;
  if (now.abstract !== paper.abstract) changes.abstract = now.abstract;
  state.editing = null;
  if (Object.keys(changes).length) {
    if (!(await act('PATCH', '/api/papers/' + paper.id, changes))) state.editing = paper.id;
  }
  renderDetail(true);
}

async function detailAction(button) {
  const ids = selection();
  const paper = state.byId.get(ids[0]);
  const what = button.dataset.act;
  if (what === 'read') {
    readFile(paper, Number(button.dataset.i));
  } else if (what === 'star') {
    setStar(ids, button.dataset.on === '1');
  } else if (what === 'open' || what === 'reveal') {
    const file = paper.files[Number(button.dataset.i)];
    try { await api('POST', '/api/open', { path: file.path, reveal: what === 'reveal' }); } catch (error) { toast(error.message); }
  } else if (what === 'doi') {
    api('POST', '/api/open-doi', { id: paper.id }).catch((error) => toast(error.message));
  } else if (what === 'cats') {
    openCategoryPicker(button);
  } else if (what === 'uncat') {
    act('POST', '/api/categorize', { ids, remove: [button.dataset.name] });
  } else if (what === 'edit') {
    state.editing = paper.id;
    renderDetail(true);
  } else if (what === 'cancel') {
    state.editing = null;
    renderDetail(true);
  } else if (what === 'save') {
    saveForm(paper);
  } else if (what === 'fetch') {
    button.disabled = true;
    button.textContent = '正在查找…';
    const done = await act('POST', `/api/papers/${paper.id}/fetch`, paper.doi ? {} : { by_title: true });
    if (done) {
      state.selected = new Set([done.paper.id]);   // the entry may have merged into an existing one
      toast('已更新');
    }
    render();
    renderDetail(true);
  } else if (what === 'hide' || what === 'unhide') {
    state.selected.clear();
    await act('POST', '/api/kind', { ids, kind: what === 'hide' ? 'other' : 'paper' });
    toast(what === 'hide' ? '已移到“其他 PDF”，文件没有变动' : '已移入文献列表');
  } else if (what === 'delete') {
    state.selected.clear();
    act('DELETE', '/api/papers/' + paper.id, {});
  }
}

// ── selection ───────────────────────────────────────────────────────────────

function select(id, event) {
  const order = state.shown.map((paper) => paper.id);
  if (event && event.shiftKey && state.anchor && order.includes(state.anchor)) {
    const [from, to] = [order.indexOf(state.anchor), order.indexOf(id)].sort((a, b) => a - b);
    state.selected = new Set(order.slice(from, to + 1));
  } else if (event && (event.metaKey || event.ctrlKey)) {
    if (state.selected.has(id)) state.selected.delete(id); else state.selected.add(id);
    state.anchor = id;
  } else {
    state.selected = new Set([id]);
    state.anchor = id;
  }
  state.editing = null;
  for (const row of $('#list').children) row.classList.toggle('on', state.selected.has(row.dataset.id));
  renderDetail(true);
}

function step(delta) {
  const order = state.shown.map((paper) => paper.id);
  if (!order.length) return;
  const at = order.indexOf(state.anchor);
  const next = order[Math.min(order.length - 1, Math.max(0, at < 0 ? 0 : at + delta))];
  select(next);
  const row = $(`#list li[data-id="${next}"]`);
  if (row) row.scrollIntoView({ block: 'nearest' });
}

function openFirst(id) {   // double-click and Enter read the PDF inside XPaper
  const paper = state.byId.get(id);
  const index = paper ? paper.files.findIndex((item) => !item.missing && !item.offline) : -1;
  if (index >= 0) readFile(paper, index);
}

function readFile(paper, index) {
  const file = paper.files[index];
  if (native) native.postMessage({ action: 'read', path: file.path, title: paper.title, id: paper.id });
  else window.open(`/api/pdf/${paper.id}/${index}`, '_blank');   // in a browser: its own PDF viewer
}

function stopFull() {
  api('POST', '/api/fullscan/stop', {}).then(() => toast('正在停止全盘扫描…')).catch((error) => toast(error.message));
}

function setStar(ids, on) {
  return act('POST', '/api/star', { ids, starred: on });
}

// ── popovers and dialogs ────────────────────────────────────────────────────

function showPopover(anchor, html) {
  const box = $('#popover');
  box.innerHTML = html;
  box.hidden = false;
  const rect = anchor.getBoundingClientRect();
  box.style.left = Math.max(8, Math.min(rect.left, window.innerWidth - box.offsetWidth - 8)) + 'px';
  box.style.top = Math.max(8, Math.min(rect.bottom + 4, window.innerHeight - box.offsetHeight - 8)) + 'px';
}

function closePopover() {
  $('#popover').hidden = true;
  state.popover = null;
}

function openCategoryPicker(anchor) {
  const draw = () => {
    const papers = selection().map((id) => state.byId.get(id));
    if (!document.body.contains(anchor)) anchor = $('#detail [data-act="cats"]');   // the pane was redrawn
    if (!papers.length || !anchor) return closePopover();
    const typing = document.activeElement === $('#popover input');
    const rows = state.categories.map((c) => {
      const have = papers.filter((paper) => paper.categories.includes(c.name)).length;
      const mark = have === papers.length ? '✓' : (have ? '–' : '');
      return `<a data-cat="${esc(c.name)}" data-have="${have === papers.length ? 1 : 0}"><span class="mark">${mark}</span><span>${esc(c.name)}</span></a>`;
    }).join('');
    const typed = $('#popover input') ? $('#popover input').value : '';
    showPopover(anchor, `${rows}${rows ? '<div class="sep"></div>' : ''}<input type="text" placeholder="新建分类，回车确认" maxlength="60">`);
    const input = $('#popover input');
    input.value = typed;
    if (typing) input.focus();
    input.onkeydown = async (event) => {
      if (event.key !== 'Enter' || event.isComposing || !input.value.trim()) return;
      const name = input.value.trim();
      input.value = '';
      await act('POST', '/api/categorize', { ids: selection(), add: [name], create: true });
    };
    for (const row of $('#popover').querySelectorAll('a')) {
      row.onclick = () => act('POST', '/api/categorize',
        row.dataset.have === '1' ? { ids: selection(), remove: [row.dataset.cat] } : { ids: selection(), add: [row.dataset.cat] });
    }
  };
  state.popover = draw;
  draw();
  $('#popover input').focus();
}

function openCategoryMenu(anchor, name) {
  state.popover = null;
  showPopover(anchor, '<a data-do="rename"><span>重命名</span></a><a data-do="delete"><span>删除分类</span></a>');
  $('#popover [data-do="rename"]').onclick = () => {
    closePopover();
    const row = anchor.closest('a');
    row.innerHTML = `<input type="text" maxlength="60" value="${esc(name)}">`;
    const input = $('input', row);
    input.focus();
    input.select();
    let done = false;
    const finish = async (save) => {
      if (done) return;
      done = true;
      const next = input.value.trim();
      input.remove();
      if (save && next && next !== name) {
        if (state.view === 'cat:' + name) state.view = 'cat:' + next;
        await act('POST', '/api/categories/rename', { name, new_name: next });
      }
      render();
    };
    input.onkeydown = (event) => {
      if (event.isComposing) return;
      if (event.key === 'Enter') finish(true);
      if (event.key === 'Escape') finish(false);
    };
    input.onblur = () => finish(true);
    input.onclick = (event) => event.stopPropagation();
  };
  $('#popover [data-do="delete"]').onclick = async () => {
    closePopover();
    if (await ask(`删除分类“${name}”？`, '分类里的文献和 PDF 都不受影响。', '删除')) {
      act('POST', '/api/categories/delete', { name });
    }
  };
}

function newCategory() {
  const nav = $('#cats');
  if ($('input', nav)) return $('input', nav).focus();
  if (!state.categories.length) nav.innerHTML = '';
  nav.insertAdjacentHTML('afterbegin', '<a><input type="text" maxlength="60" placeholder="分类名，回车确认"></a>');
  const input = $('input', nav);
  input.focus();
  let done = false;
  const finish = async (save) => {
    if (done) return;
    done = true;
    const name = input.value.trim();
    input.closest('a').remove();
    if (save && name) await act('POST', '/api/categories', { name });
    else renderSide();
  };
  input.onkeydown = (event) => {
    if (event.isComposing) return;
    if (event.key === 'Enter') finish(true);
    if (event.key === 'Escape') finish(false);
  };
  input.onblur = () => finish(true);
}

function ask(title, text, okLabel) {
  return new Promise((resolve) => {
    $('#modal-box').innerHTML = `<h3>${esc(title)}</h3><p>${esc(text)}</p>
      <div class="buttons"><button data-no>取消</button><button class="primary" data-yes>${esc(okLabel)}</button></div>`;
    $('#modal').hidden = false;
    const close = (answer) => { $('#modal').hidden = true; resolve(answer); };
    $('#modal-box [data-no]').onclick = () => close(false);
    $('#modal-box [data-yes]').onclick = () => close(true);
  });
}

function openSettings() {
  const draw = () => {
    const blocked = (state.scan.blocked || []);
    $('#modal-box').innerHTML = `
      <h3>设置</h3>
      <p>在这些文件夹（含子文件夹）里查找 PDF。XPaper 只读取文件，不移动、不改名、不删除。</p>
      ${state.settings.roots.map((root, index) => `<div class="root"><span>${esc(root)}${blocked.includes(root) ? ' <span class="warn">无法读取</span>' : ''}</span><button class="plain" data-remove="${index}">移除</button></div>`).join('')}
      <div class="add">
        <input type="text" id="root-input" placeholder="文件夹完整路径，如 ~/Projects" spellcheck="false">
        ${native ? '<button id="root-pick">选择…</button>' : ''}<button id="root-add">添加</button>
      </div>
      <label class="check"><input type="checkbox" id="online" ${state.settings.online ? 'checked' : ''}>
        <span>联网补全标题、作者、期刊和摘要<br><span class="muted">只把 DOI 发给 Crossref、OpenAlex 和 arXiv</span></span></label>
      <div class="theme"><span>外观</span><div class="themes">${THEMES.map(([value, label, page, accent]) =>
        `<button data-theme-pick="${value}" class="${(state.settings.theme || 'light') === value ? 'on' : ''}">
          <span class="swatch" style="background: ${page}"><i style="background: ${accent}"></i></span>${label}</button>`).join('')}</div></div>
      <div class="full">
        <div><b>全盘扫描</b><br><span class="muted">一次性查找整个用户文件夹、iCloud 云盘和接着的移动硬盘里的 PDF，可能要几分钟。
          跳过系统文件、软件自带的文件和没有下载到本机的 iCloud 文件。</span></div>
        ${state.scan.full ? '<button id="full-stop-2">停止</button>' : '<button id="full-start">开始</button>'}
      </div>
      <div class="full">
        <div><b>更新</b><br><span class="muted">当前版本 ${esc(state.version)}${state.update.newer ? `，有新版本 ${esc(state.update.latest)}` : ''}</span></div>
        <button id="update-check">${state.update.newer ? '查看' : '检查更新'}</button>
      </div>
      <label class="check"><input type="checkbox" id="update-auto" ${state.settings.update_auto !== false ? 'checked' : ''}>
        <span>启动时自动检查更新<br><span class="muted">每天最多一次，只访问 GitHub</span></span></label>
      <div class="buttons"><button id="rescan">重新扫描</button><button class="primary" id="settings-done">完成</button></div>`;
    $('#modal').hidden = false;
    const save = async (changes) => { if (await act('PUT', '/api/settings', changes)) draw(); };
    const add = (path) => path && save({ roots: [...state.settings.roots, path] });
    for (const button of $('#modal-box').querySelectorAll('[data-remove]')) {
      button.onclick = () => save({ roots: state.settings.roots.filter((_, index) => index !== Number(button.dataset.remove)) });
    }
    $('#root-add').onclick = () => add($('#root-input').value.trim());
    $('#root-input').onkeydown = (event) => { if (event.key === 'Enter' && !event.isComposing) add($('#root-input').value.trim()); };
    if (native) {
      window.xpaperPicked = (path) => add(path);
      $('#root-pick').onclick = () => native.postMessage({ action: 'pickFolder' });
    }
    $('#online').onchange = (event) => save({ online: event.target.checked });
    for (const button of $('#modal-box').querySelectorAll('[data-theme-pick]')) {
      button.onclick = () => {
        state.settings.theme = button.dataset.themePick;   // switch at once; the save follows
        applyTheme();
        draw();
        save({ theme: button.dataset.themePick });
      };
    }
    $('#rescan').onclick = () => { api('POST', '/api/scan', {}); toast('开始扫描'); };
    if ($('#full-start')) {
      $('#full-start').onclick = () => {
        api('POST', '/api/fullscan', {}).then(() => toast('开始全盘扫描，进度显示在左下角')).catch((error) => toast(error.message));
        $('#modal').hidden = true;
      };
    }
    if ($('#full-stop-2')) $('#full-stop-2').onclick = () => { stopFull(); $('#modal').hidden = true; };
    $('#update-check').onclick = () => checkUpdate();
    $('#update-auto').onchange = (event) => save({ update_auto: event.target.checked });
    $('#settings-done').onclick = () => { $('#modal').hidden = true; };
  };
  draw();
}

// ── updates ─────────────────────────────────────────────────────────────────
// GitHub is asked at most about once a day (see updates.py). "立即更新" fast-forwards the XPaper
// folder to the release with git, then restarts the server; if the window app itself changed, the
// app quits, is rebuilt and opens again (window.xpaperNative.relaunch, set by the app).

let toldUpdate = '';
function tellUpdate() {
  if (!state.update.newer || state.update.manual || toldUpdate === state.update.latest) return;
  toldUpdate = state.update.latest;
  toast(`XPaper 有新版本 ${state.update.latest}，点左下角查看`, 6000);
}

function updateModal(title, body, buttons) {
  $('#modal-box').innerHTML = `<h3>${esc(title)}</h3>${body}<div class="buttons">${buttons}</div>`;
  $('#modal').hidden = false;
  const box = $('#modal-box');
  const on = (selector, handler) => { const button = box.querySelector(selector); if (button) button.onclick = handler; };
  on('[data-close]', () => { $('#modal').hidden = true; });
  on('[data-page]', () => { api('POST', '/api/update/page', {}).catch((error) => toast(error.message)); $('#modal').hidden = true; });
  return on;
}

async function checkUpdate() {
  updateModal('检查更新', '<p>正在连接 GitHub…</p>', '');
  try {
    const data = await api('POST', '/api/update/check', {});
    state.update = data.update;
    renderSide();
    showUpdate(state.update);
  } catch (error) {
    showUpdate({ ok: false, error: error.message });
  }
}

function showUpdate(info) {
  if (info.ok && info.newer) {
    const notes = info.notes ? `<p class="notes">${esc(info.notes)}</p>` : '';
    if (info.can_install) {
      const on = updateModal(`有新版本：${info.latest}`,
        `<p class="muted">当前版本 ${esc(info.current)}</p>${notes}
         <p>点“立即更新”：从 GitHub 取回新版本，替换 XPaper 文件夹里的程序后重新载入。文献库、分类、星标和设置都不受影响。</p>`,
        '<button data-page>查看更新说明</button><button data-close>以后再说</button><button class="primary" data-go>立即更新</button>');
      on('[data-go]', () => installUpdate(info));
    } else {
      updateModal(`有新版本：${info.latest}`,
        `<p class="muted">当前版本 ${esc(info.current)}</p>${notes}
         <p>不能在程序里直接更新：${esc(info.why || '')}。可以在 XPaper 文件夹里运行 <code>git pull</code> 和 <code>bin/xpaper install-app</code>。</p>`,
        '<button data-close>以后再说</button><button class="primary" data-page>打开发布页面</button>');
    }
  } else if (info.ok) {
    updateModal('已经是最新版本', `<p>当前版本 ${esc(info.current || state.version)}。</p>`, '<button class="primary" data-close>好</button>');
  } else {
    updateModal('暂时连不上 GitHub', `<p>${esc(info.error || '')}</p><p class="muted">可以稍后再试，或直接打开发布页面查看。</p>`,
      '<button data-page>打开发布页面</button><button class="primary" data-close>好</button>');
  }
}

async function installUpdate(info) {
  updateModal(`正在更新到 ${info.latest}…`, '<p>正在从 GitHub 取回新版本，请稍候。</p>', '');
  let done;
  try {
    done = await api('POST', '/api/update/install', { tag: info.tag });
  } catch (error) {
    updateModal('更新没有完成', `<p>${esc(error.message)}</p><p class="muted">当前版本没有改动。</p>`,
      '<button data-page>打开发布页面</button><button class="primary" data-close>好</button>');
    return;
  }
  if (done.app && native && window.xpaperNative && window.xpaperNative.relaunch) {
    const on = updateModal(`已取回 ${info.latest}`,
      `<p>这次更新改动了窗口程序：XPaper 会关闭，重新生成后再打开，大约需要一分钟。</p>
       <p>重新打开时 macOS 会再问一次能否访问桌面、下载、文稿文件夹，请点“允许”。</p>`,
      '<button class="primary" data-go>重新打开</button>');
    on('[data-go]', () => native.postMessage({ action: 'relaunch', rebuild: true }));
    return;
  }
  updateModal(`正在重新载入…`, '<p>新版本已就位，XPaper 正在重新启动服务。</p>', '');
  const before = await api('GET', '/api/ping').catch(() => ({}));
  try { await api('POST', '/api/restart', {}); } catch (error) { /* the server may already be going away */ }
  const fresh = await waitForRestart(before.started);
  if (done.app) {
    updateModal(`已更新到 ${info.latest}`,
      '<p>这次更新还改动了窗口程序，请在终端里进入 XPaper 文件夹运行 <code>bin/xpaper install-app</code>，然后重新打开 XPaper。</p>',
      '<button class="primary" data-close>好</button>');
    $('#modal-box [data-close]').onclick = () => location.reload();
    return;
  }
  if (fresh) location.reload();
  else updateModal('服务没有重新启动', '<p>请退出 XPaper 再重新打开。</p>', '<button class="primary" data-close>好</button>');
}

async function waitForRestart(started) {
  for (let attempt = 0; attempt < 60; attempt += 1) {
    await new Promise((resolve) => setTimeout(resolve, 500));
    try {
      const reply = await fetch('/api/ping', { cache: 'no-store' });
      if (reply.ok && (await reply.json()).started !== started) return true;
    } catch (error) { /* not back yet */ }
  }
  return false;
}

// ── events ──────────────────────────────────────────────────────────────────

$('#side').addEventListener('click', (event) => {
  const menu = event.target.closest('[data-menu]');
  if (menu) {
    event.stopPropagation();
    return openCategoryMenu(menu, menu.dataset.menu);
  }
  if (event.target.closest('#new-cat')) return newCategory();
  if (event.target.closest('#open-settings')) return openSettings();
  if (event.target.closest('#open-update')) return showUpdate(state.update);
  if (event.target.closest('#full-stop')) return stopFull();
  const link = event.target.closest('a[data-view]');
  if (!link || event.target.tagName === 'INPUT') return;
  state.view = link.dataset.view;
  state.selected.clear();
  state.editing = null;
  render();
  renderDetail(true);
  $('#list').scrollTop = 0;
});

$('#side').addEventListener('dragover', (event) => {
  const link = event.target.closest('a[data-view^="cat:"]');
  for (const other of $('#side').querySelectorAll('a.drop')) if (other !== link) other.classList.remove('drop');
  if (!link) return;
  event.preventDefault();
  link.classList.add('drop');
});
$('#side').addEventListener('dragleave', (event) => {
  const link = event.target.closest('a.drop');
  if (link && !link.contains(event.relatedTarget)) link.classList.remove('drop');
});
$('#side').addEventListener('drop', (event) => {
  const link = event.target.closest('a[data-view^="cat:"]');
  if (!link) return;
  event.preventDefault();
  link.classList.remove('drop');
  const ids = (event.dataTransfer.getData('text/plain') || '').split(',').filter((id) => state.byId.has(id));
  if (ids.length) act('POST', '/api/categorize', { ids, add: [link.dataset.view.slice(4)] });
});

$('#list').addEventListener('click', (event) => {
  const star = event.target.closest('[data-star]');
  if (star) {
    const paper = state.byId.get(star.dataset.star);
    if (paper) setStar([paper.id], !paper.starred);
    return;
  }
  const row = event.target.closest('li[data-id]');
  if (row) select(row.dataset.id, event);
});
$('#list').addEventListener('dblclick', (event) => {
  const row = event.target.closest('li[data-id]');
  if (row && !event.target.closest('[data-star]')) openFirst(row.dataset.id);
});
$('#list').addEventListener('dragstart', (event) => {
  const row = event.target.closest('li[data-id]');
  if (!row) return;
  if (!state.selected.has(row.dataset.id)) select(row.dataset.id);
  event.dataTransfer.setData('text/plain', selection().join(','));
  event.dataTransfer.effectAllowed = 'copy';
});

$('#detail').addEventListener('click', (event) => {
  const button = event.target.closest('[data-act]');
  if (button) detailAction(button);
});
$('#detail').addEventListener('change', (event) => {
  if (event.target.id !== 'note') return;
  const paper = state.byId.get(selection()[0]);
  if (paper && event.target.value !== paper.note) {
    api('PATCH', '/api/papers/' + paper.id, { note: event.target.value }).catch((error) => toast(error.message));
  }
});

$('#search').addEventListener('input', (event) => {
  state.query = event.target.value;
  renderList();
});
$('#sort').addEventListener('change', (event) => {
  state.sort = event.target.value;
  renderList();
});

document.addEventListener('mousedown', (event) => {
  if (!$('#popover').hidden && !event.target.closest('#popover') && !event.target.closest('[data-act="cats"]')) closePopover();
});
$('#modal').addEventListener('mousedown', (event) => {
  if (event.target.id === 'modal' && $('#settings-done')) $('#modal').hidden = true;
});

document.addEventListener('keydown', (event) => {
  const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(event.target.tagName);
  if (event.key === 'Escape') {
    if (!$('#popover').hidden) return closePopover();
    if (event.target.id === 'search') {
      event.target.value = '';
      state.query = '';
      renderList();
      event.target.blur();
    }
    return;
  }
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'f') {
    event.preventDefault();
    $('#search').focus();
    $('#search').select();
    return;
  }
  if (typing || !$('#modal').hidden || event.metaKey || event.ctrlKey || event.altKey) return;
  if (event.key === 'ArrowDown') { event.preventDefault(); step(1); }
  else if (event.key === 'ArrowUp') { event.preventDefault(); step(-1); }
  else if (event.key === 'Enter' && state.selected.size === 1) openFirst(selection()[0]);
  else if (event.key === '/') { event.preventDefault(); $('#search').focus(); }
  else if (event.key.toLowerCase() === 's' && state.view !== 'other' && selection().length) {
    const ids = selection();
    setStar(ids, !ids.every((id) => state.byId.get(id).starred));
  }
});

load().then(listen).catch((error) => toast(error.message));
