(() => {
  'use strict';

  const CFG = window.SIXIWANZI_CONFIG || {};
  const API_BASE = String(CFG.API_BASE || '').replace(/\/+$/, '');
  const apiUrl = (path) => API_BASE + path;

  const MEMBERS = [
    {
      name: '沐霂', uid: 1878154667, room: 23771139, color: '#A1D29A', roman: 'Queenie',
      quote: '来和我一起在雨中肆意奔跑吧！', x: 48, y: 12, scale: 371,
      art: 'images/member-mumu.webp', chibi: 'images/chibi-mumu.webp',
    },
    {
      name: '又一', uid: 1217754423, room: 23771092, color: '#E3BA09', roman: 'Yoyi',
      quote: "世界上又一美女诞生！（ '▿ ' ）", x: 58, y: 22, scale: 385,
      art: 'images/member-youyi.webp', chibi: 'images/chibi-youyi.webp',
    },
    {
      name: '恬豆', uid: 1660392980, room: 23771189, color: '#A7C9D3', roman: 'Bekki',
      quote: '这里有颗豆豆要发芽啦?', x: 50, y: 28, scale: 395,
      art: 'images/member-tiandou.webp', chibi: 'images/chibi-tiandou.webp',
    },
    {
      name: '梨安', uid: 1900141897, room: 23770996, color: '#E38691', roman: 'Lian',
      quote: '温柔的“高智商”美女。（店小二把引号去掉！！！）', x: 45, y: 16, scale: 380,
      art: 'images/member-lian.webp', chibi: 'images/chibi-lian.webp',
    },
  ];
  const TONES = Object.fromEntries(MEMBERS.map((m) => [m.name, m.color]));

  const root = document.body;
  const el = (id) => document.getElementById(id);
  const all = (sel) => Array.from(root.querySelectorAll(sel));
  const fmt = (n) => Number(n || 0).toLocaleString('zh-CN');
  const escape = (v) =>
    String(v ?? '')
      .replaceAll('&', '&amp;')
      .replaceAll('<', '&lt;')
      .replaceAll('>', '&gt;')
      .replaceAll('"', '&quot;');
  const literal = (word) => word.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const arrow = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 20 20 4M5 4h15v15"/></svg>';
  const external = ' target="_blank" rel="noopener noreferrer"';

  // ---- Site Links & Configurable URLs ----
  let feedbackVideoUrl = String(CFG.FEEDBACK_VIDEO_URL || '').trim();

  function applyFeedbackVideoLink(url) {
    const clean = String(url || '').trim();
    if (!clean) return;
    feedbackVideoUrl = clean;
    const btn = el('feedbackVideo');
    if (btn && btn.tagName === 'BUTTON') {
      const link = document.createElement('a');
      link.id = 'feedbackVideo';
      link.href = clean;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      link.textContent = btn.textContent;
      btn.replaceWith(link);
    }
  }

  function applySiteLinks(site = {}) {
    const authorName = String(CFG.AUTHOR_NAME || site.author_name || '番茄鸡蛋煮布丁').trim();
    const authorUrl = String(CFG.AUTHOR_HOME_URL || site.author_bilibili_url || 'https://space.bilibili.com/5304668').trim();
    const githubUrl = String(CFG.GITHUB_REPO_URL || site.github_url || 'https://github.com/M1NGrr/SiXiWanZi-Database').trim();
    const upRepo = String(CFG.UPSTREAM_REPO_URL || site.upstream_repo_url || 'https://github.com/RicojrH/zhijiang-database').trim();
    const upAuthor = String(CFG.UPSTREAM_AUTHOR_NAME || site.upstream_author_name || '没品人类之一').trim();
    const upAuthorUrl = String(CFG.UPSTREAM_AUTHOR_URL || site.upstream_author_url || 'https://space.bilibili.com/396896138').trim();

    if (!feedbackVideoUrl && site.feedback_video_url) {
      applyFeedbackVideoLink(site.feedback_video_url);
    }

    const modalAuthor = el('modalAuthorLink');
    if (modalAuthor) {
      modalAuthor.textContent = 'B站 @' + authorName;
      modalAuthor.href = authorUrl || githubUrl;
    }
    const guideAuthor = el('guideAuthorLink');
    if (guideAuthor) {
      guideAuthor.textContent = authorName;
      guideAuthor.href = authorUrl || githubUrl;
    }
    const guideDbContact = el('guideDbContactLink');
    if (guideDbContact) {
      guideDbContact.textContent = authorName + ' ↗';
      guideDbContact.href = authorUrl || githubUrl;
    }
    const modalGh = el('modalGithubLink');
    if (modalGh) {
      modalGh.textContent = githubUrl;
      modalGh.href = githubUrl;
    }
    const footerGh = el('footerGithubLink');
    if (footerGh) footerGh.href = githubUrl;
    const guideIssues = el('guideIssuesLink');
    if (guideIssues) guideIssues.href = githubUrl.replace(/\/+$/, '') + '/issues';
    const upRepoEl = el('modalUpstreamRepoLink');
    if (upRepoEl) upRepoEl.href = upRepo;
    const upAuthEl = el('modalUpstreamAuthorLink');
    if (upAuthEl) {
      upAuthEl.textContent = 'B站 @' + upAuthor;
      upAuthEl.href = upAuthorUrl;
    }
  }

  if (feedbackVideoUrl) {
    applyFeedbackVideoLink(feedbackVideoUrl);
  } else {
    el('feedbackVideo')?.addEventListener('click', () => {
      const status = el('feedbackStatus');
      if (!status) return;
      status.hidden = false;
      status.scrollIntoView({ block: 'nearest' });
    });
  }
  applySiteLinks({});

  // ---- Build Member Roster & Filter Controls ----
  const prefersReducedMotion = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
  const supportsHover = matchMedia('(hover: hover)').matches;
  el('recentFilter').insertAdjacentHTML('afterbegin', '<span class="seg-ink" aria-hidden="true"></span>');

  MEMBERS.forEach(({ name, roman, uid, room, color, quote, x, y, scale, art, chibi }) => {
    const row = document.createElement('article');
    row.className = 'member';
    row.style.cssText = `--tone:${color};--x:-${x}%;--top:-${y}%;--scale:${scale}%`;
    const slogan = escape(quote).replace(/^(.+)(（.*）)$/, '<span>$1</span><span>$2</span>');
    row.innerHTML =
      `<span class="monogram" aria-hidden="true">${roman}</span>` +
      `<span class="wash"></span>` +
      `<img class="art" src="${art}" alt="" loading="lazy">` +
      `<button class="pick" data-member="${name}" aria-label="筛选${name}的直播语料"></button>` +
      `<div class="info">` +
      `<div class="name"><span class="member-title"><img class="chibi" src="${chibi}" alt="" loading="lazy"><strong>${name}</strong></span><small data-member-count="${name}">统计载入中…</small></div>` +
      `<p class="quote">${slogan}</p>` +
      `<div class="links"><a href="https://live.bilibili.com/${room}"${external}>直播间${arrow}</a><a href="https://space.bilibili.com/${uid}"${external}>B站主页${arrow}</a></div>` +
      `</div>`;
    row.querySelector('.links').onclick = (e) => e.stopPropagation();
    if (supportsHover) {
      row.addEventListener('pointermove', (e) => {
        if (prefersReducedMotion() || e.pointerType !== 'mouse') return;
        const r = row.getBoundingClientRect();
        row.style.setProperty('--px', (((e.clientX - r.left) / r.width - 0.5) * 10).toFixed(1) + 'px');
        row.style.setProperty('--py', (((e.clientY - r.top) / r.height - 0.5) * 6).toFixed(1) + 'px');
      });
      row.addEventListener('pointerleave', () => {
        row.style.setProperty('--px', '0px');
        row.style.setProperty('--py', '0px');
      });
    }
    el('roster').append(row);

    el('recentFilter').insertAdjacentHTML(
      'beforeend',
      `<button data-host="${name}" style="--tone:${color}" aria-pressed="false">${name}</button>`
    );
    el('speakers').insertAdjacentHTML(
      'beforeend',
      `<button type="button" data-speaker="${name}" style="--tone:${color}" aria-pressed="false">${name}</button>`
    );
  });
  el('speakers').insertAdjacentHTML(
    'beforeend',
    '<button type="button" data-speaker="团播" aria-pressed="false">团播</button>'
  );

  // ---- Formatting Helpers ----
  const formatHmsInt = (sec) => {
    const t = Math.max(0, Math.floor(Number(sec || 0)));
    return [Math.floor(t / 3600), Math.floor(t / 60) % 60, t % 60]
      .map((n) => String(n).padStart(2, '0'))
      .join(':');
  };
  const formatDurationShort = (sec) => {
    const s = Math.max(0, Math.round(Number(sec || 0)));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (h > 0) return `${h}h ${String(m).padStart(2, '0')}m`;
    if (m > 0) return `${m}m`;
    return `${s}s`;
  };
  const stamp = (s) => `${String(s.date || s.live_date || '').replaceAll('-', '.')} · ${s.start || s.start_hm || '时间未录'}`;
  const videoUrl = (bv, p, t) => {
    if (!bv || String(bv).startsWith('OSS_')) return '';
    const base = `https://www.bilibili.com/video/${encodeURIComponent(bv)}/`;
    const params = [];
    if (p && Number(p) > 1) params.push('p=' + Number(p));
    if (t != null) params.push('t=' + Math.max(0, Math.floor(Number(t))));
    return params.length ? `${base}?${params.join('&')}` : base;
  };
  const originalLink = (s, label = '跳转B站 ↗') => {
    if (s.is_external_playable === false || String(s.bvid).startsWith('OSS_')) return '';
    const url = s.video_url || videoUrl(s.bvid, s.page);
    return url ? `<a class="original" href="${escape(url)}"${external}>${escape(label)}</a>` : '';
  };
  const hostNameHtml = (s) => {
    const name = s.name || s.up_name || s.session_up_name || '';
    const isGroup = s.scene_type === 'group' || s.session_scene_type === 'group';
    return `<strong class="speaker">${escape(name)}</strong>` + (isGroup ? '<span class="group-tag">团播</span>' : '');
  };
  const titleLinkHtml = (sid, title) =>
    `<button class="recordTitle" data-lock="${escape(sid)}">${escape(title)}</button>`;

  function speakerLabelFromItem(it) {
    const lab = it.speaker_label || 'unknown';
    const name = String(it.speaker_name || '').trim() || String(it.up_name || '').trim();
    if (lab === 'unknown') return '未识别';
    if (lab === 'external') return '无关音轨';
    if (lab === 'mixed') return name ? name + '·混' : '混音';
    if (lab === 'host') return name || '主播';
    return name || '未识别';
  }
  function speakerTagFromItem(it) {
    const lab = it.speaker_label || 'unknown';
    const name = String(it.speaker_name || '').trim() || String(it.up_name || '').trim();
    const tag = speakerLabelFromItem(it);
    const dot = lab === 'unknown' || lab === 'external' ? 'transparent' : (TONES[name] || 'transparent');
    return `<span class="voice" style="--dot:${dot}">${escape(tag)}</span>`;
  }

  // ---- Shared State & Caches ----
  let catalog = [];
  const byId = new Map();
  let catalogLoaded = false;
  let catalogPromise = null;
  const recentCache = new Map();
  const sessionDetailCache = new Map();
  const partSubtitlesCache = new Map();
  const renderedLineCache = new Map(); // domKey -> line payload for context modal
  const groupStateCache = new Map();   // session_id -> { group, loaded, shown }

  let host = '';
  let selected = [];
  let session = '';
  let from = '';
  let to = '';

  const chips = el('chips');
  const query = el('query');
  const clearQuery = el('clearQuery');
  const field = el('session');
  const clearSession = el('clearSession');
  const panel = el('suggestions');
  const list = el('sessionList');
  const filters = el('filters');
  const wideHint = field.placeholder;
  const fuzzy = el('fuzzy');
  const results = el('results');
  const landing = el('landing');
  const finder = el('finder');
  const mastActions = el('mastActions');
  const homeTitle = document.title;

  function syncClearButton() {
    clearQuery.hidden = !query.value;
  }
  query.addEventListener('input', syncClearButton);
  clearQuery.addEventListener('click', () => {
    query.value = '';
    syncClearButton();
    query.focus();
  });
  syncClearButton();

  // ---- Catalog & Session Autocomplete ----
  function upsertCatalogItem(raw) {
    if (!raw || !raw.id) return;
    const item = {
      id: raw.id,
      date: raw.date || raw.live_date || '',
      start: raw.start ?? raw.start_hm ?? '',
      page: Number(raw.page || 1),
      name: raw.name || raw.up_name || '',
      scene_type: raw.scene_type || 'solo',
      title: raw.title || raw.session_title || '',
      bvid: raw.bvid || '',
      key: String(raw.title || raw.session_title || '').toLowerCase(),
      meta: `${raw.date || raw.live_date || ''} ${raw.name || raw.up_name || ''}${raw.scene_type === 'group' ? ' 团播' : ''}`,
    };
    byId.set(item.id, item);
  }

  async function ensureCatalog() {
    if (catalogLoaded) return catalog;
    if (catalogPromise) return catalogPromise;
    catalogPromise = (async () => {
      try {
        const res = await fetch(apiUrl('/api/v1/sessions/catalog'));
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const data = await res.json();
        catalog = (data.items || []).map(([id, date, name, group, title, bvid, start, page]) => {
          const item = {
            id,
            date,
            start: start || '',
            page: Number(page || 1),
            name,
            scene_type: group ? 'group' : 'solo',
            title,
            bvid: bvid || '',
            key: String(title || '').toLowerCase(),
            meta: `${date} ${name}${group ? ' 团播' : ''}`,
          };
          byId.set(id, item);
          return item;
        });
        catalogLoaded = true;
      } catch {
        // Fallback: keep whatever is already in byId
      } finally {
        catalogPromise = null;
      }
      return catalog;
    })();
    return catalogPromise;
  }

  function fitPicker() {
    const viewport = window.visualViewport;
    const height = viewport?.height || innerHeight;
    filters.style.setProperty('--visual-height', height + 'px');
    filters.style.setProperty('--visual-top', (viewport?.offsetTop || 0) + 'px');
    filters.classList.toggle('compact', height < 600);
    field.placeholder = innerWidth <= 540 ? '输入标题、日期或主播名，如：回魂夜' : wideHint;
  }
  function syncViewport() {
    if (filters.open) fitPicker();
  }
  window.visualViewport?.addEventListener('resize', syncViewport);
  window.visualViewport?.addEventListener('scroll', syncViewport);
  window.addEventListener('resize', syncViewport);
  el('foldList').onclick = () => {
    field.blur();
    closeList();
  };

  const describe = (s) => (s ? `${s.date} · ${s.name} · ${s.title}` : session);
  let draft = '';
  let options = [];
  let active = -1;

  function closeList() {
    panel.hidden = true;
    field.setAttribute('aria-expanded', 'false');
    field.removeAttribute('aria-activedescendant');
    active = -1;
  }
  function setSession(id) {
    draft = id;
    const info = id ? byId.get(id) : null;
    field.value = id ? (info ? describe(info) : id) : '';
    field.setCustomValidity('');
    field.scrollLeft = 0;
    clearSession.hidden = !id;
    closeList();
  }
  function highlightOption(index, scroll) {
    if (active >= 0 && list.children[active]) list.children[active].setAttribute('aria-selected', 'false');
    active = index;
    const row = list.children[index];
    if (!row) return;
    row.setAttribute('aria-selected', 'true');
    field.setAttribute('aria-activedescendant', row.id);
    if (scroll) row.scrollIntoView({ block: 'nearest', behavior: 'instant' });
  }
  function matchCatalog(words) {
    const ranked = [];
    for (const s of catalog) {
      let score = 0;
      const hit = words.every((w) => {
        if (w === '团播' && s.scene_type !== 'group') return false;
        if (s.key.startsWith(w)) score += 2;
        else if (s.key.includes(w)) score++;
        else if (!s.meta.includes(w)) return false;
        return true;
      });
      if (hit) ranked.push({ s, score });
    }
    return ranked.sort((a, b) => b.score - a.score).map((r) => r.s);
  }
  async function suggest() {
    if (!catalogLoaded) {
      panel.hidden = false;
      field.setAttribute('aria-expanded', 'true');
      list.innerHTML = '';
      el('recentLabel').hidden = true;
      el('sessionCount').textContent = '正在载入全量直播目录…';
      await ensureCatalog();
    }
    const text = draft ? '' : field.value.trim().toLowerCase();
    const words = text ? [...new Set(text.split(/\s+/))] : [];
    const found = text ? matchCatalog(words) : catalog;
    options = found.slice(0, text ? 12 : 8);
    const pat = text
      ? new RegExp('(' + words.sort((a, b) => b.length - a.length).map(literal).join('|') + ')', 'gi')
      : null;
    const renderTitle = (t) =>
      pat
        ? t.split(pat).map((chunk, i) => (i % 2 ? '<mark>' + escape(chunk) + '</mark>' : escape(chunk))).join('')
        : escape(t);

    list.innerHTML = options
      .map(
        (s, i) =>
          `<div role="option" aria-selected="false" id="candidate-${i}" data-index="${i}">` +
          `<span class="session-info"><time>${s.date}</time>${escape(s.name)}${s.scene_type === 'group' ? '<span class="group-tag">团播</span>' : ''}</span>` +
          `<span>${renderTitle(s.title)}</span></div>`
      )
      .join('');
    list.scrollTop = 0;
    field.removeAttribute('aria-activedescendant');
    active = -1;
    el('recentLabel').hidden = !!text;
    el('sessionCount').textContent = text
      ? '共匹配 ' + fmt(found.length) + ' 场' + (found.length > 12 ? ' · 继续输入可进一步缩小范围' : !found.length ? ' · 试试其他标题、日期或主播名' : '')
      : '共 ' + fmt(catalog.length) + ' 场 · 输入关键词查找历史直播';
    panel.hidden = false;
    field.setAttribute('aria-expanded', 'true');
  }

  field.onfocus = () => {
    if (draft) field.select();
    else suggest();
  };
  field.onclick = () => {
    if (!draft && panel.hidden) suggest();
  };
  field.oninput = () => {
    draft = '';
    field.setCustomValidity('');
    clearSession.hidden = !field.value;
    suggest();
  };
  field.onkeydown = (e) => {
    if (e.isComposing || e.keyCode === 229) return;
    if (e.key === 'Escape' && !panel.hidden) {
      e.preventDefault();
      e.stopPropagation();
      closeList();
    } else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      if (panel.hidden) suggest();
      const n = options.length;
      if (n) highlightOption(e.key === 'ArrowDown' ? (active + 1) % n : active < 1 ? n - 1 : active - 1, true);
    } else if (e.key === 'Enter') {
      e.preventDefault();
      if (!panel.hidden && options.length) {
        setSession(options[Math.max(0, active)].id);
        if (filters.classList.contains('compact')) field.blur();
      } else if (!draft) {
        suggest();
      }
    } else if (e.key === 'Tab') {
      closeList();
    }
  };
  clearSession.onclick = () => {
    setSession('');
    field.focus();
    if (panel.hidden) suggest();
  };
  list.onmousedown = (e) => e.preventDefault();
  list.onpointermove = (e) => {
    const row = e.target.closest('[role=option]');
    if (e.pointerType === 'mouse' && row && active !== Number(row.dataset.index)) {
      highlightOption(Number(row.dataset.index), false);
    }
  };
  list.onclick = (e) => {
    const row = e.target.closest('[role=option]');
    if (row) {
      setSession(options[Number(row.dataset.index)].id);
      field.blur();
    }
  };
  filters.addEventListener('click', (e) => {
    if (!el('picker').contains(e.target) && e.target !== filters) closeList();
  });
  filters.addEventListener('cancel', (e) => {
    if (!panel.hidden) {
      e.preventDefault();
      closeList();
      return;
    }
    if (!prefersReducedMotion()) {
      e.preventDefault();
      closeDialog(filters);
    }
  });
  filters.addEventListener('close', () => {
    setSession(session);
    fuzzy.checked = state.expand;
  });

  // ---- Sliding Ink Indicator & Skeleton Helpers ----
  const prevSegInk = new Map();
  function syncSeg(container, fromRect = null) {
    if (!container) return;
    const ink = container.querySelector('.seg-ink');
    const active = container.querySelector('button[aria-pressed="true"]');
    if (!ink || !active || !active.offsetWidth) {
      container.classList.remove('has-ink');
      return;
    }
    container.classList.add('has-ink');
    const left = active.offsetLeft;
    const width = active.offsetWidth;
    if (fromRect && !prefersReducedMotion() && (fromRect.left !== left || fromRect.width !== width)) {
      ink.classList.add('no-anim');
      ink.style.width = fromRect.width + 'px';
      ink.style.transform = `translateX(${fromRect.left}px)`;
      void ink.offsetWidth;
      ink.classList.remove('no-anim');
    } else if (!fromRect && !ink.dataset.init) {
      ink.classList.add('no-anim');
      ink.style.width = width + 'px';
      ink.style.transform = `translateX(${left}px)`;
      ink.dataset.init = '1';
      void ink.offsetWidth;
      ink.classList.remove('no-anim');
      return;
    }
    ink.dataset.init = '1';
    ink.style.width = width + 'px';
    ink.style.transform = `translateX(${left}px)`;
  }
  function syncAllSegs() {
    syncSeg(el('recentFilter'));
    all('#controls .seg').forEach((seg) => syncSeg(seg));
  }
  window.addEventListener('resize', () => requestAnimationFrame(syncAllSegs));

  function recentSkeletonHtml() {
    return (
      '<div class="recent-loading" aria-label="正在载入最近直播">' +
      Array.from({ length: 4 }, () =>
        '<div class="skel-card">' +
        '<div style="display:flex;justify-content:space-between;gap:12px"><div class="skel" style="width:68px"></div><div class="skel" style="width:110px"></div></div>' +
        '<div class="skel" style="width:78%;height:18px"></div>' +
        '<div style="display:flex;gap:8px"><div class="skel" style="width:46px"></div><div class="skel" style="width:64px"></div><div class="skel" style="width:58px"></div></div>' +
        '</div>'
      ).join('') +
      '</div>'
    );
  }

  function resultsSkeletonHtml(mode) {
    const units = mode === 0 ? 3 : 1;
    const rows = mode === 0 ? 2 : 5;
    return (
      '<div class="loading-state" aria-label="正在载入字幕">' +
      Array.from({ length: units }, () =>
        '<div class="skel-unit">' +
        (mode === 0
          ? '<div class="skel-head"><div class="skel" style="width:72px"></div><div class="skel" style="width:200px"></div><div class="skel" style="width:96px;margin-left:auto"></div></div>'
          : '') +
        '<div class="skel-body">' +
        Array.from({ length: rows }, (_, i) =>
          `<div class="skel-row"><div class="skel"></div><div class="skel"></div><div class="skel" style="width:${[86, 72, 92, 66, 80][i % 5]}%"></div></div>`
        ).join('') +
        '</div></div>'
      ).join('') +
      '</div>'
    );
  }

  // ---- Homepage Recent Sessions ----
  let recentRequest = null;
  let recentHasRendered = false;
  async function renderList() {
    const token = Symbol();
    recentRequest = token;
    const key = host || '__all__';
    if (!recentCache.has(key)) {
      el('list').innerHTML = recentSkeletonHtml();
      try {
        const params = new URLSearchParams({ limit: '8' });
        if (host) params.set('up_name', host);
        const res = await fetch(apiUrl('/api/v1/sessions?' + params.toString()));
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const data = await res.json();
        if (token !== recentRequest) return;
        const items = data.items || [];
        items.forEach((it) => upsertCatalogItem({
          id: it.session_id,
          date: it.live_date,
          start: it.start_hm,
          page: it.page,
          name: it.up_name,
          scene_type: it.scene_type,
          title: it.session_title,
          bvid: it.bvid,
        }));
        recentCache.set(key, items);
      } catch (err) {
        if (token !== recentRequest) return;
        el('list').innerHTML = `<div class="recent-error">载入最近直播失败（${escape(err.message)}），请检查后端服务是否已启动。</div>`;
        return;
      }
    }
    const recent = recentCache.get(key) || [];
    if (!recent.length) {
      el('list').innerHTML = '<div class="recent-error">暂无该主播的最近直播记录。</div>';
      return;
    }
    const shouldAnimate = recentHasRendered && !prefersReducedMotion();
    recentHasRendered = true;
    el('list').innerHTML = recent
      .map((s, idx) => {
        const color = TONES[s.up_name] || '#a7c9d3';
        const category = s.scene_type === 'group' ? '团播' : '单播';
        const tags = [];
        if (s.total_duration_sec > 0) tags.push(formatDurationShort(s.total_duration_sec));
        if (s.total_lines > 0) tags.push(fmt(s.total_lines) + ' 句');
        if (s.part_count > 1) tags.push(s.part_count + ' 分P');
        const dateStr = s.live_date || '';
        const dtAttr = dateStr + (s.start_hm ? 'T' + s.start_hm : '');
        return (
          `<button class="entry${shouldAnimate ? ' unfurl' : ''}" data-session="${escape(s.session_id)}" style="--tone:${color};--i:${Math.min(idx, 7)}" title="查看这场直播的全部字幕">` +
          `<span class="host"><strong>${escape(s.up_name)}</strong><time datetime="${escape(dtAttr)}">${dateStr.replaceAll('-', '.')}<span>${escape(s.start_hm || '时间未录')}</span></time></span>` +
          `<span class="subject">${escape(s.session_title)}</span>` +
          `<span class="meta"><span class="category">${category}</span>${tags.map((t) => `<span>${escape(t)}</span>`).join('')}${arrow}</span>` +
          `</button>`
        );
      })
      .join('');
    requestAnimationFrame(() => syncSeg(el('recentFilter')));
  }

  // ---- Chips & Dialog Helpers ----
  function normalizeSelection(names) {
    const unique = [...new Set(names)];
    return unique.includes('团播') && MEMBERS.every(({ name }) => unique.includes(name)) ? [] : unique;
  }

  function renderChips() {
    setSession(session);
    const items = selected.map((n) => [n, n]);
    if (session !== '') {
      const info = byId.get(session) || sessionDetailCache.get(session);
      const label = info
        ? `${info.date || info.live_date} · ${info.name || info.up_name} · ${info.title || info.session_title}`
        : session;
      items.push(['session', label]);
    }
    if (from || to) items.push(['date', `${from || '不限'} 至 ${to || '不限'}`]);
    chips.innerHTML = items
      .map(([id, label]) => `<button type="button" data-remove="${escape(id)}" aria-label="移除${escape(label)}"><span>${escape(label)}</span>×</button>`)
      .join('');
    query.placeholder = session !== '' ? '输入关键词，或直接浏览本场' : '搜一句台词，或一个梗';
    el('filterButton').setAttribute('aria-label', '筛选' + (items.length ? '，已选 ' + items.length + ' 项' : ''));
  }

  function toSearch() {
    renderChips();
    if (!results.hidden) {
      state.part = -1;
      refresh();
      return;
    }
    query.focus({ preventScroll: true });
    el('home').scrollIntoView({ block: 'start', behavior: 'smooth' });
  }

  const dialogCloseTimers = new WeakMap();
  function show(id) {
    const d = el(id);
    clearTimeout(dialogCloseTimers.get(d));
    d.classList.remove('is-closing');
    if (!d.open) d.showModal();
    d.scrollTop = 0;
  }

  function closeDialog(d) {
    if (!d || !d.open || d.classList.contains('is-closing')) return;
    if (d === el('contextModal')) stopPlayback();
    if (prefersReducedMotion()) {
      d.close();
      return;
    }
    d.classList.add('is-closing');
    const tid = setTimeout(() => {
      d.classList.remove('is-closing');
      if (d.open) d.close();
    }, 215);
    dialogCloseTimers.set(d, tid);
  }

  all('dialog').forEach((d) => {
    d.addEventListener('click', (e) => {
      if (e.target !== d) return;
      const r = d.getBoundingClientRect();
      if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) closeDialog(d);
    });
    if (d.id !== 'filters') {
      d.addEventListener('cancel', (e) => {
        if (!prefersReducedMotion()) {
          e.preventDefault();
          closeDialog(d);
        }
      });
    }
  });

  function downloadFile(url, filename) {
    const link = document.createElement('a');
    link.href = url;
    if (filename) link.download = filename;
    link.rel = 'noopener noreferrer';
    document.body.append(link);
    link.click();
    link.remove();
  }

  el('guideButton').onclick = () => {
    show('guide');
  };
  el('filterButton').onclick = () => {
    fuzzy.checked = state.expand;
    fitPicker();
    all('[data-speaker]').forEach((b) => b.setAttribute('aria-pressed', String(selected.includes(b.dataset.speaker))));
    setSession(session);
    el('from').value = from;
    el('to').value = to;
    el('to').setCustomValidity('');
    show('filters');
    ensureCatalog();
  };
  el('clear').onclick = () => {
    selected = [];
    session = from = to = '';
    state.expand = defaults.expand;
    closeDialog(filters);
    toSearch();
  };
  el('options').oninput = () => el('to').setCustomValidity('');
  el('options').onsubmit = (e) => {
    e.preventDefault();
    if (!draft && field.value.trim()) {
      field.setCustomValidity('请从联想列表中选择一场直播，或清空输入。');
      field.focus();
      if (panel.hidden) suggest();
      field.reportValidity();
      return;
    }
    if (el('from').value && el('to').value && el('from').value > el('to').value) {
      el('to').setCustomValidity('截止日期不能早于起始日期');
      el('to').reportValidity();
      return;
    }
    const next = {
      selected: normalizeSelection(all('[data-speaker][aria-pressed=true]').map((b) => b.dataset.speaker)),
      session: draft,
      from: el('from').value,
      to: el('to').value,
      expand: fuzzy.checked,
    };
    closeDialog(filters);
    if (enabled() && draft && draft !== session) {
      openResults({ ...state, ...next, q: query.value, part: -1, page: 1 });
      return;
    }
    ({ selected, session, from, to } = next);
    state.expand = next.expand;
    toSearch();
  };

  root.addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b) return;
    const d = b.dataset;
    if ('host' in d) {
      host = d.host;
      all('[data-host]').forEach((x) => x.setAttribute('aria-pressed', String(x.dataset.host === host)));
      syncSeg(el('recentFilter'));
      renderList();
    }
    if ('close' in d) closeDialog(b.closest('dialog'));
    if ('about' in d) show('about');
    if ('example' in d) openResults({ ...snapshot(), q: b.textContent.trim() });
    if (d.speaker) b.setAttribute('aria-pressed', String(b.getAttribute('aria-pressed') !== 'true'));
    if (d.member || 'session' in d) {
      openResults({
        selected: d.member ? [d.member] : [],
        session: d.session || '',
        q: '',
        from: '',
        to: '',
        expand: state.expand,
      });
    }
    if (d.remove) {
      if (d.remove === 'session') session = '';
      else if (d.remove === 'date') from = to = '';
      else selected = selected.filter((n) => n !== d.remove);
      renderChips();
      if (!results.hidden) {
        state.part = -1;
        refresh();
      }
      query.focus({ preventScroll: true });
    }
  });

  // ---- Navigation & History State ----
  function snapshot() {
    return { selected: [...selected], session, from, to, q: query.value, expand: state.expand };
  }
  const defaults = { view: 0, source: 0, sort: 0, expand: true, part: -1, page: 1 };
  let state = { ...defaults };
  let homeState = { ...snapshot(), y: 0 };
  let timer;
  let activeAbort = null;
  let lastCount = 0;
  let lastPages = 1;
  let lastActual = 0;
  let lastLockedDetail = null;
  let lastHighlightRegex = null;
  let lastAppliedQuery = null;
  let lastFuzzyExpanded = null;

  const topOf = (y) => window.scrollTo({ top: y || 0, behavior: 'instant' });
  const enabled = () => !results.hidden;
  const cleanURL = location.href.split(/[?#]/)[0];
  const sourceParamMap = ['all', 'host_verified', 'external'];
  const sortOptions = [
    ['date_desc', 'date_asc', 'hits_desc'],
    ['date_desc', 'date_asc', 'relevance'],
  ];
  history.scrollRestoration = 'manual';

  function resultURL(values, clip = null) {
    const url = new URL(cleanURL);
    const p = url.searchParams;
    const names = normalizeSelection(values.selected || []);
    if (values.q?.trim()) p.set('q', values.q.trim());
    if (names.length) p.set('up', names.join(','));
    for (const key of ['from', 'to', 'session']) {
      if (values[key]) p.set(key, values[key]);
    }
    if (values.session && values.part >= 0) p.set('part', values.part);
    if (values.view === 1) p.set('view', 'flat');
    if (values.source) p.set('source', sourceParamMap[values.source]);
    if (values.sort) p.set('sort', sortOptions[values.view][values.sort]);
    if (values.expand === false) p.set('fuzzy', '0');
    if (values.page > 1) p.set('page', values.page);
    if (clip) {
      p.set('bvid', clip.bvid);
      p.set('p', clip.page);
      if (clip.start_sec != null) p.set('t', clip.start_sec);
      if (clip.id != null) p.set('line', clip.id);
    }
    url.hash = 'results';
    return url.href;
  }

  function readLocation() {
    const p = new URLSearchParams(location.search);
    const integer = (key, fallback) => {
      const raw = p.get(key);
      return /^\d+$/.test(raw) && Number.isSafeInteger(Number(raw)) ? Number(raw) : fallback;
    };
    const date = (key) => {
      const value = p.get(key);
      if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return '';
      const time = Date.parse(value);
      return Number.isFinite(time) && new Date(time).toISOString().startsWith(value) ? value : '';
    };
    const view = Number(p.get('view') === 'flat');
    const sid = p.get('session')?.trim() || '';
    const values = {
      q: p.get('q')?.trim() || '',
      selected: normalizeSelection((p.get('up') || '').split(',').map((n) => n.trim())
        .filter((n) => n === '团播' || Object.hasOwn(TONES, n))),
      from: date('from'), to: date('to'), session: sid,
      part: sid ? integer('part', -1) : -1, view,
      source: Math.max(0, sourceParamMap.indexOf(p.get('source'))),
      sort: Math.max(0, sortOptions[view].indexOf(p.get('sort'))),
      expand: p.get('fuzzy') !== '0', page: integer('page', 1) || 1,
    };
    const bvid = p.get('bvid')?.trim();
    const page = integer('p', 0);
    const id = integer('line', null);
    const t = Number(p.get('t'));
    const start_sec = p.get('t')?.trim() && Number.isFinite(t) && t >= 0 ? t : null;
    const clip = bvid && page && (id != null || start_sec != null)
      ? { bvid, page, id, start_sec } : null;
    const on = location.hash === '#results' || clip ||
      ['q', 'up', 'from', 'to', 'session', 'view', 'source', 'sort', 'fuzzy', 'page'].some((key) => p.has(key));
    return on ? { values, clip } : null;
  }

  function resultPosition(trigger) {
    const expanded = Object.fromEntries([...groupStateCache]
      .filter(([, entry]) => entry.shown > 0)
      .map(([sid, entry]) => [sid, entry.shown]));
    const unit = trigger?.closest('.unit');
    const line = unit ? null : trigger?.closest('.line');
    const anchor = unit?.querySelector('.head') || line;
    return {
      expanded, titlesOpen: Boolean(el('titleMatches').querySelector('details')?.open),
      anchorSessionId: unit?.dataset.group, anchorLineKey: line?.dataset.key,
      anchorTop: anchor?.getBoundingClientRect().top,
    };
  }

  function save(y = scrollY, restore = null) {
    if (enabled()) {
      const values = { ...state, ...snapshot() };
      if (restore && lastAppliedQuery) values.q = lastAppliedQuery.q;
      history.replaceState({ homeState, state: values, y, restore }, '', resultURL(values));
    } else {
      homeState = { ...snapshot(), y };
      history.replaceState({ homeState }, '', cleanURL);
    }
  }

  function switchPage(on, values, y, restore = null, clip = null) {
    clearTimeout(timer);
    timer = undefined;
    all('dialog[open]').forEach((d) => d.close());
    selected = normalizeSelection(values.selected || []);
    session = values.session || '';
    from = values.from || '';
    to = values.to || '';
    state = { ...defaults, ...values, selected };
    fuzzy.checked = state.expand;
    query.value = values.q || '';
    syncClearButton();
    renderChips();

    document.title = on ? '检索结果 · ' + homeTitle : homeTitle;
    results.hidden = !on;
    landing.hidden = on;
    if (on) {
      el('searchSlot').append(finder);
      el('modeSlot').append(mastActions);
      el('selectedFilters').prepend(chips);
      calculate(y, restore, clip);
    } else {
      if (activeAbort) { activeAbort.abort(); activeAbort = null; }
      landing.querySelector('.frame').append(finder);
      landing.querySelector('.mast').append(mastActions);
      finder.querySelector('.finder-notes').append(chips);
      el('stream').replaceChildren();
      topOf(y);
    }
    if (!restore && !prefersReducedMotion()) {
      (on ? el('report') : landing).animate(
        [{ opacity: 0, transform: 'translateY(12px)' }, { opacity: 1, transform: 'none' }],
        { duration: 300, easing: 'cubic-bezier(.19,.78,.19,1)' }
      );
    }
    if (!on) requestAnimationFrame(() => syncSeg(el('recentFilter')));
  }

  function openResults(values, trigger) {
    save(scrollY, enabled() ? resultPosition(trigger) : null);
    const back = enabled() ? { q: lastAppliedQuery?.q ?? query.value.trim() } : null;
    const next = { ...defaults, ...values, page: 1, part: -1, back };
    history.pushState({ homeState, state: next, y: 0 }, '', resultURL(next));
    switchPage(true, next, 0);
    save(0);
  }

  function goHome(e) {
    e.preventDefault();
    save(scrollY, resultPosition());
    history.pushState({ homeState }, '', cleanURL);
    switchPage(false, homeState, homeState.y);
  }
  el('returnHome').onclick = goHome;
  document.querySelector('footer > a').onclick = (e) => {
    if (enabled()) {
      e.preventDefault();
      topOf(0);
    }
  };
  function restoreLocation(h) {
    if (h?.homeState) homeState = h.homeState;
    const route = readLocation();
    if (!route) {
      if (enabled()) switchPage(false, homeState, homeState.y);
      return;
    }
    // 站内返航优先使用历史快照。新标签页没有快照，直接按地址栏恢复。
    const values = h?.state || { ...route.values, direct: true };
    history.replaceState({ ...h, homeState, state: values }, '', resultURL(values, route.clip));
    switchPage(true, values, h?.y || 0, h?.restore, route.clip);
  }
  window.addEventListener('popstate', (e) => restoreLocation(e.state));

  finder.onsubmit = (e) => {
    e.preventDefault();
    if (enabled()) refresh();
    else openResults(snapshot());
    query.blur();
  };
  function queue() {
    if (enabled()) {
      clearTimeout(timer);
      activeAbort?.abort();
      if (history.state?.restore) save(0);
      timer = setTimeout(refresh, 240);
    }
  }
  query.addEventListener('input', (e) => {
    if (!e.isComposing) queue();
  });
  query.addEventListener('compositionend', queue);
  clearQuery.addEventListener('click', () => {
    if (enabled()) refresh();
  });

  function refresh() {
    clearTimeout(timer);
    timer = undefined;
    state.page = 1;
    calculate(0);
    save(0);
  }

  // ---- Highlighting Helpers ----
  function buildHighlightRegex(q, fuzzyExpanded) {
    const terms = new Set(String(q || '').trim().split(/\s+/).filter(Boolean));
    if (fuzzyExpanded && typeof fuzzyExpanded === 'object') {
      for (const variants of Object.values(fuzzyExpanded)) {
        if (Array.isArray(variants)) {
          for (const v of variants) if (v) terms.add(String(v));
        }
      }
    }
    const listTerms = [...terms].sort((a, b) => b.length - a.length).map(literal).filter(Boolean);
    return listTerms.length ? new RegExp('(' + listTerms.join('|') + ')', 'gi') : null;
  }

  function highlightText(txt, regex = lastHighlightRegex) {
    const raw = String(txt || '');
    if (!regex) return escape(raw);
    return raw
      .split(regex)
      .map((chunk, i) => (i % 2 ? '<mark>' + escape(chunk) + '</mark>' : escape(chunk)))
      .join('');
  }

  function extractExpandedVariants(q, fuzzyExpanded) {
    const rawSet = new Set(String(q || '').trim().toLowerCase().split(/\s+/).filter(Boolean));
    const extras = new Set();
    if (fuzzyExpanded && typeof fuzzyExpanded === 'object') {
      for (const variants of Object.values(fuzzyExpanded)) {
        if (!Array.isArray(variants)) continue;
        for (const v of variants) {
          const clean = String(v || '').trim();
          if (clean && !rawSet.has(clean.toLowerCase())) extras.add(clean);
        }
      }
    }
    return [...extras];
  }

  // ---- Core Query Builder & Fetchers ----
  function buildCommonParams({ includeSort = true, actualMode = 0, partObj = null } = {}) {
    const params = new URLSearchParams();
    const q = query.value.trim();
    if (q) params.set('q', q);
    selected = normalizeSelection(selected);
    if (selected.length) params.set('up_name', selected.join(','));
    if (from) params.set('date_from', from);
    if (to) params.set('date_to', to);
    if (session) params.set('session_id', session);
    if (partObj) {
      params.set('bvid', partObj.bvid);
      params.set('part_page', String(partObj.page));
    }
    const src = sourceParamMap[state.source] || 'all';
    if (src !== 'all') params.set('speaker_source', src);
    params.set('fuzzy', state.expand ? 'true' : 'false');
    if (includeSort) {
      params.set('sort', actualMode === 2 ? 'date_asc' : sortOptions[actualMode][state.sort]);
    }
    return params;
  }

  async function loadSessionDetail(sid, signal) {
    if (sessionDetailCache.has(sid)) return sessionDetailCache.get(sid);
    const res = await fetch(apiUrl('/api/v1/sessions/' + encodeURIComponent(sid)), { signal });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const detail = await res.json();
    if (signal.aborted) return null;
    sessionDetailCache.set(sid, detail);
    upsertCatalogItem({
      id: detail.session_id,
      date: detail.live_date,
      start: detail.start_hm,
      page: detail.page,
      name: detail.up_name,
      scene_type: detail.scene_type,
      title: detail.session_title,
      bvid: detail.bvid,
    });
    return detail;
  }

  function segment(key, label, items) {
    return (
      `<div class="seg ${key}" data-seg-key="${key}" role="group" aria-label="${label}">` +
      '<span class="seg-ink" aria-hidden="true"></span>' +
      items
        .map((v, i) => `<button data-option="${key}" data-value="${i}" aria-pressed="${state[key] === i}">${v}</button>`)
        .join('') +
      `</div>`
    );
  }

  function renderRecordHeader(detail, partObj) {
    const tone = TONES[detail.up_name] || '#a7c9d3';
    const parts = detail.parts || [];
    return (
      `<article class="unit single" style="--tone:${tone}">` +
      `<div class="head">${hostNameHtml(detail)}<strong class="recordTitle">${escape(detail.session_title)}</strong>` +
      `<time>${stamp(detail)}</time><span>共 ${fmt(detail.total_lines)} 条字幕</span>${partObj ? originalLink(partObj) : originalLink(parts[0] || detail, '从首段播放 ↗')}</div>` +
      `<div class="parts" role="group" aria-label="切换分 P">` +
      ['全部', ...parts.map((p) => p.label || 'P' + p.page)]
        .map((v, i) => `<button data-option="part" data-value="${i - 1}" aria-pressed="${i - 1 === state.part}">${escape(v)}</button>`)
        .join('') +
      `</div></article>`
    );
  }

  function renderLineHtml(it, sessionMeta, showOrigin, anim = null) {
    const sid = it.session_id || sessionMeta?.session_id || '';
    const domKey = `${sid}:${it.id}`;
    const hostUp = sessionMeta?.up_name || it.session_up_name || it.up_name || '';
    const tone = TONES[hostUp] || TONES[it.up_name] || '#a7c9d3';
    const partLabel = it.part_label || ('P' + it.page);
    const hms = it.start_hms_int || formatHmsInt(it.start_sec);
    const isExt = it.speaker_label === 'external';
    const isMulti = Boolean(it.is_multi_bv || sessionMeta?.is_multi_bv);
    const playable = it.is_external_playable !== false && !String(it.bvid || '').startsWith('OSS_');
    const jump = it.jump_url || videoUrl(it.bvid, it.page, it.start_sec);

    renderedLineCache.set(domKey, {
      id: it.id,
      bvid: it.bvid,
      page: Number(it.page || 1),
      start_sec: Number(it.start_sec || 0),
      part_label: partLabel,
      session_id: sid,
      session_title: sessionMeta?.session_title || it.session_title || it.title || '',
      up_name: hostUp,
      scene_type: sessionMeta?.scene_type || it.session_scene_type || it.scene_type || 'solo',
      live_date: sessionMeta?.live_date || it.live_date || it.pub_date || '',
      start_hm: sessionMeta?.start_hm ?? it.start_hm ?? '',
      is_external_playable: playable,
    });

    const jumpEl = playable && jump
      ? `<a class="jump" title="前往 B 站 ${escape(it.bvid)} · P${it.page}" href="${escape(jump)}"${external}><span>▶</span> ${escape(partLabel)} ${hms}</a>`
      : `<span class="jump is-local" title="站内归档片段（无 B 站外链）"><span>▶</span> ${escape(partLabel)} ${hms}</span>`;

    const originHtml = showOrigin
      ? `<div class="origin">${stamp({ date: it.live_date || it.pub_date, start: it.start_hm })}　·　${escape(hostUp)}${(it.session_scene_type || it.scene_type) === 'group' ? ' · 团播' : ''}　/　${titleLinkHtml(sid, it.session_title || it.title)}</div>`
      : '';

    const animClass = anim ? ' unfurl' : '';
    const animStyle = anim ? `;--u-idx:${anim.u};--l-idx:${anim.l}` : '';

    return (
      `<div class="line${isMulti ? ' multi-source' : ''}${isExt ? ' muted' : ''}${animClass}" data-key="${escape(domKey)}" style="--tone:${tone}${animStyle}">` +
      jumpEl +
      speakerTagFromItem(it) +
      `<div class="phrase">${highlightText(it.content)}${originHtml}</div>` +
      `<div class="ops"><button data-context aria-haspopup="dialog" aria-controls="contextModal">在上下文中查看</button></div>` +
      `</div>`
    );
  }

  function foldHtml(totalHits, shownCount) {
    const left = totalHits - shownCount;
    const nextBatch = Math.min(30, left);
    const moreBtn =
      left > 0
        ? `<button data-more="${Math.min(shownCount + 30, totalHits)}">${shownCount > 0 ? `再看 ${nextBatch} 条 · 剩余 ${fmt(left)}` : `展开本场其余 ${fmt(Math.max(0, totalHits - 3))} 条命中`} ↓</button>`
        : '';
    const collapseBtn = shownCount > 0 ? '<button data-more="0">收起 ↑</button>' : '';
    return moreBtn + collapseBtn;
  }

  function renderGroupUnit(g, uIdx = -1) {
    const tone = TONES[g.up_name] || '#a7c9d3';
    const animU = uIdx >= 0 ? Math.min(uIdx, 5) : -1;
    groupStateCache.set(g.session_id, { group: g, loaded: [], shown: 0 });
    return (
      `<article class="unit${animU >= 0 ? ' unfurl' : ''}" data-group="${escape(g.session_id)}" style="--tone:${tone}${animU >= 0 ? `;--u-idx:${animU}` : ''}">` +
      `<div class="head">${hostNameHtml(g)}${titleLinkHtml(g.session_id, g.session_title)}` +
      `<time>${stamp(g)}</time><span class="number">命中 <b>${fmt(g.hit_count)}</b> 句</span>` +
      `<button data-lock="${escape(g.session_id)}">全场时间轴</button>${originalLink(g)}</div>` +
      `<div class="lines">${(g.samples || []).map((it, lIdx) => renderLineHtml(it, g, false, animU >= 0 ? { u: animU, l: Math.min(lIdx, 4) } : null)).join('')}</div>` +
      (g.hit_count > 3 ? `<div class="fold">${foldHtml(g.hit_count, 0)}</div>` : '') +
      `</article>`
    );
  }

  function renderPager(cur, totalPages) {
    if (totalPages <= 1) {
      el('pager').innerHTML = '';
      return;
    }
    const btn = (n, txt) =>
      `<button data-page="${n}" ${n === cur ? 'aria-current="page"' : n < 1 || n > totalPages ? 'disabled' : ''}>${txt}</button>`;
    let html = btn(cur - 1, '上一页');
    let last = 0;
    for (let i = 1; i <= totalPages; i++) {
      if (i !== 1 && i !== totalPages && Math.abs(i - cur) > 1) continue;
      if (i - last === 2) html += btn(i - 1, i - 1);
      else if (i - last > 2) html += '<span>…</span>';
      html += btn(i, i);
      last = i;
    }
    el('pager').innerHTML =
      `<div>${html}${btn(cur + 1, '下一页')}</div>` +
      `<form id="pageForm"><label>跳至 <input type="number" min="1" max="${totalPages}" inputmode="numeric" value="${cur}" required> 页</label><button>前往</button></form>`;
    el('pageForm').onsubmit = (e) => {
      e.preventDefault();
      const target = Math.max(1, Math.min(totalPages, Number(e.target.querySelector('input').value) || 1));
      pageTo(target);
    };
  }

  function renderEmptyState() {
    return (
      '<div class="empty"><h3>没有找到匹配的字幕</h3><p>试试更短的关键词，或放宽检索范围。</p>' +
      (state.source ? '<button data-option="source" data-value="0">切换为全部来源</button>' : '') +
      (chips.children.length ? '<button data-reset>清空筛选条件</button>' : '') +
      (query.value ? '<button data-clear>清空关键词</button>' : '') +
      '</div>'
    );
  }

  function renderTitleMatches(q, restore) {
    const words = [...new Set(q.toLowerCase().split(/\s+/))];
    const matches = matchCatalog(words).filter((s) =>
      (!from || s.date >= from) && (!to || s.date <= to) &&
      (!selected.length || selected.includes(s.name) ||
        (selected.includes('团播') && s.scene_type === 'group')));
    if (!matches.length) return;
    const strip = el('titleMatches');
    const row = (s) =>
      `<button type="button" data-lock="${escape(s.id)}" title="${escape(s.title)}" style="--tone:${TONES[s.name] || '#a7c9d3'}">` +
      `<span>${escape(s.date)} · ${escape(s.name)}${s.scene_type === 'group' ? ' · 团播' : ''}</span>` +
      `<strong>${escape(s.title)}</strong>${arrow}</button>`;
    strip.innerHTML = '<h3>标题匹配</h3>' + matches.slice(0, 5).map(row).join('') +
      (matches.length > 5
        ? `<details${restore?.titlesOpen ? ' open' : ''}><summary>其余 ${fmt(matches.length - 5)} 场</summary></details>`
        : '');
    const more = strip.querySelector('details');
    if (more) {
      const fill = () => {
        if (!more.open || more.querySelector('button')) return;
        more.insertAdjacentHTML('beforeend', matches.slice(5).map(row).join(''));
      };
      more.ontoggle = fill;
      fill();
    }
    strip.hidden = false;
    el('stat').querySelector('.totals').insertAdjacentHTML('beforeend',
      `<span class="title-count">· 标题匹配 ${fmt(matches.length)} 场</span>`);
  }

  function renderBack(isLocked) {
    if (isLocked) {
      const back = document.createElement('button');
      back.id = 'timelineBack';
      back.textContent = !state.back
        ? '← 返回首页'
        : state.back.q
          ? `← 返回「${state.back.q}」的检索结果`
          : '← 返回上一个检索结果';
      back.onclick = (e) => {
        if (!state.back && state.direct) return goHome(e);
        save();
        history.back();
      };
      el('stat').append(back);
    }
  }

  function renderControls(mode) {
    all('#controls .seg').forEach((seg) => {
      const k = seg.dataset.segKey;
      const act = seg.querySelector('button[aria-pressed="true"]');
      if (k && act && act.offsetWidth) prevSegInk.set(k, { left: act.offsetLeft, width: act.offsetWidth });
    });
    const locked = mode === 2;
    const sorts = mode === 0 ? ['最新开播', '最早开播', '命中最多'] : ['最新', '最早'];
    if (mode === 1 && query.value.trim()) sorts.push('相关度');
    if (!locked && state.sort >= sorts.length) state.sort = 0;
    el('controls').innerHTML =
      (locked ? '' : segment('view', '视图', ['按场次', '逐条'])) +
      segment('source', '声音来源', ['全部', '已识别主播', '无关音轨']) +
      (locked ? '<span class="chrono">按播放顺序 ↓</span>' : segment('sort', '排序', sorts));
    requestAnimationFrame(() => {
      all('#controls .seg').forEach((seg) => {
        const k = seg.dataset.segKey;
        syncSeg(seg, prevSegInk.get(k) || null);
      });
    });
  }

  function resetResults(mode) {
    lastAppliedQuery = null;
    lastCount = 0;
    lastPages = 1;
    lastHighlightRegex = lastFuzzyExpanded = lastLockedDetail = null;
    renderedLineCache.clear();
    groupStateCache.clear();
    partSubtitlesCache.clear();
    if (mode !== 2 || !sessionDetailCache.has(session)) sessionDetailCache.clear();
    resetExport(0);
    resetCopy(shareSearch);
    el('titleMatches').hidden = true;
    el('titleMatches').replaceChildren();
    el('stat').innerHTML = '<div class="totals" role="status">正在检索…</div>';
    renderBack(mode === 2);
    el('record').replaceChildren();
    el('pager').replaceChildren();
    el('stream').className = mode ? 'ledger' : '';
    el('stream').innerHTML = resultsSkeletonHtml(mode);
    renderControls(mode);
  }

  async function restoreGroups(restore, signal) {
    const jobs = all('#stream .unit').filter((box) => restore.expanded?.[box.dataset.group] > 0);
    async function worker() {
      while (!signal.aborted && jobs.length) {
        const box = jobs.shift();
        await showBatch(box, restore.expanded[box.dataset.group], true);
      }
    }
    await Promise.all([worker(), worker(), worker()]);
  }

  function restorePosition(restore, y) {
    const anchor = restore.anchorLineKey
      ? all('#stream .line').find((line) => line.dataset.key === restore.anchorLineKey)
      : all('#stream .unit').find((box) => box.dataset.group === restore.anchorSessionId)?.querySelector('.head');
    topOf(anchor && Number.isFinite(restore.anchorTop)
      ? window.scrollY + (anchor.getBoundingClientRect().top - restore.anchorTop)
      : y);
  }

  async function calculate(restoreY = 0, restore = null, clip = null) {
    if (activeAbort) activeAbort.abort();
    const ctrl = new AbortController();
    activeAbort = ctrl;
    const { signal } = ctrl;
    const interaction = new AbortController();
    if (restore) {
      for (const event of ['wheel', 'touchstart', 'keydown', 'click']) {
        window.addEventListener(event, () => interaction.abort(), {
          signal: interaction.signal, capture: true, passive: true,
        });
      }
    }

    const q = query.value.trim();
    const isLocked = Boolean(session);
    const actualMode = isLocked ? 2 : state.view;
    lastActual = actualMode;
    const limit = [10, 20, 50][actualMode];
    const offset = (Math.max(1, state.page) - 1) * limit;

    query.placeholder = isLocked ? '在本场字幕中搜索' : '搜一句台词，或一个梗';
    chips.querySelector('[data-reset]')?.remove();
    if (chips.children.length) chips.insertAdjacentHTML('beforeend', '<button type="button" data-reset>重置</button>');

    resetResults(actualMode);
    const titles = !isLocked && q ? ensureCatalog() : null;

    try {
      let lockedDetail = null;
      let partObj = null;
      if (isLocked) {
        lockedDetail = await loadSessionDetail(session, signal);
        if (signal.aborted) return;
        lastLockedDetail = lockedDetail;
        renderChips();
        chips.querySelector('[data-reset]')?.remove();
        if (chips.children.length) chips.insertAdjacentHTML('beforeend', '<button type="button" data-reset>重置</button>');
        if (state.part >= 0 && lockedDetail.parts?.[state.part]) {
          partObj = lockedDetail.parts[state.part];
        } else {
          state.part = -1;
        }
        el('record').innerHTML = renderRecordHeader(lockedDetail, partObj);
      }

      const params = buildCommonParams({ includeSort: true, actualMode, partObj });
      const applied = { q: params.get('q') || '', expand: params.get('fuzzy') === 'true',
        source: params.get('speaker_source') || 'all' };
      params.set('limit', String(limit));
      params.set('offset', String(offset));

      const endpoint = actualMode === 0 ? '/api/v1/search/grouped' : '/api/v1/search';
      const t0 = performance.now();
      const res = await fetch(apiUrl(endpoint + '?' + params.toString()), { signal });
      if (!res.ok) {
        let detail = '';
        try {
          const errBody = await res.json();
          if (errBody?.detail) detail = String(errBody.detail);
        } catch {
          // Ignore non-JSON error responses (e.g. Nginx HTML 504)
        }
        const err = new Error(detail ? `${detail}（HTTP ${res.status}）` : 'HTTP ' + res.status);
        err.status = res.status;
        throw err;
      }
      const data = await res.json();
      if (signal.aborted) return;

      const ms = Number.isFinite(data.elapsed_ms) ? data.elapsed_ms : Math.round(performance.now() - t0);
      lastFuzzyExpanded = data.fuzzy_expanded || null;
      lastHighlightRegex = buildHighlightRegex(q, lastFuzzyExpanded);
      const extras = extractExpandedVariants(q, lastFuzzyExpanded);

      const totalLines = Number(data.totals?.lines ?? data.pagination?.total ?? 0);
      const totalSessions = Number(data.totals?.sessions ?? (data.groups ? data.pagination?.total : 0));
      const totalPages = Math.max(1, Number(data.pagination?.total_pages || 1));
      lastCount = totalLines;
      lastPages = totalPages;
      if (state.page > totalPages) {
        state.page = totalPages;
        if (totalLines) return calculate(restoreY, restore, clip);
      }

      el('stat').innerHTML =
        `<div><span class="caption">${isLocked ? 'TRANSCRIPT' : 'SEARCH RESULTS'}</span>` +
        `<div class="totals">命中 <b>${fmt(totalLines)}</b> 条字幕${isLocked ? '' : `　·　分布于 <b>${fmt(totalSessions)}</b> 场直播`}<small>${ms} ms</small></div></div>` +
        (extras.length
          ? `<div class="hint"><span>已含同音词：${extras.slice(0, 8).map(escape).join('、')}${extras.length > 8 ? ' 等' : ''}</span><button type="button" id="exactOnly">仅搜原词</button></div>`
          : '');

      renderBack(isLocked);
      resetExport(totalLines);
      if (titles) {
        // 刷新后目录可能还在下载。返航时先补齐卡片高度，再按锚点滚动。
        if (restore && !catalogLoaded) await titles;
        if (signal.aborted) return;
        if (catalogLoaded) renderTitleMatches(q, restore);
        else titles.then(() => {
          if (!signal.aborted) renderTitleMatches(q, restore);
        });
      }

      const animateList = !restore && !prefersReducedMotion();
      if (!totalLines) {
        el('stream').innerHTML = renderEmptyState();
      } else if (actualMode === 0) {
        el('stream').innerHTML = (data.groups || []).map((g, uIdx) => renderGroupUnit(g, animateList ? uIdx : -1)).join('');
      } else {
        el('stream').innerHTML = (data.items || [])
          .map((it, lIdx) => renderLineHtml(it, lockedDetail, actualMode === 1, animateList ? { u: 0, l: Math.min(lIdx, 10) } : null))
          .join('');
      }

      renderPager(state.page, totalPages);
      lastAppliedQuery = applied;
      if (restore) {
        if (actualMode === 0) await restoreGroups(restore, signal);
        if (!signal.aborted && !interaction.signal.aborted) restorePosition(restore, restoreY);
      } else {
        topOf(restoreY);
      }
    } catch (err) {
      if (signal.aborted || err.name === 'AbortError') return;
      el('stat').innerHTML = '<div><span class="caption">SEARCH ERROR</span><div class="totals">检索失败</div></div>';
      renderBack(isLocked);
      el('stream').innerHTML = err?.status === 400
        ? `<div class="empty search-error" role="alert"><h3>检索条件需要调整</h3><p>${escape(err.message)}</p>` +
          (query.value ? '<button data-clear>清空关键词</button>' : '') +
          (chips.children.length ? '<button data-reset>清空筛选条件</button>' : '') +
          '</div>'
        : `<div class="empty search-error" role="alert"><h3>无法载入检索结果</h3><p>${escape(err.message)}</p>` +
          '<button data-retry>重试</button>' +
          (actualMode === 0 ? '<button data-option="view" data-value="1">改用逐条视图</button>' : '') +
          (actualMode === 1 && state.sort === 2 ? '<button data-option="sort" data-value="0">改用最新排序</button>' : '') +
          '</div>';
    } finally {
      interaction.abort();
      if (!signal.aborted) {
        // 规范化越界页码、失效分段和排序，同时保留返航锚点。
        const values = { ...state, ...snapshot() };
        const url = resultURL(values, clip);
        if (location.href !== url) history.replaceState({ ...history.state, state: values }, '', url);
        if (clip) openLinkedClip(clip);
      }
    }
  }

  function pageTo(n) {
    state.page = Math.max(1, Math.min(lastPages, Number(n) || 1));
    calculate(0);
    save(0);
  }

  // ---- Expand / Collapse More Hits in Grouped Mode ----
  async function showBatch(box, targetShown, restoring = false) {
    const sid = box?.dataset.group;
    const entry = groupStateCache.get(sid);
    const signal = activeAbort?.signal;
    if (!entry || !signal || signal.aborted) return;
    const token = Symbol();
    entry.request = token;
    const stale = () => signal.aborted || entry.request !== token || groupStateCache.get(sid) !== entry;
    const parent = box.querySelector('.lines');
    const foldEl = box.querySelector('.fold');
    if (!foldEl) return;
    targetShown = Math.min(targetShown, entry.group.hit_count);

    if (targetShown === 0) {
      entry.shown = 0;
      parent.innerHTML = (entry.group.samples || []).map((it) => renderLineHtml(it, entry.group, false)).join('');
      foldEl.innerHTML = foldHtml(entry.group.hit_count, 0);
      if (!restoring) {
        if (box.getBoundingClientRect().top < 0) box.scrollIntoView({ block: 'start', behavior: 'instant' });
        save(scrollY, resultPosition(box));
      }
      return;
    }

    const prevShown = entry.shown;
    if (entry.loaded.length < targetShown) {
      const btn = foldEl.querySelector('[data-more]');
      if (btn && !restoring) {
        btn.disabled = true;
        btn.textContent = '正在加载更多命中…';
      }
      try {
        const params = buildCommonParams({ includeSort: false, actualMode: 2 });
        params.set('session_id', sid);
        params.set('sort', 'date_asc');
        while (entry.loaded.length < targetShown) {
          const limit = Math.min(200, targetShown - entry.loaded.length);
          params.set('limit', String(limit));
          params.set('offset', String(entry.loaded.length));
          const res = await fetch(apiUrl('/api/v1/search?' + params.toString()), { signal });
          if (!res.ok) throw new Error('HTTP ' + res.status);
          const data = await res.json();
          if (stale()) return;
          const items = data.items || [];
          entry.loaded.push(...items);
          if (items.length < limit || data.pagination?.has_more === false) {
            entry.group.hit_count = entry.loaded.length;
            break;
          }
        }
      } catch (err) {
        if (stale()) return;
        foldEl.innerHTML = foldHtml(entry.group.hit_count, prevShown);
        return;
      }
    }

    const actualShown = Math.min(targetShown, entry.loaded.length);
    const animateBatch = !restoring && !prefersReducedMotion();
    if (prevShown === 0) {
      parent.innerHTML = entry.loaded
        .slice(0, actualShown)
        .map((it, i) => renderLineHtml(it, entry.group, false, animateBatch ? { u: 0, l: Math.min(i, 10) } : null))
        .join('');
    } else {
      parent.insertAdjacentHTML(
        'beforeend',
        entry.loaded
          .slice(prevShown, actualShown)
          .map((it, i) => renderLineHtml(it, entry.group, false, animateBatch ? { u: 0, l: Math.min(i, 10) } : null))
          .join('')
      );
    }
    entry.shown = actualShown;
    foldEl.innerHTML = foldHtml(entry.group.hit_count, actualShown);
    if (!restoring) save(scrollY, resultPosition(box));
  }

  // ---- Sharing ----
  const copyTimers = new WeakMap();
  function resetCopy(button) {
    clearTimeout(copyTimers.get(button));
    if (button.dataset.label) button.textContent = button.dataset.label;
    button.parentElement.querySelector('.manual-copy')?.remove();
  }

  async function copyText(button, text, feedback) {
    const parent = button.parentElement;
    parent.querySelector('.manual-copy')?.remove();
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      // 非 HTTPS 或浏览器拒绝权限时，在当前弹窗内提供可手动复制的文本。
      const field = document.createElement('textarea');
      field.className = 'manual-copy';
      field.readOnly = true;
      field.value = text;
      field.setAttribute('aria-label', '请手动复制选中的内容');
      parent.append(field);
      field.focus({ preventScroll: true });
      field.select();
      let copied = false;
      try { copied = document.execCommand('copy'); } catch {}
      if (copied) {
        field.remove();
        button.focus({ preventScroll: true });
      } else {
        feedback = '请手动复制';
      }
    }
    button.dataset.label ||= button.textContent;
    clearTimeout(copyTimers.get(button));
    button.textContent = feedback;
    copyTimers.set(button, setTimeout(() => { button.textContent = button.dataset.label; }, 1800));
  }

  const shareSearch = el('shareSearch');
  shareSearch.onclick = () => {
    if (timer) refresh();
    return copyText(shareSearch, resultURL({ ...state, ...snapshot() }), '已复制链接');
  };

  // ---- CSV Export (Streaming Backend Endpoint) ----
  const exportButton = el('exportCsv');
  const exportLabel = exportButton.querySelector('span');
  const exportLimit = 2000;
  let feedbackTimer;

  function resetExport(count = lastCount) {
    clearTimeout(feedbackTimer);
    exportButton.disabled = false;
    const canExport = Boolean(count) && (Boolean(query.value.trim()) || Boolean(session));
    exportButton.hidden = !canExport;
    const range = count > exportLimit ? `前 ${fmt(exportLimit)} 条` : `全部 ${fmt(count)} 条`;
    exportLabel.textContent = `导出${range} (CSV)`;
    exportButton.title = `按当前排序导出${range}，总计 ${fmt(count)} 条`;
  }

  exportButton.onclick = async () => {
    const signal = activeAbort?.signal;
    if (!lastCount || exportButton.disabled || !signal || signal.aborted) return;
    exportButton.disabled = true;
    exportLabel.textContent = '正在生成 CSV…';
    try {
      const partObj =
        session && state.part >= 0 && lastLockedDetail?.parts?.[state.part]
          ? lastLockedDetail.parts[state.part]
          : null;
      const params = buildCommonParams({ actualMode: lastActual, partObj });
      const label = query.value.trim() || lastLockedDetail?.session_title || selected.join('_') || '全部';
      params.set('label', label.slice(0, 48));

      const res = await fetch(apiUrl('/api/v1/search/export?' + params.toString()), { signal });
      if (!res.ok) {
        const err = new Error('HTTP ' + res.status);
        err.status = res.status;
        throw err;
      }
      const total = Number(res.headers.get('X-Export-Total') || lastCount);
      const exported = Number(res.headers.get('X-Export-Count') || total);
      const truncated = res.headers.get('X-Export-Truncated') === '1';

      const blob = await res.blob();
      if (signal.aborted) return;
      const safe = Array.from(label.replace(/[<>:"/\\|?*\x00-\x1f]+/g, '_')).slice(0, 48).join('') || '全部';
      const url = URL.createObjectURL(blob);
      downloadFile(url, `四禧丸子字幕_${safe}_${exported}条.csv`);
      setTimeout(() => URL.revokeObjectURL(url), 30000);

      exportButton.disabled = false;
      clearTimeout(feedbackTimer);
      exportLabel.textContent = truncated
        ? `已导出前 ${fmt(exported)} 条（共 ${fmt(total)} 条）`
        : `已导出 ${fmt(exported)} 条`;
      feedbackTimer = setTimeout(() => resetExport(lastCount), 3000);
    } catch (err) {
      if (signal.aborted) return;
      exportButton.disabled = false;
      exportLabel.textContent =
        err?.status === 429
          ? '导出过于频繁，请稍后再试'
          : err?.status === 400
            ? '请先输入关键词或选定单场'
            : '导出失败，请重试';
      clearTimeout(feedbackTimer);
      feedbackTimer = setTimeout(() => resetExport(lastCount), 2600);
    }
  };

  // ---- Layer 3: Context Modal (Full Part Karaoke + Bilibili Embed) ----
  const modal = el('contextModal');
  const cueList = el('cueList');
  const player = el('playerBox');
  const playerOrigin = 'https://player.bilibili.com';
  const copyLine = el('copyLine');
  let playback = null;
  let contextAbort = null;

  copyLine.onclick = () => {
    const c = playback;
    if (!c) return;
    const line = c.lines[c.pinIndex];
    const url = resultURL({ session: c.sid }, {
      bvid: c.bv, page: c.p, start_sec: line.start_sec, id: line.id,
    });
    const part = el('contextPart').textContent;
    const label = part === 'P' + c.p ? part : `${part}（P${c.p}）`;
    const text = [
      url,
      `${el('contextTitle').textContent} · ${label} · ${formatHmsInt(line.start_sec)}`,
      `${speakerLabelFromItem(line)}：${line.content}`,
      c.playable ? `B 站原片 ${videoUrl(c.bv, c.p, line.start_sec)}` : '',
    ].filter(Boolean).join('\n');
    return copyText(copyLine, text, '已复制这句');
  };

  function openLinkedClip(clip) {
    modal.dataset.clipURL = location.href;
    const detail = lastLockedDetail;
    const part = detail?.parts?.find((p) => p.bvid === clip.bvid && Number(p.page) === clip.page);
    // 即使旧场次已失效，也要直接请求原分 P，以便恢复字幕或明确提示 404。
    openContextModal({
      ...detail, ...clip, session_id: session, part_label: part?.label,
      is_external_playable: part?.is_external_playable !== false && !clip.bvid.startsWith('OSS_'),
    });
  }

  async function openContextModal(info) {
    const { q, expand, source } = lastAppliedQuery || { q: '', expand: true, source: 'all' };
    const highlight = lastHighlightRegex;

    stopPlayback();
    copyLine.disabled = true;
    resetCopy(copyLine);
    copyLine.removeAttribute('title');
    el('lineNotice').textContent = '';
    el('watchCurrent').hidden = true;
    el('watchCurrent').removeAttribute('href');
    el('syncTime').textContent = '';
    el('follow').disabled = true;
    el('follow').setAttribute('aria-pressed', 'false');
    el('follow').textContent = '字幕计时未启用';
    const ctrl = new AbortController();
    contextAbort = ctrl;

    const tone = TONES[info.up_name] || '#a7c9d3';
    modal.style.setProperty('--tone', tone);
    el('contextHost').innerHTML = hostNameHtml(info);
    el('contextTitle').textContent = info.session_title || info.bvid;
    el('contextPart').textContent = info.part_label || 'P' + info.page;
    el('contextDate').textContent = stamp(info);
    for (const id of ['matchedLines', 'prevHit', 'nextHit', 'matchSource']) el(id).hidden = true;
    cueList.innerHTML = '<div class="cue-loading">正在载入本分 P 完整字幕…</div>';
    unloadPlayer();
    player.classList.toggle('is-local', !info.is_external_playable);
    el('playStatus').textContent = '';
    el('nowMeta').innerHTML = '';
    el('nowText').textContent = '';
    show('contextModal');

    try {
      const cacheKey = JSON.stringify([info.bvid, info.page, q, expand, source]);
      let payload = partSubtitlesCache.get(cacheKey);
      if (!payload) {
        const params = new URLSearchParams({
          page: info.page, limit: 15000, q, fuzzy: expand, speaker_source: source,
        });
        const res = await fetch(
          apiUrl(`/api/v1/videos/${encodeURIComponent(info.bvid)}/subtitles?${params}`),
          { signal: ctrl.signal }
        );
        if (ctrl.signal.aborted || !modal.open) return;
        if (res.status === 404) {
          cueList.innerHTML = '<div class="cue-loading" role="alert">原字幕片段可能已换源或暂不可用。</div>';
          return;
        }
        if (!res.ok) throw new Error('HTTP ' + res.status);
        payload = await res.json();
        if (ctrl.signal.aborted) return;
        partSubtitlesCache.set(cacheKey, payload);
      }
      if (ctrl.signal.aborted || !modal.open) return;

      const items = payload.items || [];
      if (!info.session_title && payload.video) {
        el('contextTitle').textContent = payload.video.title || info.bvid;
        el('contextHost').innerHTML = hostNameHtml(payload.video);
        el('contextDate').textContent = stamp({ date: payload.video.pub_date });
      }
      const filtered = Boolean(q) || source !== 'all';
      const matched = new Set(payload.matched_ids);
      const hits = [];
      items.forEach((item, idx) => { if (matched.has(item.id)) hits.push(idx); });
      el('matchSource').hidden = source === 'all';
      el('matchSource').textContent = source === 'host_verified' ? '已识别主播' : source === 'external' ? '无关音轨' : '';
      el('matchedLines').querySelector('b').textContent = fmt(hits.length);
      for (const id of ['matchedLines', 'prevHit', 'nextHit']) {
        el(id).hidden = !filtered;
        el(id).disabled = !hits.length;
      }
      el('allLines').setAttribute('aria-pressed', 'true');
      el('matchedLines').setAttribute('aria-pressed', 'false');
      if (!items.length) {
        cueList.innerHTML = '<div class="cue-loading">本分 P 暂无可展示字幕。</div>';
        return;
      }

      const lines = items.map((x) => ({
        id: x.id,
        start_sec: Number(x.start_sec || 0),
        end_sec: Number(x.end_sec || 0),
        content: String(x.content || ''),
        speaker_label: x.speaker_label || 'unknown',
        speaker_name: x.speaker_name || '',
        up_name: payload.video?.up_name || info.up_name || '',
      }));

      let targetIdx = lines.findIndex((x) => x.id === info.id);
      if (targetIdx < 0) {
        if (info.start_sec == null) {
          cueList.innerHTML = '<div class="cue-loading" role="alert">原字幕片段可能已换源或暂不可用。</div>';
          return;
        }
        if (info.id != null) el('lineNotice').textContent = '原句已变更，已定位到时间最接近的台词。';
        targetIdx = 0;
        let bestDist = Infinity;
        lines.forEach((x, idx) => {
          const d = Math.abs(x.start_sec - info.start_sec);
          if (d < bestDist) { bestDist = d; targetIdx = idx; }
        });
      }

      const duration = Math.max(
        Number(payload.video?.duration_sec || 0),
        Math.ceil(lines[lines.length - 1]?.end_sec || 0) + 5
      );
      const playable = payload.video?.is_external_playable !== false && info.is_external_playable;

      playback = {
        lines,
        sid: info.session_id,
        bv: info.bvid,
        p: info.page,
        duration,
        playable,
        hits,
        highlight,
        index: targetIdx,
        pinIndex: targetIdx,
        only: false,
        manualPaused: false,
        awaitingStart: false,
        playerPaused: false,
      };
      el('watchCurrent').hidden = !playable;
      copyLine.disabled = false;
      drawCues(false);
      seekCue(targetIdx);
    } catch (err) {
      if (ctrl.signal.aborted || !modal.open || err.name === 'AbortError') return;
      cueList.innerHTML = `<div class="cue-loading">载入本分 P 字幕失败（${escape(err.message)}）。</div>`;
    }
  }

  function drawCues(only) {
    const c = playback;
    if (!c) return;
    c.only = only;
    el('allLines').setAttribute('aria-pressed', String(!only));
    el('matchedLines').setAttribute('aria-pressed', String(only));
    const ids = only ? c.hits : Array.from(c.lines.keys());
    cueList.innerHTML = ids
      .map((i) => {
        const l = c.lines[i];
        return (
          `<button class="cue-row${l.speaker_label === 'external' ? ' muted' : ''}" data-cue="${i}">` +
          `<span class="cue-no">${i + 1}</span>` +
          `<span class="cue-time"><span>▶</span> ${formatHmsInt(l.start_sec)}</span>` +
          speakerTagFromItem(l) +
          `<span class="cue-text">${highlightText(l.content, c.highlight)}</span>` +
          `</button>`
        );
      })
      .join('');
    focusCue(c.index, false);
  }

  function centerCue(row, smooth) {
    if (!row) return;
    const top = row.offsetTop + (row.offsetHeight - cueList.clientHeight) / 2;
    cueList.scrollTo({
      top,
      behavior: smooth && !matchMedia('(prefers-reduced-motion:reduce)').matches ? 'smooth' : 'instant',
    });
  }

  function focusCue(i, smooth = true) {
    const c = playback;
    if (!c || !c.lines[i]) return;
    const l = c.lines[i];
    c.index = i;
    const prev = cueList.querySelector('[aria-current]');
    if (prev) {
      prev.removeAttribute('aria-current');
      const prevEq = prev.querySelector('.cue-eq');
      if (prevEq) prevEq.outerHTML = '<span>▶</span>';
    }
    const row = cueList.querySelector(`[data-cue="${i}"]`);
    if (row) {
      row.setAttribute('aria-current', 'true');
      const playGlyph = row.querySelector('.cue-time > span');
      if (playGlyph) playGlyph.outerHTML = '<span class="cue-eq" aria-hidden="true"><i></i><i></i><i></i></span>';
    }
    centerCue(
      row || (c.only && cueList.querySelector(`[data-cue="${c.hits.find((n) => n > i) ?? c.hits.at(-1)}"]`)),
      smooth
    );
    el('prevHit').disabled = !c.hits.length || i <= c.hits[0];
    el('nextHit').disabled = !c.hits.length || i >= c.hits.at(-1);
    el('nowMeta').innerHTML = `<time>${formatHmsInt(l.start_sec)}</time>${speakerTagFromItem(l)}`;
    el('nowText').innerHTML = highlightText(l.content, c.highlight);
  }

  function unloadPlayer() {
    const frame = player.querySelector('iframe');
    if (frame) {
      frame.remove();
      frame.removeAttribute('src');
    }
  }

  function isTouchPlayback() {
    return (
      matchMedia('(hover: none) and (pointer: coarse)').matches ||
      /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent || '') ||
      (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1)
    );
  }

  function seekCue(i) {
    const c = playback;
    if (!c || !c.lines[i]) return;
    // 只有打开、点选台词和上一条/下一条会走这里，计时器仅更新 index。
    c.pinIndex = i;
    copyLine.title = '复制 ' + formatHmsInt(c.lines[i].start_sec) + ' 选中的台词和链接';
    resetCopy(copyLine);
    const t = c.lines[i].start_sec;
    const touch = isTouchPlayback();
    unloadPlayer();
    clearTimeout(c.loading);
    c.ready = false;
    c.playerPaused = false;
    c.pendingTime = null;
    if (touch) {
      c.manualPaused = true;
      c.awaitingStart = true;
    } else {
      c.awaitingStart = false;
    }
    anchor(t);
    updateClock();
    focusCue(i);
    const status = el('playStatus');
    if (!c.playable) {
      status.textContent = '本场为站内自录归档，暂无 B 站外链原片，可继续浏览完整字幕。';
      return;
    }
    if (!navigator.onLine) {
      status.textContent = '当前离线，可继续浏览本分 P 的全部字幕。';
      return;
    }
    const frame = document.createElement('iframe');
    frame.title = 'B 站原片 · ' + el('contextTitle').textContent;
    frame.referrerPolicy = 'strict-origin-when-cross-origin';
    frame.allow = 'autoplay; fullscreen';
    frame.setAttribute('scrolling', 'no');
    frame.setAttribute('frameborder', '0');
    frame.src =
      `${playerOrigin}/player.html?isOutside=true&bvid=${encodeURIComponent(c.bv)}` +
      `&p=${c.p}&t=${Math.floor(t)}&autoplay=${touch ? 0 : 1}&danmaku=0&high_quality=1`;
    status.textContent = '正在载入 B 站播放器…';
    c.loading = setTimeout(() => {
      if (frame === player.firstChild && playback === c) {
        status.textContent = '加载较慢，字幕计时尚未启动，可点「跳转B站 ↗」打开观看。';
      }
    }, 8000);
    frame.onerror = () => {
      if (frame === player.firstChild && playback === c) disableClock('播放器加载失败，点击台词重试。');
    };
    frame.onload = () => {
      if (frame !== player.firstChild || playback !== c || c.ready || !navigator.onLine) return;
      clearTimeout(c.loading);
      c.ready = true;
      anchor(t);
      updateClock();
    };
    player.append(frame);
  }

  function anchor(t) {
    if (!playback) return;
    playback.start = t;
    playback.at = performance.now();
    displayTime(t);
  }

  function displayTime(t) {
    const c = playback;
    el('syncTime').textContent = formatHmsInt(Math.floor(t));
    if (c.playable) el('watchCurrent').href = videoUrl(c.bv, c.p, t);
  }

  function position() {
    const c = playback;
    if (!c) return 0;
    return Math.min(c.duration, c.start + (c.ready && !c.manualPaused && !c.playerPaused ? (performance.now() - c.at) / 1000 : 0));
  }

  function tick() {
    const c = playback;
    if (!c) return;
    const t = position();
    displayTime(t);
    let lo = 0;
    let hi = c.lines.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (c.lines[mid].start_sec <= t) lo = mid + 1;
      else hi = mid;
    }
    const i = Math.max(0, lo - 1);
    if (i !== c.index && !(t < c.lines[c.index].start_sec + 1 && c.lines[i].start_sec === c.lines[c.index].start_sec)) {
      focusCue(i);
    }
  }

  window.addEventListener('message', (e) => {
    const c = playback;
    if (!c?.ready || e.origin !== playerOrigin || e.source !== player.firstChild?.contentWindow) return;
    let msg = e.data;
    if (typeof msg === 'string') {
      try { msg = JSON.parse(msg); } catch { return; }
    }
    const t = msg?.currentTime ?? msg?.data?.currentTime;
    const ev = msg?.event ?? msg?.type;
    if (ev === 'error') {
      disableClock('播放器加载失败，点击台词重试。');
      return;
    }
    const validTime = Number.isFinite(t) && t >= 0 && t <= c.duration;
    const stateChange = ['play', 'playing', 'pause', 'ended'].includes(ev);
    if (!validTime && !stateChange) return;
    // 手动暂停期间只记录可信事件，不改变可见时间、高亮与跳转链接；
    // 触屏端初始待起播状态下若收到播放器真实 play/playing 事件，则自动同步启动。
    if (c.manualPaused) {
      if (c.awaitingStart && (ev === 'play' || ev === 'playing')) {
        c.manualPaused = false;
        c.awaitingStart = false;
        anchor(validTime ? t : position());
      } else if (validTime) {
        c.pendingTime = t;
      }
    } else if (stateChange || !c.playerPaused) {
      anchor(validTime ? t : position());
    }
    if (stateChange) {
      c.playerPaused = ev === 'pause' || ev === 'ended';
      updateClock();
    }
    if (!c.manualPaused && (!c.playerPaused || stateChange)) tick();
  });

  function updateClock() {
    const c = playback;
    clearInterval(c.timer);
    const button = el('follow');
    const running = c.ready && !c.manualPaused && !c.playerPaused;
    modal.classList.toggle('is-timer-running', running);
    button.disabled = !c.ready;
    button.setAttribute('aria-pressed', String(c.ready && c.manualPaused));
    button.textContent = !c.ready
      ? '字幕计时未启用'
      : c.manualPaused
        ? (c.awaitingStart ? '启动字幕计时' : '继续字幕计时')
        : '暂停字幕计时';
    if (c.ready) {
      el('playStatus').textContent = c.manualPaused
        ? (c.awaitingStart
          ? '触屏端不自动播放，请先点上方视频播放，再点「启动字幕计时」。'
          : '字幕计时已暂停。')
        : c.playerPaused
          ? '播放器已暂停，等待恢复播放。'
          : '';
    }
    if (running) c.timer = setInterval(tick, 160);
  }

  function disableClock(message) {
    const c = playback;
    if (!c || !c.playable) return;
    clearTimeout(c.loading);
    anchor(position());
    c.ready = false;
    updateClock();
    unloadPlayer();
    el('playStatus').textContent = message;
  }
  window.addEventListener('offline', () => disableClock('当前离线，联网后点击台词重试。'));

  el('follow').onclick = () => {
    const c = playback;
    if (!c?.ready) return;
    anchor(c.pendingTime ?? position());
    c.pendingTime = null;
    c.manualPaused = !c.manualPaused;
    if (!c.manualPaused) c.awaitingStart = false;
    updateClock();
    if (!c.manualPaused) tick();
  };
  el('allLines').onclick = () => drawCues(false);
  el('matchedLines').onclick = () => drawCues(true);
  el('locateLine').onclick = () => {
    if (!playback) return;
    const row = cueList.querySelector('[aria-current]');
    if (row) centerCue(row, true);
    else drawCues(false);
  };
  el('prevHit').onclick = () => {
    if (!playback) return;
    const idx = playback.hits.findLast((n) => n < playback.index);
    if (idx != null) seekCue(idx);
  };
  el('nextHit').onclick = () => {
    if (!playback) return;
    const idx = playback.hits.find((n) => n > playback.index);
    if (idx != null) seekCue(idx);
  };
  cueList.onclick = (e) => {
    const row = e.target.closest('[data-cue]');
    if (row) seekCue(Number(row.dataset.cue));
  };

  function stopPlayback() {
    modal.classList.remove('is-timer-running');
    if (contextAbort) { contextAbort.abort(); contextAbort = null; }
    if (!playback) return;
    clearInterval(playback.timer);
    clearTimeout(playback.loading);
    playback = null;
    unloadPlayer();
    cueList.replaceChildren();
  }

  new ResizeObserver(() => {
    if (playback && modal.open) centerCue(cueList.querySelector('[aria-current]'), false);
  }).observe(cueList);

  modal.addEventListener('close', () => {
    if (modal.open) return;
    stopPlayback();
    if (modal.dataset.clipURL === location.href && history.state?.state) {
      history.replaceState(history.state, '', resultURL(history.state.state));
    }
    delete modal.dataset.clipURL;
  });
  modal.addEventListener('cancel', stopPlayback);
  modal.addEventListener('click', (e) => { if (e.target.closest('[data-close]') || !modal.open) stopPlayback(); });
  window.addEventListener('pagehide', () => { if (modal.open) modal.close(); stopPlayback(); });

  // ---- Results Interaction Delegation ----
  results.addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b) return;
    const d = b.dataset;
    if (d.lock) {
      openResults({ q: '', selected: [], session: d.lock, from: '', to: '', expand: state.expand }, b);
    } else if ('reset' in d) {
      selected = [];
      session = from = to = '';
      state.part = -1;
      state.source = 0;
      renderChips();
      refresh();
    } else if ('clear' in d) {
      clearQuery.click();
    } else if ('retry' in d) {
      calculate();
    } else if (d.option) {
      if (d.option === 'view' && Number(d.value) !== state.view && state.sort === 2) state.sort = 0;
      state[d.option] = Number(d.value);
      refresh();
    } else if (b.id === 'exactOnly') {
      state.expand = false;
      fuzzy.checked = false;
      refresh();
    } else if ('context' in d) {
      const info = renderedLineCache.get(b.closest('.line')?.dataset.key);
      if (info && lastAppliedQuery) openContextModal(info);
    } else if (d.page) {
      pageTo(Number(d.page));
    } else if ('more' in d) {
      showBatch(b.closest('.unit'), Number(d.more));
    }
  });

  // ---- Initial Data Hydration ----
  async function hydrateStatsAndSite() {
    const [statsRes, membersRes] = await Promise.allSettled([
      fetch(apiUrl('/api/v1/stats'), { cache: 'no-store' }).then((r) => (r.ok ? r.json() : null)),
      fetch(apiUrl('/api/v1/members')).then((r) => (r.ok ? r.json() : null)),
    ]);

    if (membersRes.status === 'fulfilled' && membersRes.value?.site) {
      applySiteLinks(membersRes.value.site);
    }

    if (statsRes.status === 'fulfilled' && statsRes.value) {
      const st = statsRes.value;
      const byUp = st.by_up || {};
      const byUpMap = Array.isArray(byUp)
        ? Object.fromEntries(byUp.map((x) => [x.up_name, x]))
        : byUp;

      MEMBERS.forEach(({ name }) => {
        const node = document.querySelector(`[data-member-count="${name}"]`);
        const info = byUpMap[name];
        const lines = info ? Number(info.visible_lines ?? info.subtitle_lines ?? info.lines ?? 0) : 0;
        if (node) node.textContent = info ? `${fmt(lines)} 条回放字幕` : '已收录回放字幕';
      });

      const dateRange = st.date_min && st.date_max ? `，覆盖 ${st.date_min} 至 ${st.date_max}` : '';
      const totalSubNum = Number(st.subtitles_visible ?? st.subtitles_total ?? 0);
      const totalSub = fmt(totalSubNum);
      const members = Object.values(byUpMap);
      const totalPartsNum = members.length && members.every((x) => x.visible_parts != null)
        ? members.reduce((sum, x) => sum + Number(x.visible_parts), 0)
        : Number(st.video_parts_ok ?? st.video_parts_total ?? 0);
      const totalParts = fmt(totalPartsNum);
      el('sample').textContent = `当前主库共收录 ${totalParts} 个可见分 P · ${totalSub} 条可见字幕${dateRange}。`;
      const arch = el('archiveStats');
      if (arch && totalSubNum > 0) {
        arch.hidden = false;
        arch.innerHTML = `<i aria-hidden="true"></i><b>${totalSub}</b> LINES · ${totalParts} PARTS`;
        if (!prefersReducedMotion()) {
          const bNode = arch.querySelector('b');
          const fromVal = Math.max(0, Math.round(totalSubNum * 0.94));
          const startedAt = performance.now();
          const tickRoll = (now) => {
            const p = Math.min(1, (now - startedAt) / 760);
            const eased = 1 - Math.pow(1 - p, 3);
            bNode.textContent = fmt(Math.round(fromVal + (totalSubNum - fromVal) * eased));
            if (p < 1) requestAnimationFrame(tickRoll);
          };
          requestAnimationFrame(tickRoll);
        }
      }
    } else {
      el('sample').textContent = '实时统计暂不可用，请确认后端只读服务已启动。';
    }
  }

  restoreLocation(history.state);

  hydrateStatsAndSite();
  renderList();
  // Prefetch full session catalog lazily after initial paint so filter modal autocomplete is instant
  setTimeout(() => ensureCatalog(), 900);
})();
