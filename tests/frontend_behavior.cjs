// 用 Node 内置模块执行完整 app.js，模拟页面事件、历史栈和只读接口。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const script = fs.readFileSync(require.resolve('../frontend/app.js'), 'utf8');
const flush = () => new Promise((resolve) => setImmediate(resolve));

class Element {
  constructor(id) {
    this.id = id;
    this.value = this.innerHTML = this.textContent = '';
    this.dataset = {};
    this.style = { setProperty() {} };
    this.classList = { remove() {}, toggle() {}, contains() { return false; } };
    this.children = [];
    this.nodes = new Map();
    this.events = {};
  }
  addEventListener(name, handler) { this.events[name] = handler; }
  querySelector(key) {
    if (key === 'iframe') return this.firstChild;
    if (key === 'details' && !this.innerHTML.includes('<details')) return null;
    if (key.startsWith('[') || key === 'button' || key === '.manual-copy') return null;
    if (!this.nodes.has(key)) this.nodes.set(key, new Element(key));
    return this.nodes.get(key);
  }
  querySelectorAll() { return []; }
  insertAdjacentHTML(_, html) { this.innerHTML += html; }
  append(child) { this.firstChild = child; child.parentElement = this; }
  prepend(child) { this.append(child); }
  replaceChildren() { this.innerHTML = ''; this.nodes.clear(); }
  showModal() { this.open = true; }
  close() { this.open = false; this.events.close?.(); }
  setAttribute() {}
  removeAttribute() {}
  setCustomValidity() {}
  remove() {}
  focus() {}
  select() {}
  closest(key) { return key === 'button' ? this : null; }
}

async function start(url) {
  const requests = [];
  const nodes = new Map();
  function el(id) {
    if (!nodes.has(id)) nodes.set(id, new Element(id));
    return nodes.get(id);
  }
  el('results').hidden = true;
  el('shareSearch').parentElement = el('selectedFilters');
  el('copyLine').parentElement = el('links');
  const history = {
    state: null,
    replaceState(state, _, href) { this.state = structuredClone(state); page.location.href = href; },
    pushState(...args) { this.previous = [page.location.href, this.state]; this.replaceState(...args); },
    back() { navigate(...this.previous); },
  };
  const page = {
    URL, URLSearchParams, AbortController, history, location: new URL(url), scrollY: 0,
    document: { body: el('body'), querySelector: el, getElementById: el, createElement: (id) => new Element(id) },
    matchMedia: (s) => ({ matches: s.includes('reduced-motion') }),
    ResizeObserver: class { observe() {} },
    navigator: { onLine: true, clipboard: { writeText: async (s) => { page.copied = s; } } },
    performance: { now: () => page.time }, time: 0,
    setInterval(fn) { page.tick = fn; }, setTimeout() {}, clearInterval() {}, clearTimeout() {},
    requestAnimationFrame(fn) { fn(); }, scrollTo({ top }) { page.scrollY = top; },
    addEventListener(name, fn) { page[name] = fn; },
    count: 2001,
    async fetch(path) {
      const u = new URL(path, url);
      requests.push(u);
      let data = {};
      if (u.pathname.endsWith('/catalog')) {
        data.items = [
          ...Array.from({ length: 6 }, (_, i) => ['s' + i, '2026-12-10', '又一', 0, '一起看迪迦奥特曼剧场版']),
          ['old', '2025-12-10', '又一', 0, '迪迦奥特曼'],
          ['other', '2026-12-10', '梨安', 0, '迪迦奥特曼'],
          ['group', '2026-12-10', '梨安', 1, '迪迦奥特曼'],
        ];
      } else if (u.pathname.includes('/sessions/')) {
        if (u.pathname.endsWith('/gone')) return { status: 404, ok: false };
        data = { session_id: 's0', session_title: '一起看迪迦奥特曼剧场版', up_name: '又一',
          parts: [{ bvid: 'BV1', page: 2, label: '夜场' }] };
      } else if (u.pathname.includes('/search')) {
        data = { totals: { lines: page.count }, pagination: { total_pages: 4 },
          items: [{ id: 20, session_id: 's0', bvid: 'BV1', page: 2, start_sec: 4.5 }] };
      } else if (u.pathname.endsWith('/subtitles')) {
        if (u.pathname.includes('/missing/')) return { status: 404, ok: false };
        data = { matched_ids: u.searchParams.get('q') ? [20, 21] : [], items: [
          { id: 20, start_sec: 4.5, end_sec: 6, content: '第一句', speaker_label: 'host', speaker_name: '又一' },
          { id: 21, start_sec: 30, end_sec: 40, content: '第二句' },
        ] };
      }
      return { ok: true, json: async () => data };
    },
  };
  page.window = page;
  function navigate(href, state = null) {
    history.replaceState(state, '', href);
    page.popstate({ state });
    return flush();
  }
  function click(id, dataset, text = '') {
    const target = Object.assign(new Element(), { dataset, textContent: text });
    el(id).events.click({ target });
    return flush();
  }
  vm.runInNewContext(script, page, { filename: 'app.js' });
  await flush();
  return { page, el, navigate, click, requests };
}

async function test() {
  const root = 'https://example.org/';
  const { el, page, navigate, click, requests } = await start(root +
    '?q=A%2BB+%26+丸子&up=又一,又一,团播&from=2026-12-01&to=2026-12-15&view=flat&source=external&sort=relevance&fuzzy=0&page=3');
  const search = () => requests.findLast((u) => u.pathname.includes('/search'));
  assert.equal(el('results').hidden, false);
  assert.equal(el('query').value, 'A+B & 丸子');
  assert.equal(page.location.hash, '#results');
  assert.deepEqual(Object.fromEntries(search().searchParams), {
    q: 'A+B & 丸子', up_name: '又一,团播', date_from: '2026-12-01', date_to: '2026-12-15',
    speaker_source: 'external', fuzzy: 'false', sort: 'relevance', limit: '20', offset: '40',
  });
  await el('shareSearch').onclick();
  assert.equal(page.copied, page.location.href);
  assert.equal(el('shareSearch').textContent, '已复制链接');
  assert.equal(el('exportCsv').querySelector('span').textContent, '导出前 2,000 条 (CSV)');
  assert.match(el('exportCsv').title, /当前排序.*2,000.*2,001/);
  page.count = 2000;
  await navigate(root + '?session=s0&part=0&page=2&source=host_verified#results');
  assert.equal(search().searchParams.get('part_page'), '2');
  assert.equal(search().searchParams.get('offset'), '50');
  assert.equal(search().searchParams.get('speaker_source'), 'host_verified');
  assert.equal(el('exportCsv').querySelector('span').textContent, '导出全部 2,000 条 (CSV)');
  await navigate(root + '?q=台词&sort=date_asc&view=flat&page=12');
  assert.equal(search().searchParams.get('sort'), 'date_asc');
  assert.equal(search().searchParams.get('offset'), '60');
  assert.equal(page.location.searchParams.get('page'), '4');

  page.count = 0;
  await navigate(root + '?q=迪迦奥特曼+2026&from=2026-01-01&up=又一,团播&sort=hits_desc#results');
  assert.equal(search().searchParams.get('sort'), 'hits_desc');
  assert.match(el('stat').querySelector('.totals').innerHTML, /标题匹配 7 场/);
  const strip = el('titleMatches');
  assert.equal(strip.innerHTML.match(/data-lock=/g).length, 5);
  const more = strip.querySelector('details');
  more.open = true;
  more.ontoggle();
  assert.equal(more.innerHTML.match(/data-lock=/g).length, 2);
  assert.match(strip.innerHTML + more.innerHTML, /data-lock="group"/);
  assert.doesNotMatch(strip.innerHTML + more.innerHTML, /data-lock="(old|other)"/);
  assert.equal(requests.filter((u) => u.pathname.endsWith('/catalog')).length, 1);
  await click('results', { lock: 's0' });
  assert.equal(page.location.href, root + '?session=s0#results');
  assert.equal(el('query').value, '');
  page.history.back();
  await flush();
  assert.equal(page.history.state.restore.titlesOpen, true);
  assert.match(strip.innerHTML, /<details open>/);
  await navigate(root + '?up=恬豆,又一,梨安,沐霂,团播&page=1#results');
  assert.equal(page.location.href, root + '#results');
  el('returnHome').onclick({ preventDefault() {} });
  assert.equal(page.location.href, root);
  await click('body', { example: '' }, '四喜丸子');
  assert.equal(search().searchParams.get('q'), '四喜丸子');
  delete page.navigator.clipboard;
  await el('shareSearch').onclick();
  assert.equal(el('selectedFilters').firstChild.value, page.location.href);

  const clip = root + '?session=s0&bvid=BV1&p=2&t=4.5&line=20#results';
  const tab = await start(clip);
  const get = tab.el;
  assert.equal(get('contextModal').open, true);
  get('playerBox').firstChild.onload();
  tab.page.time += 30000;
  tab.page.tick();
  assert.equal(get('nowText').innerHTML, '第二句');
  await get('copyLine').onclick();
  assert.equal(tab.page.copied.split('\n')[0], clip);
  assert.match(tab.page.copied, /迪迦奥特曼剧场版 · 夜场（P2） · 00:00:04\n又一：第一句/);
  assert.match(tab.page.copied, /bilibili\.com\/video\/BV1\/\?p=2&t=4/);
  get('contextModal').close();
  assert.equal(tab.page.location.href, root + '?session=s0#results');
  await tab.navigate(root + '?session=s0&q=句');
  const target = { dataset: { context: '' }, closest: (key) => key === 'button' ? target : { dataset: { key: 's0:20' } } };
  get('results').events.click({ target });
  await flush();
  assert.equal(get('nextHit').hidden, false);
  get('nextHit').onclick();
  await get('copyLine').onclick();
  assert.match(tab.page.copied, /line=21#/);
  get('prevHit').onclick();
  await get('copyLine').onclick();
  assert.equal(tab.page.copied.split('\n')[0], clip);
  get('nextHit').onclick();
  get('cueList').onclick({ target: { closest: () => ({ dataset: { cue: '0' } }) } });
  await get('copyLine').onclick();
  assert.match(tab.page.copied, /line=20#/);
  get('contextModal').close();
  await tab.navigate(clip.replace('4.5&line=20', '29&line=999'));
  assert.equal(get('nowText').innerHTML, '第二句');
  assert.match(get('lineNotice').textContent, /最接近/);
  await tab.navigate(root + '?bvid=BV1&p=2&t=0');
  assert.equal(get('nowText').innerHTML, '第一句');
  await tab.navigate(root + '?session=gone&bvid=missing&p=1&line=20');
  assert.match(get('cueList').innerHTML, /原字幕片段可能已换源或暂不可用/);
  assert.equal(get('copyLine').disabled, true);
}

test().then(() => console.log('Frontend behavior OK')).catch((e) => { console.error(e); process.exitCode = 1; });
