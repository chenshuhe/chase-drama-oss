/* ============================================================
 * app-core.js — 共享数据层（不含任何样式与页面结构）
 *
 * 两套新主题（editorial / cards）只负责「长什么样」：
 *   - 通过 Chase.on('shows'|'folders'|'logs'|'settings'|'status'|'health'|'search'|'tick', fn)
 *     订阅数据变化并自行渲染 DOM；
 *   - 通过 Chase.xxx() 调用后端动作。
 * 数据获取、定时刷新、错误提示、登录跳转在这里统一处理。
 * ============================================================ */
(function () {
  'use strict';

  var listeners = {};
  var C = {
    data: {
      shows: [], folders: [], logs: [], groups: [], jobs: [], jobCounts: {},
      status: {}, health: null, search: null, auth: { enabled: false, logged_in: false }
    },
    PLAT: { quark: '夸克', aliyun: '阿里', '115': '115', baidu: '百度', unknown: '其它' }
  };

  /* ---------------- 基础工具 ---------------- */
  C.esc = function (s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  };
  C.$ = function (id) { return document.getElementById(id); };

  var toastEl = null, toastTimer = null;
  C.toast = function (msg, isErr) {
    if (!toastEl) {
      toastEl = document.createElement('div');
      toastEl.id = 'chaseToast';
      toastEl.setAttribute('role', 'status');
      toastEl.style.cssText = 'position:fixed;left:50%;bottom:28px;transform:translateX(-50%) translateY(12px);'
        + 'z-index:9999;padding:11px 20px;border-radius:8px;font:14px/1.5 system-ui,sans-serif;'
        + 'background:#20242a;color:#fff;box-shadow:0 8px 30px rgba(0,0,0,.22);'
        + 'opacity:0;pointer-events:none;transition:opacity .22s,transform .22s;max-width:82vw';
      document.body.appendChild(toastEl);
    }
    toastEl.textContent = msg;
    toastEl.style.background = isErr ? '#b3261e' : '#20242a';
    toastEl.style.opacity = '1';
    toastEl.style.transform = 'translateX(-50%) translateY(0)';
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      toastEl.style.opacity = '0';
      toastEl.style.transform = 'translateX(-50%) translateY(12px)';
    }, 3200);
  };

  C.api = async function (url, opts) {
    var r = await fetch(url, opts);
    var data = {};
    try { data = await r.json(); } catch (e) { /* 非 JSON 响应 */ }
    if (r.status === 401 && data.login) {
      location.href = '/login?next=' + encodeURIComponent(location.pathname);
      throw new Error('需要登录');
    }
    if (!r.ok || data.ok === false) throw new Error(data.msg || data.error || ('HTTP ' + r.status));
    return data;
  };
  C.json = function (body) {
    return { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) };
  };

  /* ---------------- 事件 ---------------- */
  C.on = function (evt, fn) {
    (listeners[evt] || (listeners[evt] = [])).push(fn);
    return C;
  };
  C.emit = function (evt, payload) {
    (listeners[evt] || []).forEach(function (fn) {
      try { fn(payload, C.data); } catch (e) { console.error('[render ' + evt + ']', e); }
    });
  };

  /* ---------------- 数据拉取 ---------------- */
  var loaders = {
    status: async function () {
      try {
        C.data.status = await C.api('/api/status');
        C.emit('status', C.data.status);
      } catch (e) { /* 状态栏失败不打断页面 */ }
    },
    shows: async function () {
      var d = await C.api('/api/shows');
      C.data.shows = d.shows || [];
      C.emit('shows', C.data.shows);
      try { C.data.state = d.state || {}; } catch (e) {}
    },
    folders: async function () {
      var d = await C.api('/api/sources');
      C.data.sources = d.sources || [];
      C.data.folders = C.data.sources;
      C.data.source_conflicts = d.conflicts || [];
      C.data.folder_running = !!d.running;
      C.emit('sources', C.data.sources);
      C.emit('folders', C.data.sources);
    },
    sources: async function () { return loaders.folders(); },
    logs: async function () {
      var d = await C.api('/api/logs');
      C.data.logs = d.logs || [];
      C.emit('logs', C.data.logs);
    },
    settings: async function () {
      var d = await C.api('/api/settings');
      C.data.groups = d.groups || [];
      C.emit('settings', C.data.groups);
    },
    health: async function () {
      var d = await C.api('/api/health/last');
      C.data.health = d.report || null;
      C.emit('health', C.data.health);
    },
    jobs: async function () {
      var d = await C.api('/api/jobs?limit=100');
      C.data.jobs = d.jobs || [];
      C.data.jobCounts = d.counts || {};
      C.data.jobCenterEnabled = !!d.enabled;
      C.data.maxWorkers = d.max_workers || C.data.status.max_workers || 0;
      C.emit('jobs', C.data.jobs);
    },
    auth: async function () {
      try {
        C.data.auth = await C.api('/api/auth/state');
        C.emit('auth', C.data.auth);
      } catch (e) {}
    }
  };

  C.refresh = async function (what) {
    var keys = what ? [].concat(what) : ['status', 'shows'];
    for (var i = 0; i < keys.length; i++) {
      var fn = loaders[keys[i]];
      if (!fn) continue;
      try { await fn(); }
      catch (e) { C.toast('加载 ' + keys[i] + ' 失败: ' + e.message, true); }
    }
  };
  C.all = function () { return C.refresh(['status', 'shows', 'folders', 'logs', 'settings', 'health', 'jobs', 'auth']); };

  /* ---------------- 倒计时（供主题展示） ---------------- */
  function parseTS(s) {
    if (!s) return null;
    var d = new Date(String(s).replace(' ', 'T'));
    return isNaN(d) ? null : d;
  }
  C.countdown = function (s) {
    if (!s.enabled) return { state: 'off', text: '已暂停', sub: '', pct: 0, due: null };
    var last = parseTS(s.last_sync);
    if (!last) return { state: 'new', text: '待首次同步', sub: '', pct: 0, due: null };
    var iv = Math.max(1, s.interval_min || 10) * 60000;
    var due = last.getTime() + iv, left = due - Date.now();
    var pct = Math.max(0, Math.min(1, (Date.now() - last.getTime()) / iv));
    if (left <= 0) return { state: 'due', text: '到点了', sub: '等待调度', pct: 1, due: due };
    var text;
    if (left >= 3600000) text = Math.round(left / 3600000) + ' 小时';
    else text = String(Math.floor(left / 60000)).padStart(2, '0') + ':'
              + String(Math.floor((left % 60000) / 1000)).padStart(2, '0');
    var hh = function (n) { return String(n).padStart(2, '0'); };
    var dd = new Date(due);
    return { state: 'wait', text: text, sub: '下次 ' + hh(dd.getHours()) + ':' + hh(dd.getMinutes()), pct: pct, due: due };
  };
  C.stateOf = function (s) {
    if (!s.enabled) return { key: 'off', text: '暂停' };
    if (!s.last_sync) return { key: 'off', text: '待同步' };
    if (String(s.last_msg || '').indexOf('失败') === 0) return { key: 'bad', text: '失败' };
    return { key: 'ok', text: '正常' };
  };

  /* ---------------- 动作：追剧 ---------------- */
  var acts = {
    addShow: async function (body) {
      var d = await C.api('/api/shows', C.json(body));
      C.toast('已加入，正在挂载并生成 strm…');
      await C.refresh(['shows', 'status']);
      return d;
    },
    syncOne: async function (id) {
      await C.api('/api/shows/' + id + '/sync', { method: 'POST' });
      C.toast('已开始同步');
    },
    syncAll: async function () {
      await C.api('/api/sync', { method: 'POST' });
      C.toast('已开始全部同步');
    },
    toggleShow: async function (id) {
      await C.api('/api/shows/' + id + '/toggle', { method: 'POST' });
      await C.refresh(['shows', 'status']);
    },
    delShow: async function (id) {
      await C.api('/api/shows/' + id, { method: 'DELETE' });
      C.toast('已移除订阅配置，外部资源保持不变');
      await C.refresh(['shows', 'status']);
    },
    setInterval: async function (id, minutes) {
      await C.api('/api/shows/' + id + '/interval', C.json({ interval_min: Number(minutes) }));
      await C.refresh('shows');
    },
    editInterval: async function (id, cur) {
      var v = prompt('自动同步间隔（分钟，1-1440）', cur);
      if (v === null) return;
      var n = parseInt(v, 10);
      if (!n || n < 1 || n > 1440) { C.toast('请输入 1-1440 的整数', true); return; }
      try {
        await C.setInterval(id, n);
        C.toast('已改为每 ' + n + ' 分钟同步');
      } catch (e) { C.toast(e.message, true); }
    },
    renew: async function (id) {
      var d = await C.api('/api/shows/' + id + '/renew', { method: 'POST' });
      C.toast((d && d.msg) || '已开始重新换源');
      await C.refresh('shows');
    },
    tidyShow: async function (id) {
      var d = await C.api('/api/shows/' + id + '/tidy', { method: 'POST' });
      C.toast((d && d.msg) || '已开始整理集名');
      await C.refresh('shows');
    },
    editShow: async function (id, body) {
      await C.api('/api/shows/' + id + '/edit', C.json(body));
      C.toast('已保存');
      await C.refresh(['shows', 'status']);
    },
    showSources: function (id) { return C.api('/api/shows/' + id + '/sources'); },
    discoverShowSources: async function (id) {
      var d = await C.api('/api/shows/' + id + '/sources/discover', { method: 'POST' });
      C.toast((d && d.msg) || (d && d.attached && d.attached.length ? '已补充 ' + d.attached.length + ' 个源' : '没有发现需要补充的季'));
      await C.refresh('shows');
      return d;
    },
    deleteShowSource: async function (id, srcid) {
      await C.api('/api/shows/' + id + '/sources/' + srcid, { method: 'DELETE' });
      await C.refresh('shows');
    },

    /* ---------------- 动作：媒体来源管理 ---------------- */
    syncSource: async function (id, forced) {
      var d = await C.api('/api/sources/' + id + '/sync', C.json({ forced: !!forced }));
      C.toast(d && d.dedup ? '该来源已有任务在进行中' : '已开始同步');
      await C.refresh('folders');
      return d;
    },
    syncSources: async function () {
      await C.api('/api/sources/sync', { method: 'POST' });
      C.toast('已开始同步全部来源');
      await C.refresh('folders');
    },
    toggleSource: async function (id, enabled) {
      await C.api('/api/sources/' + id + '/toggle', C.json({ enabled: !!enabled }));
      await C.refresh('folders');
    },
    setSourceInterval: async function (id, minutes) {
      await C.api('/api/sources/' + id + '/interval', C.json({ interval_min: Number(minutes) }));
      await C.refresh('folders');
    },
    saveSource: async function (body, id) {
      await C.api(id ? '/api/sources/' + id : '/api/sources/create', C.json(body));
      C.toast(id ? '已保存' : '已新增');
      await C.refresh('folders');
    },
    deleteSource: async function (id) {
      await C.api('/api/sources/' + id + '/delete', { method: 'POST' });
      C.toast('已删除来源配置（媒体文件保留）');
      await C.refresh('folders');
    },
    testSource: async function (idOrBody, body) {
      if (typeof idOrBody === 'number' || typeof idOrBody === 'string') {
        return await C.api('/api/sources/' + idOrBody + '/test', C.json(body || {}));
      }
      return await C.api('/api/sources/test', C.json({ source: idOrBody || {} }));
    },
    previewSource: async function (id) {
      return await C.api('/api/sources/' + id + '/preview', { method: 'POST' });
    },
    /* 旧动作名兼容 */
    syncFolder: function (id) { return C.syncSource(id); },
    syncFolders: function () { return C.syncSources(); },
    toggleFolder: function (id, enabled) { return C.toggleSource(id, enabled); },
    setFolderInterval: function (id, m) { return C.setSourceInterval(id, m); },
    saveFolder: function (body, id) { return C.saveSource(body, id); },
    deleteFolder: function (id) { return C.deleteSource(id); },

    /* ---------------- 动作：搜索 ---------------- */
    search: async function (kw, types) {
      var d = await C.api('/api/search?kw=' + encodeURIComponent(kw) + '&types=' + encodeURIComponent(types || 'quark,aliyun,115'));
      C.data.search = d;
      C.emit('search', d);
      return d;
    },

    /* ---------------- 动作：设置 / 主题 / 体检 ---------------- */
    saveSettings: async function (values) {
      var d = await C.api('/api/settings', C.json({ values: values }));
      if (d.reload) { location.reload(); return d; }
      C.toast('已保存，立即生效');
      await C.refresh(['settings', 'status']);
      return d;
    },
    testSettings: async function (target, values) {
      return await C.api('/api/settings/test', C.json({ target: target, values: values || {} }));
    },
    clearSetting: async function (key) {
      await C.api('/api/settings', C.json({ values: { [key]: null } }));
      C.toast('已清除，回落到环境变量或默认值');
      await C.refresh('settings');
    },
    switchTheme: async function (theme) {
      await C.api('/api/theme', C.json({ theme: theme }));
      location.reload();
    },
    runHealth: async function () {
      await C.api('/api/health/check', { method: 'POST' });
      C.toast('体检已开始，检查 + 自动修复可能需要几分钟…');
    },
    cancelJob: async function (id) {
      await C.api('/api/jobs/' + encodeURIComponent(id) + '/cancel', C.json({}));
      C.toast('已请求取消任务');
      await C.refresh('jobs');
    },
    retryJob: async function (id) {
      await C.api('/api/jobs/' + encodeURIComponent(id) + '/retry', C.json({}));
      C.toast('已重新排队');
      await C.refresh('jobs');
    },
    logout: function () { location.href = '/logout'; }
  };
  Object.keys(acts).forEach(function (k) { C[k] = acts[k]; });

  /* ---------------- 媒体来源文案（三套主题共用） ---------------- */
  C.sourceTypeLabel = function (t) { return t === 'local' ? '本地目录' : 'Alist'; };
  C.testResultText = function (d) {
    if (!d) return '测试失败';
    var lines = [(d.ok ? '✓ ' : '✗ ') + (d.msg || '')];
    if (d.source_type === 'local') {
      lines.push('目录存在: ' + (d.exists ? '是' : '否') + '，可读: ' + (d.readable ? '是' : '否')
        + '，可写: ' + (d.writable ? '是' : '否'));
      lines.push('视频文件: ' + (d.video_count || 0) + ' 个，失败目录: ' + ((d.failed_dirs || []).length) + ' 个');
    }
    if (d.emby) lines.push('Emby: ' + (d.emby.ok ? '✓ ' : '✗ ') + (d.emby.msg || ''));
    return lines.join('\n');
  };
  C.previewText = function (d) {
    if (!d || !d.ok) return (d && d.msg) || '预览失败';
    var sc = d.scan || {};
    var lines = [
      '预扫描 / 试运行（不会写入、覆盖、删除任何文件，也不更新快照）',
      '来源: ' + d.source.name + '（' + C.sourceTypeLabel(d.source.source_type) + '）',
      '扫描: 目录 ' + (sc.scanned_dirs || 0) + ' 个 / 文件 ' + d.total + ' 个 / 完整=' + (d.complete ? '是' : '否'),
      '增量: 新增 ' + d.new + ' / 变更 ' + d.changed + ' / 缺失 ' + d.missing,
      '解析条目: ' + d.entries + '，无法识别集数: ' + (d.unresolved || 0) + '，同来源重复: ' + (d.duplicates || 0),
      '可能未匹配: ' + (d.unmatched_count || 0) + ((d.unmatched && d.unmatched.length) ? '（' + d.unmatched.slice(0, 5).join('、') + '）' : ''),
      '将生成: ' + (d.will_generate_strm || 0) + ' 个 STRM / ' + (d.will_generate_nfo || 0) + ' 个 NFO',
      '不会复制、移动、重命名或删除任何原始视频；不会自动删除其他来源的文件'
    ];
    if (sc.failed_dirs && sc.failed_dirs.length) lines.push('失败目录: ' + sc.failed_dirs.slice(0, 3).join('; '));
    if (sc.errors && sc.errors.length) lines.push('扫描错误: ' + sc.errors.slice(0, 3).join('; '));
    return lines.join('\n');
  };

  /* ---------------- 设置字段读写（两套主题共用逻辑，UI 自行绘制） ---------------- */
  C.fieldValue = function (f) {
    var el = C.$('sf_' + f.key);
    if (!el) return undefined;
    if (f.type === 'bool') return el.checked ? '1' : '0';
    if (f.type === 'list') return JSON.stringify(Array.prototype.map.call(el.querySelectorAll('input'), function (i) { return i.value.trim(); }).filter(Boolean));
    if (f.type === 'json') {
      var v = (el.value || '').trim() || '[]';
      try { JSON.parse(v); } catch (e) { throw new Error(f.label + ' 不是合法 JSON'); }
      return v;
    }
    return (el.value || '').trim();
  };
  C.collectSettings = function () {
    var values = {};
    (C.data.groups || []).forEach(function (g) {
      (g.fields || []).forEach(function (f) {
        var v = C.fieldValue(f);
        if (v === undefined) return;
        if (f.secret && v === '') return;  // 密钥留空表示不修改
        values[f.key] = v;
      });
    });
    return values;
  };
  C.fillListField = function (f) {
    var el = C.$('sf_' + f.key);
    if (!el || f.type !== 'list') return;
    var arr = [];
    try { arr = JSON.parse(f.value || '[]'); } catch (e) {}
    if (!Array.isArray(arr)) arr = [];
    el.innerHTML = '';
    arr.forEach(function (u) { C.addListRow(el, u); });
  };
  C.addListRow = function (box, u) {
    var row = document.createElement('div');
    row.className = 'list-row';
    row.innerHTML = '<input type="text" value="' + C.esc(u || '') + '" placeholder="http://host:port">'
      + '<button type="button" class="list-del" aria-label="删除这一条" onclick="this.parentNode.remove()">✕</button>';
    box.appendChild(row);
  };

  /* ---------------- 下拉菜单：点击外部 / ESC 收起 ---------------- */
  C.positionMenu = function (d) {
    if (!d || !d.open) return;
    var sum = d.querySelector('summary'), menu = d.querySelector('.menu');
    if (!sum || !menu) return;
    var r = sum.getBoundingClientRect();
    menu.style.position = 'fixed';
    menu.style.top = (r.bottom + 6) + 'px';
    menu.style.right = Math.max(8, window.innerWidth - r.right) + 'px';
    menu.style.left = 'auto';
  };
  C.bindMenuDismiss = function () {
    document.addEventListener('click', function (e) {
      document.querySelectorAll('details.more[open]').forEach(function (d) {
        if (!d.contains(e.target)) d.removeAttribute('open');
      });
      var btn = e.target.closest && e.target.closest('.menu button');
      if (btn) {
        var d2 = btn.closest('details.more');
        if (d2) d2.removeAttribute('open');
      }
    });
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') {
        document.querySelectorAll('details.more[open]').forEach(function (d) { d.removeAttribute('open'); });
      }
    });
    document.addEventListener('toggle', function (e) {
      var d = e.target;
      if (d && d.matches && d.matches('details.more') && d.open) {
        document.querySelectorAll('details.more[open]').forEach(function (x) {
          if (x !== d) x.removeAttribute('open');
        });
        C.positionMenu(d);
      }
    }, true);
    window.addEventListener('resize', function () {
      document.querySelectorAll('details.more[open]').forEach(function (d) { C.positionMenu(d); });
    });
    window.addEventListener('scroll', function () {
      document.querySelectorAll('details.more[open]').forEach(function (d) { d.removeAttribute('open'); });
    }, true);
  };

  /* ---------------- 定时刷新 ---------------- */
  C.start = function (opts) {
    opts = opts || {};
    C.refresh(['status', 'shows', 'jobs', 'auth']);
    setInterval(function () { C.emit('tick', C.data); }, 1000);
    setInterval(function () {
      if (document.visibilityState === 'hidden') return;
      C.refresh('jobs');
    }, 5000);
    setInterval(function () {
      if (document.querySelector('#showRows details.more[open]')) return;
      C.refresh(['shows', 'status']);
      if (opts.foldersWhenVisible) {
        var el = C.$('tab-folders') || C.$('pane-folders');
        if (el && el.style.display !== 'none') C.refresh('folders');
      }
    }, 10000);
  };

  window.Chase = C;
})();
