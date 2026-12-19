/* Desktop Tidy - front-end */
(() => {
  'use strict';

  const CAT_META = {
    PDF: {emoji: 'PDF', color: '#ff8186'}, Word: {emoji: 'DOC', color: '#7ab9ff'},
    PPT: {emoji: 'PPT', color: '#ffa568'}, Excel: {emoji: 'XLS', color: '#68dcab'},
    OFD: {emoji: 'OFD', color: '#ff947c'}, 思维导图: {emoji: 'MAP', color: '#7acbee'},
    邮件: {emoji: 'EML', color: '#a8bfff'}, 电子书: {emoji: 'BOOK', color: '#d0a7ff'},
    文本: {emoji: 'TXT', color: '#adc5e5'}, 设计图纸: {emoji: 'CAD', color: '#aaa7ff'},
    三维模型: {emoji: '3D', color: '#78e0ce'}, 数据: {emoji: 'DB', color: '#90cfef'},
    字体: {emoji: 'Aa', color: '#cca2ed'},
    图片: { emoji: '🖼️', color: '#f472b6' },
    文档: { emoji: '📄', color: '#60a5fa' },
    视频: { emoji: '🎬', color: '#a78bfa' },
    音频: { emoji: '🎵', color: '#34d399' },
    压缩包: { emoji: '🗜️', color: '#fbbf24' },
    安装包: { emoji: '📦', color: '#fb923c' },
    代码: { emoji: '💻', color: '#22d3ee' },
    快捷方式: { emoji: '🔗', color: '#94a3b8' },
    其他: { emoji: '🗂️', color: '#64748b' }
  };
  const THUMB_EXTS = new Set(['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'ico']);

  const SEM_META = {
    发票票据: { emoji: '🧾', color: '#f59e0b' },
    合同协议: { emoji: '📝', color: '#60a5fa' },
    证件材料: { emoji: '🪪', color: '#38bdf8' },
    简历求职: { emoji: '👔', color: '#818cf8' },
    学习课件: { emoji: '📚', color: '#a78bfa' },
    备考复习: { emoji: '✏️', color: '#c084fc' },
    论文文献: { emoji: '🎓', color: '#f472b6' },
    报告总结: { emoji: '📊', color: '#22d3ee' },
    会议记录: { emoji: '🗒️', color: '#fb7185' },
    财务报销: { emoji: '💰', color: '#34d399' },
    说明手册: { emoji: '📖', color: '#fb923c' },
    截图录屏: { emoji: '🖥️', color: '#2dd4bf' },
    照片影像: { emoji: '📷', color: '#facc15' },
    图片素材: { emoji: '🎨', color: '#e879f9' },
    视频影片: { emoji: '🎬', color: '#f87171' },
    音乐音频: { emoji: '🎵', color: '#4ade80' },
    电子书: { emoji: '📕', color: '#f97316' },
    安装软件: { emoji: '📦', color: '#94a3b8' },
    代码开发: { emoji: '💻', color: '#a3e635' },
    压缩归档: { emoji: '🗜️', color: '#d97706' },
    未分类: { emoji: '🗂️', color: '#64748b' }
  };
  const UNCATEGORIZED = '未分类';
  const CONF_META = {
    high: { label: '高置信', cls: 'high' },
    medium: { label: '中置信', cls: 'medium' },
    low: { label: '低置信', cls: 'low' }
  };

  const $ = (id) => document.getElementById(id);
  const state = {
    data: null,
    manualSelection: new Set(),
    analysis: null,
    scheme: 'detail',
    selectedDetail: null,
    excluded: new Set(),
    page: 0, matches: [], visible: [], request: 0,
    loading: false,
    selected: new Set(),
    selectedSemantic: null,
    folderSelected: new Set(),
    dest: '',
    files: new Map(),
    busy: false,
    previewPath: '',
    confirmHandler: null
  };

  /* ---------------------------------------------------------------- scheme helpers */
  function catList(scheme = state.scheme) {
    if (!state.data) return [];
    if (scheme === 'detail') return state.data.details;
    return scheme === 'semantic' ? (state.data.semanticCategories || []) : state.data.categories;
  }

  function selSet(scheme = state.scheme) {
    if (scheme === 'detail') return state.selectedDetail;
    return scheme === 'semantic' ? state.selectedSemantic : state.selected;
  }

  function metaOf(name, scheme = state.scheme) {
    return scheme === 'semantic'
      ? (SEM_META[name] || SEM_META[UNCATEGORIZED])
      : (CAT_META[name] || CAT_META.其他);
  }

  function defaultSelection(scheme) {
    const skip = scheme === 'semantic' ? UNCATEGORIZED : '快捷方式';
    return new Set(catList(scheme).filter((c) => c.count > 0 && c.name !== skip).map((c) => c.name));
  }

  /* ---------------------------------------------------------------- utils */
  const ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
  const esc = (value) => String(value == null ? '' : value).replace(/[&<>"']/g, (c) => ESC[c]);

  function fmtSize(bytes) {
    const n = Number(bytes) || 0;
    if (n < 1024) return n + ' B';
    const units = ['KB', 'MB', 'GB', 'TB'];
    let value = n, i = -1;
    do { value /= 1024; i += 1; } while (value >= 1024 && i < units.length - 1);
    return (value >= 100 ? value.toFixed(0) : value.toFixed(1)) + ' ' + units[i];
  }

  function fmtDate(ts) {
    if (!ts) return '—';
    const d = new Date(ts * 1000);
    const now = new Date();
    const time = d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' });
    const sameDay = (a, b) => a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
    if (sameDay(d, now)) return '今天 ' + time;
    const y = new Date(now); y.setDate(now.getDate() - 1);
    if (sameDay(d, y)) return '昨天 ' + time;
    return d.toLocaleDateString('zh-CN', { year: 'numeric', month: '2-digit', day: '2-digit' });
  }

  async function api(path, body) {
    const options = body === undefined ? {} : {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Desktop-Tidy': '1' },
      body: JSON.stringify(body)
    };
    const res = await fetch(path, options);
    let json;
    try { json = await res.json(); } catch { json = { ok: false, error: '服务器返回异常' }; }
    if (!res.ok || !json.ok) throw new Error(json.error || ('HTTP ' + res.status));
    return json.data;
  }

  /* ---------------------------------------------------------------- toast */
  function trackTask(report) {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    const job = Array.from(bytes, i => i.toString(16).padStart(2, '0')).join('');
    let active = true;
    async function poll() {
      try {
        const p = await api('/api/progress?job=' + job);
        if (active && p) report(p);
      } catch { /* the action itself reports any failure */ }
      if (active) timer = setTimeout(poll, 300);
    }
    let timer = setTimeout(poll, 260);
    return {
      job,
      end() { active = false; clearTimeout(timer); },
      cancel() { return api('/api/cancel', {job}); }
    };
  }

  async function runAction(path, payload) {
    const stop = $('stopTask'), bar = $('taskProgress');
    const title = $('confirmTitle').textContent;
    const controls = document.querySelectorAll('#confirmModal [data-close], #confirmOk');
    const task = trackTask(p => {
      $('confirmTitle').textContent = p.stopping ? '正在完成当前项' : '正在处理所选项目';
      controls.forEach(button => { button.hidden = true; });
      $('taskBox').hidden = stop.hidden = false;
      $('taskCount').textContent = p.total ? '正在处理 ' + p.index + ' / ' + p.total : '正在核对所选项目…';
      $('taskFile').textContent = p.name;
      if (p.total) {
        bar.max = p.total;
        bar.value = p.index - 1;
      } else bar.removeAttribute('value');
      stop.disabled = p.stopping || (p.total && p.index === p.total);
      stop.textContent = p.stopping ? '正在停止…' : '停止后续操作';
    });
    stop.onclick = async () => {
      stop.disabled = true;
      try { await task.cancel(); }
      catch (error) { toast('error', '未能发送停止请求', error.message); }
    };
    try {
      return await api(path, {...payload, job: task.job});
    } finally {
      task.end();
      $('confirmTitle').textContent = title;
      stop.onclick = null;
      $('taskBox').hidden = stop.hidden = true;
      controls.forEach(button => { button.hidden = false; });
    }
  }

  function showStopped(result, done) {
    showResult('已停止后续操作', '<p>已完成 <b>' + done +
      '</b> 项，未开始的项目保持原状。可在整理记录中查看已完成的操作。</p>' +
      errorsHtml(result.errors), result.errors.length ? 'error' : 'success');
  }

  function stopAnalysis() {
    if (!state.analysis) return;
    state.analysis.end();
    state.analysis.cancel().catch(() => {});
    state.analysis = null;
  }

  function toast(kind, title, message = '', ms = 4200) {
    const icons = { success: '#i-check', error: '#i-close', info: '#i-spark' };
    const el = document.createElement('div');
    el.className = 'toast ' + kind;
    el.innerHTML = '<span class="t-icon"><svg class="icon"><use href="' + (icons[kind] || icons.info) + '"/></svg></span>' +
      '<div><b>' + esc(title) + '</b>' + (message ? '<span>' + esc(message) + '</span>' : '') + '</div>';
    $('toasts').replaceChildren(el);
    setTimeout(() => {
      el.classList.add('out');
      setTimeout(() => el.remove(), 260);
    }, ms);
  }

  function showModal(id) {
    $(id).hidden = false;
    document.body.style.overflow = 'hidden';
  }

  function closeModal(id) {
    if (state.busy && id === 'confirmModal') return;
    $(id).hidden = true;
    if (![...document.querySelectorAll('.modal-backdrop')].some((m) => !m.hidden)) {
      document.body.style.overflow = '';
    }
    if (id === 'confirmModal') state.confirmHandler = null;
  }

  function anyModalOpen() {
    return [...document.querySelectorAll('.modal-backdrop')].some((m) => !m.hidden);
  }

  function askConfirm({ title, body, okText = '确认', danger = false, icon = '#i-spark', onConfirm }) {
    $('confirmTitle').textContent = title;
    $('confirmBody').innerHTML = body;
    $('confirmIcon').innerHTML = '<svg class="icon"><use href="' + icon + '"/></svg>';
    $('confirmOk').textContent = okText;
    $('confirmOk').className = danger ? 'btn danger' : 'btn primary';
    $('confirmOk').disabled = false;
    state.confirmHandler = onConfirm;
    showModal('confirmModal');
  }

  function errorsHtml(errors) {
    if (!errors || !errors.length) return '';
    const shown = errors.slice(0, 30);
    return '<div class="error-list">' + shown.map((e) =>
      '<div class="error-line"><b>' + esc(e.name) + '</b><span>' + esc(e.error) + '</span></div>'
    ).join('') + (errors.length > shown.length ? '<div class="error-line"><span>还有 ' + (errors.length - shown.length) + ' 个错误…</span></div>' : '') + '</div>';
  }

  function showResult(title, body, kind = 'success') {
    $('resultTitle').textContent = title;
    $('resultBody').innerHTML = body;
    $('resultIcon').innerHTML = '<svg class="icon"><use href="' + (kind === 'error' ? '#i-close' : '#i-check') + '"/></svg>';
    $('resultIcon').style.color = kind === 'error' ? 'var(--bad)' : 'var(--good)';
    showModal('resultModal');
  }

  /* ---------------------------------------------------------------- state */
  function bucket(names, files, key) {
    const groups = new Map(names.map(name => [name, {name, size: 0, count: 0, files: []}]));
    for (const file of files) {
      const group = groups.get(key(file));
      group.files.push(file);
      group.count++;
      group.size += file.size;
    }
    return [...groups.values()];
  }

  async function loadState(initial = false, scheme = state.scheme) {
    stopAnalysis();
    const refresh = $('refreshBtn');
    const id = ++state.request;
    state.loading = true;
    refresh.querySelector('.icon').classList.add('spin');
    $('organizeBtn').disabled = true;
    $('moveFoldersBtn').disabled = true;
    const semantic = scheme === 'semantic';
    if (semantic) $('previewHint').textContent = '正在本机分析文件名与正文…';
    const task = semantic ? trackTask(p => {
      if (p.total) $('previewHint').textContent = '本机分析 ' + p.index + ' / ' + p.total + ' · 切换分类可停止';
    }) : null;
    state.analysis = task;
    try {
      const data = await api('/api/state?view=' + (semantic ? 'semantic&job=' + task.job : 'fast'));
      if (id !== state.request || data.stopped) return;
      const all = data.categories.flatMap(c => c.files);
      data.details = bucket(data.detailNames, all, f => f.detail);
      data.semanticCategories = semantic ? bucket(data.semanticNames, all, f => f.semantic.category) : [];
      state.data = data;
      resetDuplicates();
      state.scheme = scheme;
      for (const [kind, key] of [['detail','selectedDetail'],['type','selected'],['semantic','selectedSemantic']]) {
        if (kind === 'semantic' && !semantic) continue;
        if (!state.manualSelection.has(kind)) state[key] = defaultSelection(kind);
      }
      const current = new Set(all.map(f => f.id));
      state.excluded = new Set([...state.excluded].filter(id => current.has(id)));
      const folderPaths = new Set(data.folders.map((f) => f.path));
      state.folderSelected = new Set([...state.folderSelected].filter((p) => folderPaths.has(p)));
      if (!state.dest && data.settings.recent_destinations.length) state.dest = data.settings.recent_destinations[0];
      if (data.warnings.length) toast('info', '部分项目未能读取', data.warnings[0]);
      state.loading = false;
      renderAll();
      if (initial) hideBoot();
    } catch (err) {
      if (id !== state.request) return;
      if (initial) showBootError(err.message);
      if (state.data) renderFiles();
      toast('error', '读取桌面失败', err.message, 6000);
    } finally {
      if (task) task.end();
      if (id === state.request) {
        state.analysis = null;
        state.loading = false;
        refresh.querySelector('.icon').classList.remove('spin');
        if (state.data) {
          renderActionbar();
          $('moveFoldersBtn').disabled = state.busy || !canMoveFolders();
        }
      }
    }
  }

  function hideBoot() {
    const boot = $('boot');
    if (!boot) return;
    boot.classList.add('done');
    setTimeout(() => boot.remove(), 500);
  }

  function showBootError(message) {
    const boot = $('boot');
    if (!boot) return;
    boot.innerHTML = '<div class="empty-orb"><svg class="icon"><use href="#i-close"/></svg></div>' +
      '<b>没能读取桌面</b><p>' + esc(message) + '</p>' +
      '<button class="btn primary" id="bootRetry">重试</button>';
    $('bootRetry').onclick = () => {
      boot.innerHTML = '<div class="spinner"></div><p>正在扫描桌面…</p>';
      loadState(true);
    };
  }

  function renderAll() {
    const d = state.data;
    if (!d) return;
    $('desktopPathText').textContent = d.desktop;
    $('desktopPath').title = '在资源管理器中打开：' + d.desktop;
    $('statFiles').textContent = d.stats.fileCount;
    $('statFolders').textContent = d.stats.folderCount;
    $('statSize').textContent = fmtSize(d.stats.totalSize);
    $('statTarget').textContent = d.target;
    $('statTarget').title = d.target;
    $('targetPath').textContent = d.target;
    $('targetPath').title = d.target;
    $('settingsTargetPath').textContent = d.target;
    $('publicToggle').checked = !!d.settings.include_public;

    const undo = $('undoBtn');
    undo.disabled = !d.history.canUndo;
    undo.title = d.history.canUndo
      ? ('撤销：' + (d.history.last.label || '上一次操作') + ' · ' + fmtDate(d.history.last.time))
      : '没有可撤销的操作';

    renderCategories();
    renderFiles();
    renderFolders();
    renderHistory();
    renderRules();
    renderDestination();
    renderActionbar();
    renderTabGlow();
  }

  /* ---------------------------------------------------------------- categories */
  function renderSchemeSlider() {
    const active = document.querySelector('.scheme-btn.active');
    const slider = $('schemeSlider');
    if (!active || !slider) return;
    slider.style.width = active.offsetWidth + 'px';
    slider.style.transform = 'translateX(' + active.offsetLeft + 'px)';
  }

  function renderCategories() {
    const grid = $('categoryGrid');
    const semantic = state.scheme === 'semantic';
    const selected = selSet();
    $('catTitle').textContent = '选择分类';
    $('catHint').textContent = semantic
      ? '按文件名与文档正文自动判断用途，点击卡片选择'
      : '勾选要查看的分类，再逐项核对文件';
    document.querySelectorAll('.scheme-btn').forEach((btn) => {
      const on = btn.dataset.scheme === state.scheme;
      btn.classList.toggle('active', on);
      btn.setAttribute('aria-pressed', String(on));
    });
    renderSchemeSlider();
    grid.innerHTML = catList().filter(cat => cat.count).map((cat) => {
      const meta = metaOf(cat.name);
      const on = selected.has(cat.name);
      const empty = cat.count === 0;
      return '<button type="button" class="cat-card' + (on ? ' selected' : '') + (empty ? ' empty' : '') +
        '" data-cat="' + esc(cat.name) + '" style="--cat:' + meta.color + '"' +
        ' aria-pressed="' + on + '"' + (empty ? ' disabled' : '') + '>' +
        iconHtml(meta, 'cat-icon') +
        '<span class="cat-info"><b>' + esc(cat.name) + '</b><small>' + (empty ? '暂无文件' : cat.count + ' 个 · ' + fmtSize(cat.size)) + '</small></span>' +
        '<span class="cat-check"><svg class="icon"><use href="#i-check"/></svg></span>' +
        '</button>';
    }).join('');
  }

  function switchScheme(name) {
    if (state.busy || !state.data || !['type','detail','semantic'].includes(name)) return;
    if (state.scheme === name && !state.loading) return;
    state.page = 0;
    if (name === 'semantic' && !state.data.semanticCategories.length) {
      loadState(false, name);
      return;
    }
    if (state.loading) {
      stopAnalysis();
      state.request++;
      state.loading = false;
      $('refreshBtn').querySelector('.icon').classList.remove('spin');
    }
    state.scheme = name;
    renderAll();
    $('categoryGrid').scrollTop = 0;
    $('fileList').scrollTop = 0;
  }

  function iconHtml(meta, cls) {
    const type = /^[a-z0-9]+$/i.test(meta.emoji) ? ' letters' : '';
    return '<span class="' + cls + type + '" style="--cat:' + meta.color + '">' + meta.emoji + '</span>';
  }

  function chosen(file) {
    return !file.protected && !state.excluded.has(file.id);
  }

  function selectionStats() {
    const groups = new Map(), ids = [];
    let size = 0, eligible = 0;
    for (const {file, category} of state.matches) {
      if (!file.protected) eligible++;
      if (!chosen(file)) continue;
      ids.push(file.id);
      size += file.size;
      groups.set(category, (groups.get(category) || 0) + 1);
    }
    return {cats: [...groups].map(([name,count]) => ({name, count})), count: ids.length, size, ids, eligible};
  }

  const PAGE_SIZE = 80;
  const compare = new Intl.Collator('zh-CN', {numeric:true, sensitivity:'base'}).compare;
  function renderFiles(reset = true) {
    if (!state.data) return;
    if (reset) state.page = 0;
    const words = $('searchFiles').value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    state.matches = [];
    for (const cat of catList()) {
      if (!selSet().has(cat.name)) continue;
      for (const file of cat.files) {
        if (words.length) {
          const text = [file.name, file.category, file.detail, cat.name, file.source].join(' ').toLowerCase();
          if (!words.every(word => text.includes(word))) continue;
        }
        state.matches.push({file, category: cat.name});
      }
    }
    const key = $('fileOrder').value;
    if (key !== 'group') state.matches.sort((a,b) =>
      (key === 'name' ? 0 : b.file[key]-a.file[key]) || compare(a.file.name,b.file.name));
    showPage();
  }

  function showPage() {
    const total = state.matches.length;
    const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
    state.page = Math.max(0, Math.min(pages-1, state.page));
    const offset = state.page * PAGE_SIZE;
    state.visible = state.matches.slice(offset,offset + PAGE_SIZE);
    $('pageCount').textContent = (state.page + 1) + ' / ' + pages;
    $('prevPage').disabled = !state.page;
    $('nextPage').disabled = state.page >= pages-1;
    $('onlyPage').hidden = pages <= 1;
    const list = $('fileList');
    list.scrollTop = 0;
    state.files.clear();
    let html = '', last = '';
    for (const {file, category} of state.visible) {
      const meta = metaOf(category);
      if ($('fileOrder').value === 'group' && category !== last) {
        html += '<div class="group-head">' + esc(category) + '<span class="line"></span></div>';
        last = category;
      }
      state.files.set(file.path, file);
      html += fileRow(file, meta);
    }
    if (!total) html = '<div class="empty-state"><b>' +
      (state.data.stats.fileCount ? '没有匹配的文件' : '桌面上没有文件') +
      '</b><p>检查分类勾选和搜索条件，或刷新桌面。</p></div>';
    list.innerHTML = html;
    observeThumbs();
    renderActionbar();
  }

  function semanticWhyHtml(file) {
    if (state.scheme !== 'semantic' || !file.semantic) return '';
    const semi = file.semantic;
    const conf = CONF_META[semi.confidence] || CONF_META.low;
    const reasons = (semi.reasons || []).slice(0, 2).join(' · ');
    return '<span class="sem-why"><i class="conf conf-' + conf.cls + '" title="语义判定置信度：' + conf.label + '">' + conf.label + '</i>' +
      '<span title="' + esc((semi.reasons || []).join(' · ')) + '">' + esc(reasons) + '</span></span>';
  }

  function fileRow(file, meta) {
    const ext = (file.ext || '').toUpperCase();
    const canThumb = !file.protected && file.size <= 12582912 && THUMB_EXTS.has((file.ext || '').toLowerCase());
    const img = canThumb
      ? '<img data-src="/api/thumb?path=' + encodeURIComponent(file.path) + '&v=' + file.id + '" alt="" loading="lazy">'
      : '';
    return '<div class="file-row" role="button" tabindex="0" data-path="' + esc(file.path) + '">' +
      '<input class="file-select" aria-label="选择 ' + esc(file.name) + '" type="checkbox" ' +
      (file.protected ? 'disabled' : chosen(file) ? 'checked' : '') + '>' +
      '<div class="file-thumb" style="--cat:' + meta.color + '">' + iconHtml(meta, 'file-icon') + img + '</div>' +
      '<div class="file-main"><b title="' + esc(file.name) + '">' + esc(file.name) + '</b>' +
      '<small>' + (file.protected ? esc(file.protected) + ' · ' : '') +
      esc(state.scheme === 'semantic' ? file.semantic.category : file.detail) + ' · ' + fmtSize(file.size) + ' · ' + fmtDate(file.mtime) +
      (file.source === '公共桌面' ? ' · 公共桌面' : '') + '</small>' +
      semanticWhyHtml(file) + '</div>' +
      '<span class="ext-pill">' + esc(ext || 'FILE') + '</span>' +
      '<button type="button" class="row-action" data-reveal="' + esc(file.path) + '" title="在资源管理器中显示">' +
      '<svg class="icon"><use href="#i-folder"/></svg></button>' +
      '</div>';
  }

  let thumbObserver = null;
  function observeThumbs() {
    if (!('IntersectionObserver' in window)) {
      document.querySelectorAll('.file-thumb img[data-src]').forEach((img) => { img.src = img.dataset.src; });
      return;
    }
    if (thumbObserver) thumbObserver.disconnect();
    thumbObserver = new IntersectionObserver((entries) => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        const img = entry.target;
        img.src = img.dataset.src;
        img.removeAttribute('data-src');
        thumbObserver.unobserve(img);
      }
    }, { root: $('fileList'), rootMargin: '120px' });
    document.querySelectorAll('.file-thumb img[data-src]').forEach((img) => thumbObserver.observe(img));
  }

  /* ---------------------------------------------------------------- action bar */
  function renderActionbar() {
    const { count, size, eligible } = selectionStats();
    $('previewBadge').textContent = state.matches.length + ' 项匹配';
    if (!state.loading) $('previewHint').textContent = state.matches.length > eligible
      ? '仅在线或写入中的文件不会被整理'
      : state.scheme === 'semantic' ? '语义判定仅供参考，请核对分类' : '只处理符合当前筛选并勾选的文件';
    $('matchAll').indeterminate = count > 0 && count < eligible;
    $('matchAll').checked = count > 0 && count === eligible;
    $('matchAll').disabled = !eligible;
    $('actionSummary').textContent = '已选 ' + count + ' 项 · ' + fmtSize(size);
    $('organizeBtn').disabled = state.busy || state.loading || count === 0;
    $('organizeBtn').lastChild.textContent = $('opMode').value === 'copy' ? '复制所选' : '移动所选';
  }

  function setBusy(busy) {
    state.busy = busy;
    renderActionbar();
    $('moveFoldersBtn').disabled = busy || !canMoveFolders();
    $('refreshBtn').disabled = busy;
  }

  /* ---------------------------------------------------------------- folders */
  function renderFolders() {
    const list = $('folderList');
    const folders = state.data.folders;
    $('folderBadge').textContent = state.folderSelected.size
      ? state.folderSelected.size + ' / ' + folders.length + ' 个'
      : folders.length + ' 个';
    if (!folders.length) {
      list.innerHTML = '<div class="empty-state"><div class="empty-orb"><svg class="icon"><use href="#i-folder"/></svg></div>' +
        '<b>桌面上没有文件夹</b><p>新建的文件夹会出现在这里，可一键转移到其他磁盘。</p></div>';
      return;
    }
    list.innerHTML = folders.map((folder) => {
      const on = state.folderSelected.has(folder.path);
      return '<div class="folder-row' + (on ? ' selected' : '') + '" role="checkbox" tabindex="0" aria-checked="' + on +
        '" data-folder="' + esc(folder.path) + '">' +
        '<span class="folder-check"><svg class="icon"><use href="#i-check"/></svg></span>' +
        '<span class="folder-icon"><svg class="icon"><use href="#i-folder"/></svg></span>' +
        '<span class="folder-main"><b title="' + esc(folder.name) + '">' + esc(folder.name) + '</b>' +
        '<small>' + folder.items + (folder.itemsCapped ? '+' : '') + ' 个项目 · ' + fmtDate(folder.mtime) +
        (folder.source === '公共桌面' ? ' · 公共桌面' : '') + '</small></span>' +
        '<button type="button" class="row-action" data-open-folder="' + esc(folder.path) + '" title="打开文件夹">' +
        '<svg class="icon"><use href="#i-external"/></svg></button>' +
        '</div>';
    }).join('');
  }

  function canMoveFolders() {
    return state.folderSelected.size > 0 && !!state.dest;
  }

  function renderDestination() {
    const selected = state.data.folders.filter((f) => state.folderSelected.has(f.path));
    $('destPath').textContent = state.dest || '尚未选择';
    $('destPath').title = state.dest || '尚未选择';
    $('destPath').style.color = state.dest ? '' : 'var(--muted-2)';

    const recents = state.data.settings.recent_destinations || [];
    const box = $('recentDests');
    if (!recents.length) {
      box.innerHTML = '<span class="muted">暂无记录</span>';
    } else {
      box.innerHTML = recents.map((p) =>
        '<button type="button" class="chip" data-dest="' + esc(p) + '" title="' + esc(p) + '">' + esc(p) + '</button>'
      ).join('');
    }

    const summary = $('destSummary');
    if (!selected.length) {
      summary.innerHTML = '还没有勾选文件夹';
    } else {
      const items = selected.reduce((sum, f) => sum + f.items, 0);
      const names = selected.slice(0, 3).map((f) => f.name).join('、') + (selected.length > 3 ? ' 等' : '');
      summary.innerHTML = '将把 <b>' + selected.length + '</b> 个文件夹（共 ' + items + (selected.some((f) => f.itemsCapped) ? '+' : '') +
        ' 个项目）转移到' + (state.dest ? '：<br><span class="mono">' + esc(state.dest) + '</span>' : '，请选择目标位置。') +
        '<br><span class="muted">' + esc(names) + '</span>';
    }
    $('moveFoldersBtn').disabled = state.busy || !canMoveFolders();
  }

  /* ---------------------------------------------------------------- tabs */
  function renderTabGlow() {
    const active = document.querySelector('.tab.active');
    const glow = $('tabGlow');
    if (!active || !glow) return;
    glow.style.width = active.offsetWidth + 'px';
    glow.style.transform = 'translateX(' + active.offsetLeft + 'px)';
  }

  function switchTab(name) {
    if (name !== 'duplicates' && dup.task) resetDuplicates();
    if (name !== 'files' && state.analysis && !state.busy) switchScheme('detail');
    document.querySelectorAll('.tab').forEach((tab) => {
      const on = tab.dataset.tab === name;
      tab.classList.toggle('active', on);
      tab.setAttribute('aria-selected', String(on));
    });
    document.querySelectorAll('.tab-panel').forEach((panel) => {
      panel.classList.toggle('active', panel.id === 'tab-' + name);
    });
    renderTabGlow();
    renderSchemeSlider();
  }

  /* ---------------------------------------------------------------- exact duplicates */
  const dup = {task: null, rows: [], chosen: new Set(), page: 0, groups: [], target: ''};

  function resetDuplicates() {
    if (dup.task) {
      dup.task.end();
      dup.task.cancel().catch(() => {});
    }
    dup.task = null;
    dup.rows = [];
    dup.groups = [];
    dup.chosen.clear();
    dup.page = 0;
    $('dupCount').textContent = '已选 0 项';
    $('dupMove').disabled = true;
    $('dupScan').textContent = '开始查重';
    $('dupPrev').hidden = $('dupNext').hidden = true;
    $('dupStatus').textContent = '按内容分组，文件名可以不同。';
    $('dupList').innerHTML = '<div class="empty-state"><b>按需查重</b><p>点击开始后读取同等大小的文件。所有副本默认不勾选。</p></div>';
  }

  async function scanDuplicates() {
    if (state.busy || state.loading) return;
    const cancel = !!dup.task;
    resetDuplicates();
    if (cancel) {
      $('dupStatus').textContent = '已停止查重';
      return;
    }
    const task = trackTask(p => {
      if (p.total) $('dupStatus').textContent = '正在比对候选文件 ' + p.index + ' / ' + p.total;
    });
    dup.task = task;
    $('dupScan').textContent = '停止查重';
    $('dupStatus').textContent = '正在筛选同等大小的文件…';
    $('dupList').replaceChildren();
    try {
      const data = await api('/api/duplicates', {job: task.job});
      if (dup.task !== task || data.stopped) return;
      dup.groups = data.groups;
      dup.target = data.target;
      for (const [group, files] of data.groups.entries()) {
        for (const file of files) dup.rows.push({group, file});
      }
      renderDuplicates();
      if (data.warnings.length || data.errors.length) {
        toast('info', '部分文件无法检查', data.warnings[0] || data.errors[0].error);
      }
    } catch (error) {
      if (dup.task === task) $('dupStatus').textContent = '查重失败，' + error.message;
    } finally {
      task.end();
      if (dup.task === task) {
        dup.task = null;
        $('dupScan').textContent = '重新查重';
      }
    }
  }

  function renderDuplicates() {
    const offset = dup.page * PAGE_SIZE;
    const pages = Math.max(1, Math.ceil(dup.rows.length / PAGE_SIZE));
    $('dupStatus').textContent = dup.groups.length + ' 组 · ' + dup.rows.length + ' 个文件' +
      (pages > 1 ? ' · 第 ' + (dup.page + 1) + ' / ' + pages + ' 页' : '');
    $('dupPrev').hidden = dup.page <= 0;
    $('dupNext').hidden = dup.page >= pages - 1;
    let previous = -1;
    $('dupList').innerHTML = dup.rows.slice(offset, offset + PAGE_SIZE).map(({group, file}, i) => {
      const heading = group === previous ? '' : '<div class="dup-heading">第 ' + (group + 1) +
        ' 组　·　' + dup.groups[group].length + ' 份　·　每份 ' + fmtSize(file.size) + '</div>';
      previous = group;
      const key = 'dup-' + file.id;
      return heading + '<div class="dup-line"><input type="checkbox" id="' + key +
        '" data-duplicate="' + (i + offset) + '"' + (dup.chosen.has(file.id) ? ' checked' : '') + '>' +
        '<label title="' + esc(file.path) + '" for="' + key + '"><b>' + esc(file.name) +
        '</b><small>' + esc(file.source) + ' · ' + fmtDate(file.mtime) + '</small></label>' +
        '<button type="button" class="link" data-locate="' + (i + offset) + '">定位</button></div>';
    }).join('') || '<div class="empty-state"><b>未发现重复内容</b><p>已比对本次可读取的候选文件。</p></div>';
    $('dupList').scrollTop = 0;
  }

  function confirmDuplicates() {
    if (!dup.chosen.size || state.busy || state.loading) return;
    const pairs = {};
    const target = dup.target;
    for (const files of dup.groups) {
      const keep = files.find(file => !dup.chosen.has(file.id));
      if (!keep) return;
      for (const file of files) if (dup.chosen.has(file.id)) pairs[file.id] = keep.id;
    }
    askConfirm({
      title: '收纳 ' + dup.chosen.size + ' 个重复文件？',
      body: '<p>将再次核对文件内容，每组保留至少一份。选中的副本移到以下位置，不会删除。</p>' +
        '<div class="confirm-path">' + esc(target.replace(/[\\/]$/, '')) + '\\重复文件</div>',
      okText: '确认移入',
      onConfirm: async () => {
        setBusy(true);
        try {
          const result = await runAction('/api/collect-duplicates', {pairs, target});
          if (result.stopped) showStopped(result, result.moved);
          else if (result.errors.length) showResult('已收纳 ' + result.moved + ' 项，部分已跳过',
            errorsHtml(result.errors), 'error');
          else toast('success', '已收纳 ' + result.moved + ' 个副本', result.target);
          await loadState(false, 'detail');
        } finally { setBusy(false); }
      }
    });
  }

  /* ---------------------------------------------------------------- preview */
  function renderPreviewSemantic(file) {
    const box = $('previewSemantic');
    const semi = file.semantic;
    if (!semi) {
      box.hidden = true;
      box.innerHTML = '';
      return;
    }
    const meta = SEM_META[semi.category] || SEM_META[UNCATEGORIZED];
    const conf = CONF_META[semi.confidence] || CONF_META.low;
    const basis = { content: '正文内容', name: '文件名', zip: '压缩包内文件名', type: '文件类型先验', fallback: '未命中关键词' }[semi.basis] || semi.basis || '—';
    const reasons = (semi.reasons || []).map((r) => '<span class="sem-reason">' + esc(r) + '</span>').join('');
    box.style.setProperty('--cat', meta.color);
    box.hidden = false;
    box.innerHTML =
      '<div class="sem-head">' +
        '<span class="sem-emoji">' + meta.emoji + '</span>' +
        '<div class="sem-title"><small>语义判定</small><b>' + esc(semi.category) + '</b></div>' +
        '<i class="conf conf-' + conf.cls + '">' + conf.label + '</i>' +
      '</div>' +
      (reasons ? '<div class="sem-reasons">' + reasons + '</div>' : '') +
      (semi.excerpt ? '<blockquote class="sem-excerpt" title="从文件中提取的正文节选">' + esc(semi.excerpt) + '</blockquote>' : '') +
      '<div class="sem-meta">' +
        '<span>依据：' + esc(basis) + '</span>' +
        (semi.source ? '<span>提取：' + esc(semi.source) + '</span>' : '') +
        '<span>得分：' + esc(String(semi.score)) + '</span>' +
      '</div>';
  }

  function openPreview(path) {
    const file = state.files.get(path);
    if (!file) return;
    const meta = state.scheme === 'semantic' && file.semantic
      ? metaOf(file.semantic.category)
      : (CAT_META[file.category] || CAT_META.其他);
    const canThumb = !file.protected && file.size <= 12582912 && THUMB_EXTS.has((file.ext || '').toLowerCase());
    const media = canThumb
      ? '<img src="/api/thumb?path=' + encodeURIComponent(file.path) + '&v=' + file.id + '" alt="" id="previewImg">'
      : '<span class="big-emoji">' + meta.emoji + '</span>';
    $('previewMedia').innerHTML = media;
    const img = $('previewImg');
    if (img) img.addEventListener('error', () => { $('previewMedia').innerHTML = '<span class="big-emoji">' + meta.emoji + '</span>'; });
    $('previewName').textContent = file.name;
    $('previewName').title = file.name;
    $('previewMeta').innerHTML =
      '<div><small>类型</small><b>' + esc(file.category) + ' · ' + esc((file.ext || '未知').toUpperCase()) + '</b></div>' +
      '<div><small>大小</small><b>' + fmtSize(file.size) + '</b></div>' +
      '<div><small>修改时间</small><b>' + fmtDate(file.mtime) + '</b></div>' +
      '<div><small>来源</small><b>' + esc(file.source) + '</b></div>' +
      '<div class="span2"><small>完整路径</small><b class="mono">' + esc(file.path) + '</b></div>';
    state.previewPath = path;
    renderPreviewSemantic(file);
    showModal('previewModal');
  }

  /* ---------------------------------------------------------------- actions */
  async function reveal(path) {
    try {
      await api('/api/open', { path, reveal: true });
    } catch (err) {
      toast('error', '无法打开位置', err.message);
    }
  }

  async function openItem(path) {
    try {
      await api('/api/open', { path, reveal: false });
    } catch (err) {
      toast('error', '无法打开', err.message);
    }
  }

  function confirmOrganize() {
    const { cats, count, size, ids } = selectionStats();
    if (!count || state.busy || state.loading) return;
    const scheme = state.scheme, mode = $('opMode').value;
    const copy = mode === 'copy';
    const target = state.data.target;
    const verb = copy ? '复制' : '移动';
    const breakdown = cats.map((c) => esc(c.name) + ' ' + c.count).join(' · ');
    const body = '<p>' + (copy ? '桌面原件会保留。' : '所选文件会离开桌面。') +
      '仅处理当前筛选中已勾选的文件，同名时自动编号。</p>' +
      '<div class="confirm-summary">' +
      '<div class="confirm-line"><span>文件</span><b>' + count + ' 个 · ' + fmtSize(size) + '</b></div>' +
      '<div class="confirm-line"><span>存入子目录</span><b>' + breakdown + '</b></div>' +
      '</div><div class="confirm-path" style="margin-top:10px">' + esc(target) + '</div>';
    askConfirm({
      title: verb + '这 ' + count + ' 个文件？',
      body, okText: '确认' + verb,
      onConfirm: async () => {
        setBusy(true);
        try {
          const result = await runAction('/api/organize', {
            categories: cats.map(c => c.name), target, mode, scheme, ids
          });
          const done = copy ? result.copied : result.moved;
          if (result.stopped) {
            showStopped(result, done);
          } else if (result.errors.length) {
            showResult(verb + '完成，' + result.errors.length + ' 项未完成',
              '<p>成功' + verb + ' <b>' + done + '</b> 个文件</p><div class="confirm-path">' +
              esc(result.target) + '</div>' + errorsHtml(result.errors), 'error');
          } else {
            toast('success', '已' + verb + ' ' + done + ' 个文件', result.target);
          }
          if (copy) result.copiedIds.forEach(id => state.excluded.add(id));
          await loadState();
        } finally {
          setBusy(false);
        }
      }
    });
  }

  function renderRules() {
    const options = $('ruleCat');
    if (!options.length) {
      for (const name of state.data.detailNames) {
        if (name !== '快捷方式') options.add(new Option(name, name));
      }
    }
    $('ruleList').innerHTML = Object.entries(state.data.settings.rules).map(([ext, category]) =>
      '<button type="button" data-ext="' + esc(ext) + '" class="chip" title="移除这条规则">.' +
      esc(ext) + ' → ' + esc(category) + '　×</button>').join('');
  }

  async function saveRules(rules) {
    if (state.busy) return;
    setBusy(true);
    try {
      await api('/api/settings', {rules});
      $('ruleExt').value = '';
      await loadState();
      toast('success','格式规则已更新');
    } catch (e) {
      toast('error','无法保存规则',e.message);
    } finally {
      setBusy(false);
    }
  }

  function renderHistory() {
    const records = state.data.history.recent;
    $('historyList').innerHTML = records.map((entry, i) =>
      '<div class="log-item"><div><b>' + esc(entry.label) + '</b>' +
      '<button class="link" type="button" data-record="' + i + '">明细</button><small>' +
      esc(new Date(entry.time * 1000).toLocaleString('zh-CN')) + '</small></div>' +
      '<div class="log-target" title="' + esc(entry.target) + '">' + esc(entry.target) + '</div>' +
      (entry.undone ? '<span class="muted">已撤销</span>' :
       '<button class="btn small" data-undo="' + i + '">撤销 ' + entry.count + ' 项</button>') +
      '</div>').join('') || '<div class="empty-state"><b>暂无记录</b><p>整理文件或转移文件夹后，记录会出现在这里。</p></div>';
  }

  let recordId = '', recordPage = 0, recordRequest = 0, recordTimer;
  async function loadRecord(page) {
    clearTimeout(recordTimer);
    const req = ++recordRequest;
    $('recordStatus').textContent = '正在读取记录…';
    $('recordList').replaceChildren();
    $('recordPrev').hidden = $('recordNext').hidden = true;
    try {
      const data = await api('/api/history', {id: recordId, query: $('recordSearch').value, page});
      if (req !== recordRequest) return;
      recordPage = data.page;
      $('recordPrev').hidden = recordPage === 0;
      $('recordNext').hidden = recordPage + 1 >= data.pages;
      $('recordStatus').textContent = data.count + ' 项 · 第 ' + (recordPage + 1) + ' / ' + data.pages + ' 页';
      $('recordList').innerHTML = data.items.map(item =>
        '<div class="record-file"><div><small>原位置　' + esc(item.src) + '</small>整理到　' + esc(item.dst) +
        '</div><span>' + (item.restored ? '已撤销' : '未撤销') + '</span></div>').join('') ||
        '<div class="empty-state">没有匹配的记录</div>';
      $('recordList').scrollTop = 0;
    } catch (error) {
      if (req === recordRequest) $('recordStatus').textContent = error.message;
    }
  }

  function confirmUndo(entry = state.data.history.last) {
    if (!entry || entry.undone || state.busy) return;
    const copy = entry.mode === 'copy';
    const message = copy ? '仅移除与桌面原件完全相同的本次副本。原件缺失或内容变化时会跳过。'
      : '项目将移回桌面原位置。遇到同名文件时会保留两边的内容。';
    askConfirm({
      title: '撤销「' + entry.label + '」？',
      body: '<p>' + esc(message) + '</p><div class="confirm-summary">' +
        '<div class="confirm-line"><span>操作时间</span><b>' + fmtDate(entry.time) + '</b></div>' +
        '<div class="confirm-line"><span>待撤销</span><b>' + entry.count + ' 项</b></div></div>' +
        '<div class="confirm-path">' + esc(entry.target) + '</div>',
      okText: copy ? '确认移除副本' : '确认撤销', danger: copy, icon: '#i-undo',
      onConfirm: async () => {
        setBusy(true);
        try {
          const result = await runAction('/api/undo', {id: entry.id});
          if (result.stopped) {
            showStopped(result, result.restored);
          } else if (result.errors.length) {
            showResult('已撤销 ' + result.restored + ' 项，' + result.errors.length + ' 项可重试',
              '<p>请在整理记录中重试未完成的项目。</p>' + errorsHtml(result.errors), 'error');
          } else {
            toast('success', '已撤销 ' + result.restored + ' 项');
          }
          await loadState();
        } finally {
          setBusy(false);
        }
      }
    });
  }

  async function changeTarget(initial) {
    try {
      const picked = await api('/api/pick-folder', { initial: initial || '' });
      if (!picked.path) return;
      await api('/api/settings', { target: picked.path });
      await loadState();
      toast('info', '整理目标已更新', picked.path);
    } catch (err) {
      toast('error', '更改目标失败', err.message);
    }
  }

  function confirmMoveFolders() {
    const selected = state.data.folders.filter((f) => state.folderSelected.has(f.path));
    if (!selected.length || !state.dest) return;
    const names = selected.slice(0, 8).map((f) => f.name);
    const destination = state.dest;
    const body = '<p>这些文件夹会整体搬离桌面，内容保持完整。</p>' +
      '<div class="confirm-summary">' +
      '<div class="confirm-line"><span>文件夹</span><b>' + selected.length + ' 个</b></div>' +
      '<div class="confirm-line"><span>目标位置</span><b class="mono" style="font-size:11px">' + esc(state.dest) + '</b></div>' +
      '</div><div class="confirm-path" style="margin-top:10px">' + names.map(esc).join('、') + (selected.length > names.length ? ' 等' : '') + '</div>';
    askConfirm({
      title: '转移这 ' + selected.length + ' 个文件夹？',
      body,
      okText: '开始转移',
      icon: '#i-folder',
      onConfirm: async () => {
        setBusy(true);
        try {
          const result = await runAction('/api/move-folders', {
            folders: selected.map((f) => f.path),
            destination, ids: selected.map(f => f.id)
          });
          if (result.stopped) {
            showStopped(result, result.moved);
          } else if (result.errors.length) {
            showResult('转移完成，但有 ' + result.errors.length + ' 个失败',
              '<p>成功转移 <b>' + result.moved + '</b> 个文件夹到：</p><div class="confirm-path">' + esc(result.target) + '</div>' +
              errorsHtml(result.errors), 'error');
          } else {
            toast('success', '已转移 ' + result.moved + ' 个文件夹', result.target);
          }
          state.folderSelected.clear();
          await loadState();
        } finally {
          setBusy(false);
        }
      }
    });
  }

  async function quitApp() {
    try {
      await api('/api/quit', {});
    } catch (err) {
      toast('error', '退出失败', err.message);
      return;
    }
    document.querySelectorAll('.modal-backdrop').forEach((m) => { m.hidden = true; });
    const overlay = document.createElement('div');
    overlay.className = 'boot';
    overlay.innerHTML = '<div class="empty-orb"><svg class="icon"><use href="#i-power"/></svg></div>' +
      '<h3 style="font-size:17px;color:var(--text)">桌面整理已退出</h3><p>现在可以关闭这个页面了。</p>';
    document.body.appendChild(overlay);
  }

  /* ---------------------------------------------------------------- events */
  function bind() {
    document.querySelectorAll('.tab').forEach((tab) => {
      tab.addEventListener('click', () => switchTab(tab.dataset.tab));
    });

    document.querySelectorAll('.scheme-btn').forEach((btn) => {
      btn.addEventListener('click', () => switchScheme(btn.dataset.scheme));
    });

    $('categoryGrid').addEventListener('click', (event) => {
      const card = event.target.closest('.cat-card');
      if (!card || card.disabled) return;
      const name = card.dataset.cat;
      state.manualSelection.add(state.scheme);
      const selected = selSet();
      if (selected.has(name)) selected.delete(name);
      else selected.add(name);
      const on = selected.has(name);
      card.classList.toggle('selected', on);
      card.setAttribute('aria-pressed', String(on));
      renderFiles();
      renderActionbar();
    });

    $('selectAll').addEventListener('click', () => {
      state.manualSelection.add(state.scheme);
      const selected = selSet();
      selected.clear();
      state.excluded.clear();
      catList().filter((c) => c.count > 0).forEach((c) => selected.add(c.name));
      renderCategories(); renderFiles(); renderActionbar();
    });
    $('selectNone').addEventListener('click', () => {
      state.manualSelection.add(state.scheme);
      selSet().clear();
      renderCategories(); renderFiles(); renderActionbar();
    });

    $('searchFiles').addEventListener('input', () => renderFiles());
    $('fileOrder').addEventListener('change', () => renderFiles());
    $('opMode').addEventListener('change', renderActionbar);
    $('prevPage').addEventListener('click', () => { state.page--; showPage(); });
    $('nextPage').addEventListener('click', () => { state.page++; showPage(); });
    $('matchAll').addEventListener('change', event => {
      for (const {file} of state.matches) {
        if (event.target.checked) state.excluded.delete(file.id);
        else state.excluded.add(file.id);
      }
      showPage();
    });
    $('onlyPage').addEventListener('click', () => {
      state.excluded = new Set(state.data.categories.flatMap(cat => cat.files.map(file => file.id)));
      for (const {file} of state.visible) state.excluded.delete(file.id);
      showPage();
    });
    $('fileList').addEventListener('change', event => {
      if (!event.target.matches('.file-select')) return;
      const file = state.files.get(event.target.closest('.file-row').dataset.path);
      if (event.target.checked) state.excluded.delete(file.id);
      else state.excluded.add(file.id);
      renderActionbar();
    });
    $('historyList').addEventListener('click', event => {
      const link = event.target.closest('[data-record]');
      if (link) {
        const entry = state.data.history.recent[Number(link.dataset.record)];
        recordId = entry.id;
        $('recordTitle').textContent = entry.label + ' · 明细';
        $('recordSearch').value = '';
        showModal('historyModal');
        loadRecord(0);
      }
      const button = event.target.closest('[data-undo]');
      if (button) confirmUndo(state.data.history.recent[Number(button.dataset.undo)]);
    });
    $('recordPrev').addEventListener('click', () => loadRecord(recordPage - 1));
    $('recordNext').addEventListener('click', () => loadRecord(recordPage + 1));
    $('recordSearch').addEventListener('input', () => {
      clearTimeout(recordTimer);
      recordTimer = setTimeout(() => loadRecord(0), 160);
    });
    $('recordFolder').addEventListener('click', async () => {
      try { await api('/api/history-folder', {id: recordId}); }
      catch (error) { toast('error', '无法打开文件夹', error.message); }
    });
    $('fileList').addEventListener('click', (event) => {
      if (event.target.matches('.file-select')) return;
      const revealBtn = event.target.closest('[data-reveal]');
      if (revealBtn) {
        event.stopPropagation();
        reveal(revealBtn.dataset.reveal);
        return;
      }
      const row = event.target.closest('.file-row');
      if (row) openPreview(row.dataset.path);
    });
    $('fileList').addEventListener('keydown', (event) => {
      if (event.key !== 'Enter' && event.key !== ' ') return;
      if (event.target.closest('button,input')) return;
      const row = event.target.closest('.file-row');
      if (!row) return;
      event.preventDefault();
      openPreview(row.dataset.path);
    });
    $('fileList').addEventListener('load', (event) => {
      if (event.target.tagName === 'IMG') event.target.classList.add('loaded');
    }, true);
    $('fileList').addEventListener('error', (event) => {
      if (event.target.tagName === 'IMG') event.target.remove();
    }, true);

    $('folderList').addEventListener('click', (event) => {
      const openBtn = event.target.closest('[data-open-folder]');
      if (openBtn) {
        event.stopPropagation();
        openItem(openBtn.dataset.openFolder);
        return;
      }
      const row = event.target.closest('.folder-row');
      if (row) toggleFolder(row.dataset.folder);
    });
    $('folderList').addEventListener('keydown', (event) => {
      if (event.key !== 'Enter' && event.key !== ' ') return;
      if (event.target.closest('button,input')) return;
      const row = event.target.closest('.folder-row');
      if (!row) return;
      event.preventDefault();
      toggleFolder(row.dataset.folder);
    });

    $('recentDests').addEventListener('click', (event) => {
      const chip = event.target.closest('[data-dest]');
      if (!chip) return;
      state.dest = chip.dataset.dest;
      renderDestination();
    });

    $('destPicker').addEventListener('click', async () => {
      const label = $('destPicker').querySelector('.btn');
      const old = label.textContent;
      label.textContent = '选择中…';
      $('destPicker').disabled = true;
      try {
        const picked = await api('/api/pick-folder', { initial: state.dest || state.data.desktop });
        if (picked.path) {
          state.dest = picked.path;
          renderDestination();
        }
      } catch (err) {
        toast('error', '选择文件夹失败', err.message);
      } finally {
        label.textContent = old;
        $('destPicker').disabled = false;
      }
    });

    $('openTarget').addEventListener('click', () => openItem(state.data.target));
    $('dupScan').addEventListener('click', scanDuplicates);
    $('dupMove').addEventListener('click', confirmDuplicates);
    $('dupPrev').addEventListener('click', () => { dup.page--; renderDuplicates(); });
    $('dupNext').addEventListener('click', () => { dup.page++; renderDuplicates(); });
    $('dupList').addEventListener('click', event => {
      const button = event.target.closest('[data-locate]');
      if (button) reveal(dup.rows[button.dataset.locate].file.path);
    });
    $('dupList').addEventListener('change', event => {
      if (!event.target.matches('[data-duplicate]')) return;
      const {group, file} = dup.rows[event.target.dataset.duplicate];
      if (event.target.checked) {
        const hasKeeper = dup.groups[group].some(f => f !== file && !dup.chosen.has(f.id));
        if (!hasKeeper) {
          event.target.checked = false;
          toast('info', '每组至少保留一份', '取消勾选同组中的另一项，再选择此文件。');
          return;
        }
        dup.chosen.add(file.id);
      } else dup.chosen.delete(file.id);
      $('dupMove').disabled = !dup.chosen.size;
      $('dupCount').textContent = '已选 ' + dup.chosen.size + ' 项';
    });
    $('organizeBtn').addEventListener('click', confirmOrganize);
    $('moveFoldersBtn').addEventListener('click', confirmMoveFolders);
    $('undoBtn').addEventListener('click', () => confirmUndo());
    $('refreshBtn').addEventListener('click', () => loadState());
    $('targetBtn').addEventListener('click', () => changeTarget(state.data.target));
    $('settingsTargetBtn').addEventListener('click', () => changeTarget(state.data.target));

    $('ruleForm').addEventListener('submit', event => {
      event.preventDefault();
      const rules = new Map(Object.entries(state.data.settings.rules));
      const names = $('ruleExt').value.trim().split(/[，,;；\s]+/).filter(Boolean);
      if (!names.length) return;
      for (const name of names) rules.set(name.replace(/^\./,'').toLowerCase(), $('ruleCat').value);
      saveRules(Object.fromEntries(rules));
    });
    $('ruleList').addEventListener('click', event => {
      const btn = event.target.closest('button[data-ext]');
      if (!btn) return;
      const rules = {...state.data.settings.rules};
      delete rules[btn.dataset.ext];
      saveRules(rules);
    });
    $('settingsBtn').addEventListener('click', () => {
      $('settingsTargetPath').textContent = state.data.target;
      $('publicToggle').checked = !!state.data.settings.include_public;
      showModal('settingsModal');
    });

    $('publicToggle').addEventListener('change', async (event) => {
      const value = event.target.checked;
      try {
        await api('/api/settings', { include_public: value });
        await loadState();
        toast('info', value ? '已包含公共桌面' : '已隐藏公共桌面', value ? '公共桌面的图标也会参与整理' : '');
      } catch (err) {
        event.target.checked = !value;
        toast('error', '设置失败', err.message);
      }
    });

    $('quitBtn').addEventListener('click', () => {
      closeModal('settingsModal');
      askConfirm({
        title: '退出桌面整理？',
        body: '<p>本地服务会停止，正在进行的操作会中断。之后重新双击「启动桌面整理」即可再次使用。</p>',
        okText: '退出',
        danger: true,
        icon: '#i-power',
        onConfirm: quitApp
      });
    });

    $('confirmOk').addEventListener('click', async () => {
      const handler = state.confirmHandler;
      if (!handler) return;
      const btn = $('confirmOk');
      const old = btn.textContent;
      btn.disabled = true;
      btn.textContent = '处理中…';
      try {
        await handler();
        closeModal('confirmModal');
      } catch (err) {
        toast('error', '操作失败', err.message, 6000);
      } finally {
        btn.disabled = false;
        btn.textContent = old;
      }
    });

    document.querySelectorAll('[data-close]').forEach((btn) => {
      btn.addEventListener('click', () => closeModal(btn.dataset.close));
    });
    document.querySelectorAll('.modal-backdrop').forEach((backdrop) => {
      backdrop.addEventListener('click', (event) => {
        if (event.target === backdrop) closeModal(backdrop.id);
      });
    });

    $('previewOpen').addEventListener('click', () => {
      if (state.previewPath) openItem(state.previewPath);
    });
    $('previewReveal').addEventListener('click', () => {
      if (state.previewPath) reveal(state.previewPath);
    });

    $('desktopPath').addEventListener('click', () => openItem(state.data.desktop));

    document.addEventListener('keydown', (event) => {
      if (event.ctrlKey && event.key.toLowerCase() === 'f' && !anyModalOpen()) {
        event.preventDefault();
        switchTab('files');
        $('searchFiles').select();
        return;
      }
      if (event.key !== 'Escape' || state.busy) return;
      const order = ['resultModal', 'historyModal', 'previewModal', 'confirmModal', 'settingsModal'];
      const open = order.find((id) => !$(id).hidden);
      if (open) closeModal(open);
    });
    window.addEventListener('resize', () => { renderTabGlow(); renderSchemeSlider(); });
  }

  function toggleFolder(path) {
    if (state.folderSelected.has(path)) state.folderSelected.delete(path);
    else state.folderSelected.add(path);
    const row = document.querySelector('.folder-row[data-folder="' + CSS.escape(path) + '"]');
    if (row) {
      const on = state.folderSelected.has(path);
      row.classList.toggle('selected', on);
      row.setAttribute('aria-checked', String(on));
    }
    renderDestination();
  }

  bind();
  loadState(true);
  // Standalone --no-browser servers have an explicit lifetime, no heartbeat needed.
  fetch('/api/health').then(r => r.json()).then(info => {
    if (!info.idleExit) return;
    const timer = setInterval(() => {
      fetch('/api/health', {cache:'no-store'}).catch(() => {
        clearInterval(timer);
        toast('info', '整理中心已断开', '请从桌面组件重新打开。');
      });
    }, 45000);
  }).catch(() => {});
})();
