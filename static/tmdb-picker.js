/* Shared TMDB picker: search, then a folder-like tree for whole project / seasons / episodes. */
(function () {
  'use strict';

  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (c) {
      return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
    });
  }

  function seasonLabel(sn) {
    return Number(sn) === 0 ? '特别篇' : '第 ' + Number(sn) + ' 季';
  }

  function toList(value) {
    if (Array.isArray(value)) return value;
    if (typeof value === 'string' && value.trim()) {
      try {
        var parsed = JSON.parse(value);
        return Array.isArray(parsed) ? parsed : [];
      } catch (e) { return []; }
    }
    return [];
  }

  function toMap(value) {
    if (value && typeof value === 'object' && !Array.isArray(value)) return value;
    if (typeof value === 'string' && value.trim()) {
      try {
        var parsed = JSON.parse(value);
        return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
      } catch (e) { return {}; }
    }
    return {};
  }

  function normalizeSelection(raw) {
    var seasons = [];
    toList(raw && raw.seasons).forEach(function (value) {
      var n = Number(value);
      if (Number.isInteger(n) && n >= 0 && n <= 99 && seasons.indexOf(n) < 0) seasons.push(n);
    });
    seasons.sort(function (a, b) { return a - b; });
    var episodes = {};
    var src = (raw && raw.episodes) || {};
    Object.keys(src).forEach(function (key) {
      var sn = Number(key);
      if (!Number.isInteger(sn) || sn < 0 || sn > 99 || seasons.indexOf(sn) >= 0) return;
      var eps = [];
      toList(src[key]).forEach(function (value) {
        var n = Number(value);
        if (Number.isInteger(n) && n >= 1 && eps.indexOf(n) < 0) eps.push(n);
      });
      eps.sort(function (a, b) { return a - b; });
      if (eps.length) episodes[sn] = eps;
    });
    // Preserve an explicit empty selection (user unchecked "all" before
    // choosing a season/episode). Only infer "all" when the caller did not
    // provide an all flag.
    var inferredAll = !seasons.length && !Object.keys(episodes).length;
    var all = raw && typeof raw.all === 'boolean' ? raw.all : inferredAll;
    return { all: all, seasons: all ? [] : seasons, episodes: all ? {} : episodes };
  }

  function hasEpisodes(sel) {
    return Object.keys(sel.episodes || {}).some(function (k) { return (sel.episodes[k] || []).length; });
  }

  function selectionText(sel) {
    if (!sel || sel.all) return '全项目（所有季与集，含新季）';
    var parts = [];
    if (sel.seasons.length) {
      parts.push(sel.seasons.map(seasonLabel).join('、') + '（整季）');
    }
    Object.keys(sel.episodes).map(Number).sort(function (a, b) { return a - b; }).forEach(function (sn) {
      var eps = (sel.episodes[sn] || []).slice().sort(function (a, b) { return a - b; });
      if (!eps.length) return;
      var shown = eps.slice(0, 5).map(function (n) { return '第 ' + n + ' 集'; }).join('、');
      parts.push(seasonLabel(sn) + ' ' + shown + (eps.length > 5 ? ' 等 ' + eps.length + ' 集' : ''));
    });
    return parts.join('；') || '未选择';
  }

  function selectionFromShow(show) {
    if (show && show.tmdb_selection) return normalizeSelection(show.tmdb_selection);
    var seasons = toList(show && show.tmdb_seasons);
    var episodes = toMap(show && show.tmdb_episodes);
    if (!seasons.length && !Object.keys(episodes).length) {
      var legacy = show && show.tmdb_season;
      if (legacy !== null && legacy !== undefined && legacy !== '') seasons = [legacy];
    }
    return normalizeSelection({ all: !seasons.length && !Object.keys(episodes).length,
      seasons: seasons, episodes: episodes });
  }

  function readStatus(el) {
    if (!el) return normalizeSelection({ all: true, seasons: [], episodes: {} });
    var seasons = toList(el.dataset.tmdbSeasons);
    var episodes = toMap(el.dataset.tmdbEpisodes);
    if (!seasons.length && !Object.keys(episodes).length) {
      var legacy = el.dataset.tmdbSeason;
      if (legacy !== undefined && legacy !== '') seasons = [legacy];
    }
    return normalizeSelection({ all: !seasons.length && !Object.keys(episodes).length,
      seasons: seasons, episodes: episodes });
  }

  function payload(el) {
    var id = Number((el && el.dataset.tmdbId) || 0) || null;
    var sel = readStatus(el);
    if (!id) return { tmdb_id: null, tmdb_season: null, tmdb_seasons: [], tmdb_episodes: {} };
    if (sel.all) return { tmdb_id: id, tmdb_season: null, tmdb_seasons: [], tmdb_episodes: {} };
    var legacy = sel.seasons.length === 1 && !hasEpisodes(sel) ? sel.seasons[0] : null;
    return { tmdb_id: id, tmdb_season: legacy, tmdb_seasons: sel.seasons, tmdb_episodes: sel.episodes };
  }

  function applyStatusFromShow(el, show) {
    if (!el || !show) return;
    var sel = selectionFromShow(show);
    el.dataset.tmdbId = show.tmdb_id ? String(show.tmdb_id) : '';
    el.dataset.tmdbSeasons = JSON.stringify(sel.seasons);
    el.dataset.tmdbEpisodes = JSON.stringify(sel.episodes);
    el.dataset.tmdbSeason = (!sel.all && sel.seasons.length === 1 && !hasEpisodes(sel)) ? String(sel.seasons[0]) : '';
    if (!show.tmdb_id) {
      el.textContent = '';
      return;
    }
    var name = show.name || show.tmdb_name || '';
    var year = show.year ? '（' + show.year + '）' : '';
    el.textContent = '已匹配：' + name + year + ((show.kind || 'tv') === 'movie' ? '' : ' · ' + selectionText(sel));
  }

  function create(options) {
    options = options || {};
    var body = document.getElementById(options.bodyId || 'tmdbPickBody');
    var foot = document.getElementById(options.footId || 'tmdbPickFoot');
    var kwInput = document.getElementById(options.kwId || 'tmdbPickKw');
    var subEl = document.getElementById(options.subId || 'tmdbPickSub');
    var state = null;

    function api(url) { return options.api(url); }
    function toast(msg, err) { if (options.toast) options.toast(msg, err); }
    function statusEl(prefix) { return document.getElementById((prefix === 'edit' ? options.editStatusId : options.addStatusId) || (prefix === 'edit' ? 'edTmdbStatus' : 'addTmdbStatus')); }
    function inputEl(prefix) { return document.getElementById((prefix === 'edit' ? options.editInputId : options.addInputId) || (prefix === 'edit' ? 'edName' : 'addName')); }
    function kindFor(prefix) {
      if (options.getKind) return options.getKind(prefix) || 'tv';
      var el = document.getElementById('addKind');
      return (prefix === 'edit' ? 'tv' : ((el && el.value) || 'tv'));
    }
    function openModal() { if (options.openModal) options.openModal(); }
    function closeModal() { if (options.closeModal) options.closeModal(); }

    function poster(item) {
      if (item && item.poster) {
        var src = String(item.poster).indexOf('http') === 0 ? item.poster : 'https://image.tmdb.org/t/p/w185' + item.poster;
        return '<img class="tmdb-poster" src="' + esc(src) + '" alt="" loading="lazy">';
      }
      return '<div class="tmdb-poster tmdb-poster-ph">' + esc(((item && item.name) || '?').slice(0, 1)) + '</div>';
    }

    function renderResults() {
      if (!state.items.length) {
        body.innerHTML = '<div class="tmdb-empty">没有找到结果，换个关键词试试</div>';
        if (foot) foot.innerHTML = '';
        return;
      }
      body.innerHTML = state.items.map(function (it) {
        var id = Number(it.id) || 0;
        var rec = state.recommended && Number(state.recommended.id) === id;
        var meta = [it.year, it.score ? '★ ' + it.score : ''].filter(Boolean).join(' · ');
        return '<button type="button" class="tmdb-result" data-tp-result="' + id + '">' +
          poster(it) + '<span class="tmdb-result-main"><span class="tmdb-title-row"><strong>' +
          esc(it.name || '') + '</strong>' + (rec ? '<span class="tmdb-badge">推荐</span>' : '') +
          '</span><span class="tmdb-meta">' + esc(meta || 'TMDB') + '</span><span class="tmdb-overview">' +
          esc(it.overview || '暂无简介') + '</span><span class="tmdb-pick-hint">' +
          (state.kind === 'tv' ? '打开季与集 →' : '点击选择') + '</span></span></button>';
      }).join('');
      if (foot) foot.innerHTML = '';
    }

    function renderFoot() {
      if (!foot) return;
      if (!state.series) { foot.innerHTML = ''; return; }
      var canApply = state.sel.all || state.sel.seasons.length || hasEpisodes(state.sel);
      foot.innerHTML = '<div class="tp-foot"><div class="tp-summary">' + esc(selectionText(state.sel)) +
        '</div><div class="tp-actions"><button type="button" class="tp-btn" data-tp-cancel>取消</button>' +
        '<button type="button" class="tp-btn tp-btn-primary" data-tp-apply' +
        (canApply ? '' : ' disabled') + '>应用选择</button></div></div>';
    }

    function episodeRows(sn) {
      var data = state.seasonData[sn];
      if (data === undefined || data === 'loading') return '<div class="tp-note">正在加载分集…</div>';
      if (data && data.error) return '<div class="tp-note tp-error">' + esc(data.error) + '</div>';
      var eps = Array.isArray(data) ? data : [];
      if (!eps.length) return '<div class="tp-note">TMDB 暂未提供这一季的分集信息</div>';
      var full = state.sel.all || state.sel.seasons.indexOf(sn) >= 0;
      var picked = (state.sel.episodes[sn] || []);
      return eps.map(function (ep) {
        var num = Number(ep.episode_number) || 0;
        var checked = full || picked.indexOf(num) >= 0;
        return '<label class="tp-ep"><input class="tp-check" type="checkbox" data-tp-ep="' + num +
          '" data-tp-season="' + sn + '"' + (checked ? ' checked' : '') +
          (state.sel.all ? ' disabled' : (full ? ' disabled' : '')) + '><span class="tp-ep-num">第 ' + num +
          ' 集</span><span class="tp-ep-name">' + esc(ep.name || ('第 ' + num + ' 集')) + '</span></label>';
      }).join('');
    }

    function renderSeries() {
      var series = state.series;
      if (!series) return renderResults();
      var seasons = (series.seasons || []).slice().sort(function (a, b) { return Number(a.season_number) - Number(b.season_number); });
      var meta = [series.year, series.number_of_seasons ? series.number_of_seasons + ' 季' : '',
        series.score ? '★ ' + series.score : ''].filter(Boolean).join(' · ');
      var html = '<button type="button" class="tmdb-back" data-tp-back>← 返回搜索结果</button>' +
        '<div class="tmdb-detail">' + poster(series) + '<div class="tmdb-detail-main"><h4>' + esc(series.name || '') +
        '</h4><div class="tmdb-meta">' + esc(meta || 'TMDB') + '</div><div class="tmdb-overview">' +
        esc(series.overview || '暂无简介') + '</div></div></div>' +
        '<div class="tp-tree"><label class="tp-all"><input class="tp-check" type="checkbox" data-tp-all' +
        (state.sel.all ? ' checked' : '') + '><span class="tp-all-main"><b>全项目（所有季与集）</b>' +
        '<small>同步整部剧的全部季，之后新出的季也会自动跟上</small></span></label><div class="tp-tree-list">';
      seasons.forEach(function (item) {
        var sn = Number(item.season_number);
        if (!Number.isInteger(sn) || sn < 0) return;
        var full = state.sel.all || state.sel.seasons.indexOf(sn) >= 0;
        var picked = state.sel.episodes[sn] || [];
        var partial = !full && picked.length > 0;
        var expanded = !!state.expanded[sn];
        var sub = [item.episode_count ? item.episode_count + ' 集' : '',
          item.air_date ? String(item.air_date).slice(0, 4) : ''].filter(Boolean).join(' · ');
        var nameLine = (item.name && item.name !== seasonLabel(sn)) ? item.name + (sub ? ' · ' + sub : '') : sub;
        html += '<div class="tp-season' + ((full || partial || state.sel.all) ? ' has-selection' : '') + '">' +
          '<div class="tp-season-head"><button type="button" class="tp-chevron" data-tp-expand="' + sn +
          '" aria-expanded="' + (expanded ? 'true' : 'false') + '" aria-label="展开' + esc(seasonLabel(sn)) + '分集">▶</button>' +
          '<label class="tp-season-label"><input class="tp-check" type="checkbox" data-tp-season-check="' + sn + '"' +
          (full ? ' checked' : '') + (state.sel.all ? ' disabled' : '') +
          (partial ? ' data-tp-indeterminate' : '') + '><span class="tp-season-copy"><span class="tp-season-title">' +
          esc(seasonLabel(sn)) + (full ? '<span class="tp-picked">整季</span>' : (partial ? '<span class="tp-picked">' + picked.length + ' 集</span>' : '')) +
          '</span><span class="tp-season-sub">' + esc(nameLine || '') + '</span></span></label></div>' +
          (expanded ? '<div class="tp-eps">' + episodeRows(sn) + '</div>' : '') + '</div>';
      });
      if (!seasons.length) html += '<div class="tp-note">TMDB 暂未提供季信息，只能选择全项目</div>';
      html += '</div></div>';
      body.innerHTML = html;
      body.querySelectorAll('[data-tp-indeterminate]').forEach(function (el) { el.indeterminate = true; });
      renderFoot();
    }

    function render() { if (state && state.series) renderSeries(); else if (state) renderResults(); }

    async function loadSeason(sn) {
      if (state.seasonData[sn] !== undefined) return;
      state.seasonData[sn] = 'loading';
      renderSeries();
      try {
        var d = await api('/api/tmdb/series/' + Number(state.series.id) + '/season/' + Number(sn));
        state.seasonData[sn] = d.episodes || [];
      } catch (e) {
        state.seasonData[sn] = { error: e.message || '分集加载失败' };
      }
      renderSeries();
    }

    async function search() {
      if (!state) return;
      var kw = (kwInput && kwInput.value || '').trim();
      if (!kw) {
        body.innerHTML = '<div class="tmdb-empty">输入剧名后再搜索</div>';
        if (foot) foot.innerHTML = '';
        return;
      }
      state.series = null;
      state.expanded = {};
      state.seasonData = {};
      body.innerHTML = '<div class="tmdb-empty">正在搜索 TMDB…</div>';
      if (foot) foot.innerHTML = '';
      try {
        var d = await api('/api/tmdb/candidates?kw=' + encodeURIComponent(kw) + '&kind=' + encodeURIComponent(state.kind));
        if (!state) return;
        state.items = d.items || [];
        state.recommended = d.recommended || null;
        renderResults();
      } catch (e) {
        body.innerHTML = '<div class="tmdb-empty">' + esc(e.message || 'TMDB 搜索失败') + '</div>';
      }
    }

    async function openSeries(id) {
      if (!state) return;
      var item = state.items.find(function (x) { return Number(x.id) === Number(id); });
      if (!item) return;
      if (state.kind !== 'tv') {
        applySeries(item, { all: true, seasons: [], episodes: {} });
        return;
      }
      var target = statusEl(state.prefix);
      var same = Number((target && target.dataset.tmdbId) || 0) === Number(item.id);
      state.series = null;
      body.innerHTML = '<div class="tmdb-empty">正在载入「' + esc(item.name || '') + '」的季列表…</div>';
      if (foot) foot.innerHTML = '';
      try {
        var d = await api('/api/tmdb/series/' + Number(id));
        if (!state) return;
        state.series = d.item || null;
        if (!state.series) throw new Error('TMDB 未返回剧集详情');
        state.sel = same ? readStatus(target) : normalizeSelection({ all: true, seasons: [], episodes: {} });
        state.expanded = {};
        state.seasonData = {};
        renderSeries();
      } catch (e) {
        body.innerHTML = '<div class="tmdb-empty">' + esc(e.message || '季列表加载失败') + '</div>' +
          '<button type="button" class="tmdb-back" data-tp-back>← 返回搜索结果</button>';
      }
    }

    function applySeries(series, sel) {
      if (!series || !series.id) return;
      var status = statusEl(state.prefix);
      var input = inputEl(state.prefix);
      if (!status) return;
      sel = normalizeSelection(sel);
      var seasons = sel.all ? [] : sel.seasons;
      var episodes = sel.all ? {} : sel.episodes;
      var legacy = (!sel.all && seasons.length === 1 && !hasEpisodes(sel)) ? String(seasons[0]) : '';
      if (input) input.value = series.name || '';
      status.dataset.tmdbId = String(series.id);
      status.dataset.tmdbSeasons = JSON.stringify(seasons);
      status.dataset.tmdbEpisodes = JSON.stringify(episodes);
      status.dataset.tmdbSeason = legacy;
      var year = series.year ? '（' + series.year + '）' : '';
      status.textContent = '已匹配：' + (series.name || '') + year +
        (state.kind === 'tv' ? ' · ' + selectionText(sel) : '');
      closeModal();
      if (input) setTimeout(function () { input.focus(); }, 30);
    }

    async function openMatch(prefix, query, kind) {
      if (!query) { toast('先填一个标题再匹配', true); return; }
      state = {
        prefix: prefix || 'add',
        kind: kind || kindFor(prefix),
        items: [], recommended: null, series: null,
        sel: normalizeSelection({ all: true, seasons: [], episodes: {} }),
        expanded: {}, seasonData: {}
      };
      if (kwInput) kwInput.value = query;
      if (subEl) subEl.textContent = state.kind === 'tv' ? '选择剧集后，展开季与集进行勾选' : '选择要匹配的电影';
      if (body) body.innerHTML = '<div class="tmdb-empty">正在搜索 TMDB…</div>';
      if (foot) foot.innerHTML = '';
      openModal();
      if (kwInput) setTimeout(function () { kwInput.focus(); }, 30);
      await search();
    }

    function close() { closeModal(); }

    function clear(prefix) {
      var el = statusEl(prefix || (state && state.prefix) || 'add');
      if (!el) return;
      delete el.dataset.tmdbId;
      delete el.dataset.tmdbSeason;
      delete el.dataset.tmdbSeasons;
      delete el.dataset.tmdbEpisodes;
      el.textContent = '';
    }

    // One listener per picker instance, delegated to the modal body.
    if (body) {
      body.addEventListener('click', function (event) {
        if (!state) return;
        var result = event.target.closest('[data-tp-result]');
        if (result) { openSeries(Number(result.dataset.tpResult)); return; }
        var back = event.target.closest('[data-tp-back]');
        if (back) { state.series = null; renderResults(); return; }
        var expand = event.target.closest('[data-tp-expand]');
        if (expand) {
          var sn = Number(expand.dataset.tpExpand);
          if (state.expanded[sn]) delete state.expanded[sn];
          else { state.expanded[sn] = true; }
          renderSeries();
          if (state.expanded[sn]) loadSeason(sn);
          return;
        }
        var cancel = event.target.closest('[data-tp-cancel]');
        if (cancel) { closeModal(); return; }
        var apply = event.target.closest('[data-tp-apply]');
        if (apply) {
          if (!state.series) return;
          if (!state.sel.all && !state.sel.seasons.length && !hasEpisodes(state.sel)) {
            toast('请至少选择一个季或集数，或选择全项目', true);
            return;
          }
          applySeries({
            id: state.series.id, name: state.series.name, year: state.series.year, poster: state.series.poster
          }, state.sel);
        }
      });
      body.addEventListener('change', function (event) {
        if (!state || !state.series) return;
        var target = event.target;
        if (target.matches('[data-tp-all]')) {
          state.sel = normalizeSelection({ all: target.checked, seasons: [], episodes: {} });
          renderSeries();
          return;
        }
        if (target.matches('[data-tp-season-check]')) {
          var sn = Number(target.dataset.tpSeasonCheck);
          if (target.checked) {
            if (state.sel.seasons.indexOf(sn) < 0) state.sel.seasons.push(sn);
            delete state.sel.episodes[sn];
          } else {
            state.sel.seasons = state.sel.seasons.filter(function (x) { return x !== sn; });
            delete state.sel.episodes[sn];
          }
          state.sel.seasons.sort(function (a, b) { return a - b; });
          state.sel.all = false;
          renderSeries();
          return;
        }
        if (target.matches('[data-tp-ep]')) {
          var epSn = Number(target.dataset.tpSeason);
          var epNum = Number(target.dataset.tpEp);
          if (state.sel.seasons.indexOf(epSn) >= 0) return;
          var list = state.sel.episodes[epSn] || [];
          if (target.checked) {
            if (list.indexOf(epNum) < 0) list.push(epNum);
          } else {
            list = list.filter(function (x) { return x !== epNum; });
          }
          list.sort(function (a, b) { return a - b; });
          if (list.length) state.sel.episodes[epSn] = list;
          else delete state.sel.episodes[epSn];
          state.sel.all = false;
          renderSeries();
        }
      });
    }
    // The footer is outside #tmdbPickBody, so its Apply/Cancel controls need
    // their own delegated click handler.
    if (foot) {
      foot.addEventListener('click', function (event) {
        if (!state) return;
        if (event.target.closest('[data-tp-cancel]')) { closeModal(); return; }
        var apply = event.target.closest('[data-tp-apply]');
        if (apply) {
          if (!state.series) return;
          if (!state.sel.all && !state.sel.seasons.length && !hasEpisodes(state.sel)) {
            toast('请至少选择一个季或集数，或选择全项目', true);
            return;
          }
          applySeries({
            id: state.series.id, name: state.series.name, year: state.series.year, poster: state.series.poster
          }, state.sel);
        }
      });
    }

    return {
      openMatch: openMatch,
      search: search,
      back: function () { if (state) { state.series = null; renderResults(); } },
      openSeries: openSeries,
      close: close,
      clear: clear,
      applyCurrent: function () {
        if (!state || !state.series) return;
        if (!state.sel.all && !state.sel.seasons.length && !hasEpisodes(state.sel)) {
          toast('请至少选择一个季或集数，或选择全项目', true);
          return;
        }
        applySeries(state.series, state.sel);
      }
    };
  }

  window.ChaseTmdbPicker = {
    create: create,
    normalizeSelection: normalizeSelection,
    selectionFromShow: selectionFromShow,
    selectionText: selectionText,
    readStatus: readStatus,
    payload: payload,
    applyStatusFromShow: applyStatusFromShow,
    seasonLabel: seasonLabel
  };
})();
