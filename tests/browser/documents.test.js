const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const path = require('node:path');
const test = require('node:test');
const { Script } = require('node:vm');
const { JSDOM, VirtualConsole } = require('jsdom');

const cwd = path.resolve(__dirname, '../..');
const python = path.join(cwd, '.venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
const { pages, scripts, responses, logs: logFixture } = JSON.parse(execFileSync(python, ['-m', 'tests.browser_fixture'], {
  cwd, encoding: 'utf8', maxBuffer: 8 * 1024 * 1024,
}));
const coverage = require('./coverage');
test.after(coverage.check);
const assets = new Map(Object.entries(scripts).map(([src, code]) => [src, coverage.compile(src, code)]));
const settle = () => new Promise(resolve => setImmediate(resolve));

async function open(t, route, options = {}) {
  const errors = [];
  const virtualConsole = new VirtualConsole();
  virtualConsole.on('jsdomError', error => errors.push(error.detail || error));
  virtualConsole.on('error', (...args) => errors.push(args));
  const dom = new JSDOM(pages[route === '/admin' ? '/admin' : '/search'], {
    url: 'http://library.test' + route, runScripts: 'outside-only', pretendToBeVisual: true, virtualConsole,
  });
  const { window } = dom;
  window.__coverage__ = coverage.hits;
  t.after(() => {
    window.close();
    assert.deepEqual(errors, []);
  });
  const { document } = window;
  const $ = selector => document.querySelector(selector);
  const clicks = selector => {
    const element = $(selector);
    assert.ok(element, selector);
    element.click();
  };
  const pending = [];
  const streams = [];
  const timers = new Map();
  let timerId = 0;
  function schedule(callback, delay, repeat = false) {
    timers.set(++timerId, { callback, delay: delay || 0, repeat });
    return timerId;
  }
  async function tick(ms, repeat = false) {
    for (const [id, timer] of [...timers]) {
      if (timer.delay !== ms || timer.repeat !== repeat || !timers.has(id)) continue;
      if (!repeat) timers.delete(id);
      timer.callback();
    }
    await settle();
  }
  Object.assign(window, {
    Headers,
    // Keep both fixture watches in the current heatmap, regardless of the host clock.
    Date: class extends Date {
      static now() { return Date.UTC(2026, 11, 20, 12); }
      constructor(...args) { super(...(args.length ? args : [Date.UTC(2026, 11, 20, 12)])); }
    },
    setTimeout: schedule, clearTimeout: id => timers.delete(id),
    setInterval: (cb, delay) => schedule(cb, delay, true), clearInterval: id => timers.delete(id),
    requestAnimationFrame: cb => schedule(cb, 16), cancelAnimationFrame: id => timers.delete(id),
    CSS: { escape: value => value },
    matchMedia: () => ({ matches: false, addEventListener() {} }),
    ResizeObserver: class { observe() {} },
    EventSource: class extends window.EventTarget {
      constructor(url) { super(); this.url = url; streams.push(this); }
      close() { this.closed = true; }
      send(type, data) { this.dispatchEvent(new window.MessageEvent(type, { data: JSON.stringify(data) })); }
    },
    fetch: (href, init = {}) => {
      const { pathname, searchParams } = new URL(href, window.location);
      const { resolve, reject, promise } = Promise.withResolvers();
      const request = {
        path: pathname, params: searchParams, ...init, reject,
        reply(payload = responses[pathname], status = 200, fields = {}) {
          assert.notEqual(payload, undefined, pathname);
          resolve({ ok: status === 200, status, headers: new Headers(fields),
            json: async () => typeof payload === 'string' ? JSON.parse(payload) : structuredClone(payload) });
        },
      };
      pending.push(request);
      if (pathname === '/api/bootstrap' && !options.holdBootstrap) request.reply();
      return promise;
    },
  });
  window.HTMLElement.prototype.scrollIntoView = () => {};
  function requests(path) { return pending.filter(request => request.path === '/api/' + path); }
  function last(path) {
    const request = requests(path).at(-1);
    assert.ok(request, path + ': ' + JSON.stringify(pending.map(req => req.path)) + ' ' + $('#view-meta')?.textContent);
    return request;
  }
  const context = dom.getInternalVMContext();
  options.setup?.(window);
  for (const script of document.scripts) {
    const src = script.getAttribute('src');
    (src ? assets.get(src) : new Script(script.textContent)).runInContext(context);
    if (!src) Object.assign(window.YT_LIBRARY_CONFIG, options.config);
  }
  await settle();
  await tick(16);
  return { window, document, $, click: clicks, last, requests, tick, streams,
    timer: ms => [...timers.values()].find(item => item.delay === ms && !item.repeat)?.callback };
}

test('search renders grouped matches, History keeps both watches', async t => {
  const { $, click, last } = await open(t, '/search?q=session');
  last('search').reply();
  await settle();
  assert.match($('#grid').textContent, /Amber session/);
  assert.equal($('#grid').querySelectorAll('.card').length, 1);
  assert.equal(last('search').params.get('group_video_matches'), '1');
  click('#history-nav');
  await settle();
  last('history/search').reply();
  last('history/activity').reply();
  await settle();
  assert.match($('#view-meta').textContent, /2 history events/);
  assert.equal($('#grid').querySelectorAll('.history-card').length, 2);
  assert.ok($('.history-heatmap'));
  assert.equal($('[data-search-meta-filter]'), null);
});

test('Search keeps the full expression in the URL and only carries positive hits into details', async t => {
  const positive = '"amber session"';
  const expression = positive + ' -remix -"live stream"';
  const { $, last, window } = await open(t, '/search?q=' + encodeURIComponent(expression));
  assert.equal(last('search').params.get('q'), expression);
  last('search').reply(searchResult('Amber session', { matchQuery: positive }));
  await settle();
  assert.equal($('#search').value, expression);
  assert.equal(new URL(window.location).searchParams.get('q'), expression);
  assert.equal(new URL($('#grid a[href*="/videos/example0001"]').href).searchParams.get('match'), positive);
  assert.match($('#grid mark').textContent, /session/i);
});

test('Search and History use the same mixed playback marks without adding occurrences', async t => {
  const { $, click, last, window } = await open(t, '/search?q=session');
  const day = '2026-11-29';
  const dates = {watch_dates: [day], listen_dates: [day, day]};
  const payload = searchResult('Session', {watchTimelineRange: {start: '2026-01-01', end: day}});
  Object.assign(payload.results[0].item, dates, {
    watch_count: 1, track_activity: [{pluginId: 'example', latest_at: day, count: 2}],
  });
  last('search').reply(payload);
  await settle();
  assert.ok($('#grid .watched-line.listen'));
  assert.match($('#grid .watch-timeline').getAttribute('aria-label'), /1 watch, 2 listens/);
  assert.ok($('#grid .watch-sparkline circle.watch'));
  assert.ok($('#grid .watch-sparkline path.listen'));
  click('#history-nav');
  await settle();
  const history = structuredClone(responses['/api/history/search']);
  for (const row of history.watch) Object.assign(row, dates);
  last('history/search').reply(history);
  last('history/activity').reply();
  await settle();
  assert.equal(window.document.querySelectorAll('.history-card').length, history.watch.length);
  assert.match($('.history-card .watch-sparkline').getAttribute('aria-label'), /1 watch, 2 listens/);
});

for (const kind of ['videos', 'clips', 'example']) {
  test(kind + ' details lay out one all-time timeline with daily watches and listens', async t => {
    const id = kind === 'clips' ? 'UgkxExampleClip' : 'example0001';
    const { window, $, last, tick } = await open(t, '/' + kind + '/' + id, {
      holdBootstrap: true,
      setup(win) {
        Object.defineProperty(win.HTMLElement.prototype, 'clientWidth', {
          get() { return this.classList.contains('watch-timeline') ? 800 : 0; },
        });
      },
    });
    const day = '2026-11-29';
    const playback = { watch_dates: [day], listen_dates: [day, day],
      track_activity: [{pluginId: 'example', latest_at: day, count: 2}] };
    const bootstrap = { ...responses['/api/bootstrap'], watchTimelineRange: { start: '2020-01-01', end: day } };
    if (kind === 'example') {
      window.YTLibraryBrowserPlugins.register({
        id: 'example',
        collection: { fetch() {}, itemDetail: {
          fetch: video_id => ({video_id, title: 'Example', ...playback}),
          render: (item, host) => host.ui.createVideoDetailCard(item),
        } },
        search: { label: 'Example', renderResult() {} },
      });
      bootstrap.plugins = [{ id: 'example', enabled: true, state: 'ready',
        browserCollection: {path: '/example', label: 'Example', itemDetails: true} }];
    }
    last('bootstrap').reply(bootstrap);
    await settle();
    await tick(16);
    if (kind !== 'example') {
      const path = kind + '/' + id;
      const item = responses['/api/' + path];
      last(path).reply({ ...item, ...(kind === 'clips' ? {source_playback: playback} : playback) });
      await settle();
    }
    if (kind === 'clips') assert.match($('#grid').textContent, /Source video activity/);
    assert.equal($('#grid').querySelectorAll('.watch-timeline').length, 1);
    assert.equal($('#grid .watch-sparkline'), null);
    assert.match($('.watch-timeline-axis').textContent, /2020.*2026/);
    assert.match($('.watch-timeline-stack').title, /1 watch, 2 listens/);
    assert.equal($('.watch-timeline').querySelectorAll('i.listen').length, 2);
    assert.ok($('.watch-timeline i.watch'));
  });
}

test('undated playback keeps the activity count without an empty chart', async t => {
  const { $, last } = await open(t, '/videos/example0001');
  last('videos/example0001').reply({
    ...responses['/api/videos/example0001'], watch_dates: [], listen_dates: [],
    track_activity: [{pluginId: 'example', latest_at: '', count: 2}],
  });
  await settle();
  assert.match($('.watched-line.listen').textContent, /2 plays/);
  assert.equal($('#grid .watch-timeline, #grid .watch-sparkline'), null);
});

test('History keeps the query and explicitly empty fields for rows and the heatmap', async t => {
  const { last, $ } = await open(t, '/history?q=Amber&in=__none__', { config: { pageSize: 'all' } });
  const request = last('history/search');
  assert.equal(request.params.get('limit'), '1000');
  for (const path of ['history/activity', 'history/search']) {
    const read = last(path);
    assert.equal(read.params.get('q'), 'Amber');
    assert.equal(read.params.get('search_fields'), '__none__');
    assert.equal(read.params.has('channel_id'), false);
    read.reply(path === 'history/activity' ? { activity: [] } : { totals: { filtered_watch_rows: 0 }, watch: [] });
  }
  await settle();
  assert.equal($('#grid').querySelectorAll('.history-card').length, 0);
});

test('Admin follows the running build across restarts and clears the suffix on a release', async t => {
  const { $, last, tick } = await open(t, '/admin');
  const version = $('#serviceVersion');
  const snapshot = responses['/api/admin/runtime/status'];
  const tag = 'v' + snapshot.service.version;
  assert.equal(version.textContent, tag);
  const build = { versionLabel: tag + ' +12 abcd123', versionTitle: '12 commits ahead of ' + tag };
  last('admin/runtime/status').reply({ ...snapshot, service: { ...snapshot.service, ...build } });
  await settle();
  assert.equal(version.textContent, build.versionLabel);
  assert.equal(version.title, build.versionTitle);
  await tick(5000, true);
  last('admin/runtime/status').reply({ ...snapshot, service: { version: '2.0.0', pid: 42, status: 'running' } });
  await settle();
  assert.equal(version.textContent, 'v2.0.0');
  assert.equal(version.title, '');
});

test('Admin starts two polls and two streams', async t => {
  const { $, last, streams } = await open(t, '/admin');
  last('admin/runtime/status').reply();
  last('admin/status').reply();
  last('admin/cookies/status').reply();
  await settle();
  assert.equal(streams.length, 2);
  assert.match($('#serviceStatus').textContent, /^Running/);
  streams[0].send('queue_reset', { total: 2 });
  streams[0].send('queue_snapshot', { rows: [{ queue_id: 7 }, { queue_id: 8 }], total: 2 });
  streams[0].send('queue_ready', { total: 2 });
  streams[0].send('queue_delta', { removals: [7], total: 1 });
  assert.equal($('#commonQueueCount').textContent, '1');
});

const publicFilter = '[data-search-meta-filter="videos:public"]';
function searchResult(title, extra = {}) {
  const payload = structuredClone(responses['/api/search']);
  payload.results[0].item.title = title;
  payload.results[0].item.metadata_title = title;
  return { ...payload, ...extra };
}

async function input(page, value) {
  const search = page.$('#search');
  search.value = value;
  search.dispatchEvent(new page.window.Event('input', { bubbles: true }));
  await page.tick(250);
  await page.tick(16);
}

test('newer queries win even when the old request finishes last', async t => {
  const page = await open(t, '/search?q=old');
  const { last, $, requests } = page;
  const old = last('search');
  await input(page, 'new');
  assert.equal(requests('search').length, 2);
  last('search').reply(searchResult('New result'));
  await settle();
  old.reply(searchResult('Wrong result'));
  await settle();
  assert.equal($('#grid .playlist-title').textContent, 'New result');
  assert.ok($('#loading-status').hidden);
});

test('empty nested filters leave sibling types eligible on first load', async t => {
  for (const [route, kinds] of [
    ['/videos?vt=short%2Cunknown&vbs=__none__&co=__none__&csub=__none__&cnotif=__none__&pm=__none__', 'video'],
    ['/videos?vt=short', 'video'],
    ['/channels?csub=non_subscribed&cnotif=__none__', 'channel'],
    ['/videos?vt=__none__', '__none__'],
    ['/videos?vt=short&vr=__none__', '__none__'],
  ]) {
    const { last } = await open(t, route);
    assert.equal(last('search').params.get('kinds'), kinds, route);
  }
});

test('clearing livestreams or their last status retains other videos through edits and reload', async t => {
  const page = await open(t, '/search?vt=short,livestream&vbs=live,ended');
  const { $, click, last } = page;
  const streams = '[data-search-meta-filter="videoType:livestream"]';
  const live = '[data-search-meta-filter="broadcastStatus:live"]';
  const ended = '[data-search-meta-filter="broadcastStatus:ended"]';
  const reply = async () => {
    last('search').reply({ ...responses['/api/search'],
      videoTypeCounts: { total: 3, short: 1, livestream: 2 },
      broadcastStatusCounts: { total: 2, live: 1, ended: 1 },
    });
    await settle();
  };
  const checkShorts = request => {
    assert.ok(request.params.get('kinds').split(',').includes('video'));
    assert.equal(request.params.get('video_type'), 'short');
    assert.equal(request.params.get('video_broadcast_status'), '__none__');
  };
  await reply();
  click(streams);
  await settle();
  checkShorts(last('search'));
  await reply();
  assert.equal($(live).checked, false);
  click(live);
  await settle();
  assert.equal(last('search').params.get('video_broadcast_status'), 'live');
  await reply();
  assert.equal($(streams).checked, true);
  assert.equal($(streams).indeterminate, true);
  assert.equal($(ended).checked, false);
  click(live);
  await settle();
  assert.equal($(streams).checked, false);
  click('[data-search-meta-filter="reactions:liked"]');
  await settle();
  checkShorts(last('search'));
  const reload = await open(t, page.window.location.pathname + page.window.location.search);
  checkShorts(reload.last('search'));
});

test('notification selections affect only the subscribed branch', async t => {
  const { $, click, last } = await open(t, '/channels?cnotif=all');
  const subscribed = '[data-search-meta-filter="channelSubscription:subscribed"]';
  const all = '[data-search-meta-filter="channelNotification:all"]';
  const reply = async () => {
    last('search').reply({ ...responses['/api/search'], metaCounts: {
      channels: { total: 3, subscribed: 2, non_subscribed: 1, all: 1, none: 1, active: 3 },
    } });
    await settle();
  };
  await reply();
  assert.ok($(subscribed).indeterminate);
  click(all);
  await settle();
  assert.equal(last('search').params.get('kinds'), 'channel');
  assert.equal(last('search').params.get('channel_subscription'), 'non_subscribed');
  assert.equal(last('search').params.get('channel_notification'), '__none__');
  await reply();
  assert.equal($(subscribed).checked, false);
  click(subscribed);
  await settle();
  assert.equal($(all).checked, true);
  assert.ok(last('search').params.get('channel_notification').includes('personalized'));
});

test('scoped searches omit redundant provider options without losing restrictions or API filters', async t => {
  const videos = '/videos?vt=short%2Cunknown&vbs=__none__';
  const query = '/videos?q=savage&vt=short%2Cunknown&vbs=__none__';
  const all = '&video-first=1&video-second=1';
  const restricted = '&video-first=1&video-second=0';
  async function visit(route, filterPreferences = {}) {
    const page = await open(t, route, { holdBootstrap: true, config: { filterPreferences } });
    const plugins = [];
    for (const id of ['video', 'clip']) {
      page.window.YTLibraryBrowserPlugins.register({ id, search: {
        label: id, [id + 'Facet']: {},
        filters: ['first', 'second'].map(key => ({
          key, label: key, hashParam: id + '-' + key, disabledPreferenceKey: 'plugins.' + id + '.hide_' + key,
        })),
      } });
      plugins.push({ id, enabled: true, state: 'ready' });
    }
    page.last('bootstrap').reply({ ...responses['/api/bootstrap'], plugins });
    await settle();
    await page.tick(16);
    return page;
  }
  const url = page => page.window.location.pathname + page.window.location.search;
  const filters = page => JSON.parse(page.last('search').params.get('plugin_filters_video'));
  const page = await visit(videos);
  await input(page, 'savage');
  assert.equal(url(page), query);
  assert.deepEqual(filters(page), { first: true, second: true });
  assert.equal(page.last('search').params.get('video_broadcast_status'), '__none__');
  assert.equal(page.last('search').params.get('kinds'), 'video');

  const legacy = await visit(query + all + '&clip-first=0&page=2');
  assert.equal(url(legacy), query + '&page=2');
  assert.deepEqual(filters(legacy), filters(page));
  const partial = await visit(query + restricted);
  await input(partial, 'new');
  assert.equal(url(partial), query.replace('savage', 'new') + restricted);
  assert.deepEqual(filters(await visit(url(partial))), { first: true, second: false });

  const saved = { 'plugins.video.hide_second': true };
  const override = await visit(query + all, saved);
  assert.equal(url(override), query + all);
  assert.deepEqual(filters(override), { first: true, second: true });
  assert.deepEqual(filters(await visit(query, saved)), { first: true, second: false });
  const clips = await visit('/clips?q=savage&clip-first=0&clip-second=1' + restricted);
  assert.equal(url(clips), '/clips?q=savage&clip-first=0&clip-second=1');
  for (const path of ['/channels/@example', '/playlists/PLexample']) {
    const route = path + '?q=session';
    assert.equal(url(await visit(route + all)), route);
    assert.equal(url(await visit(route + restricted)), route + restricted);
  }
});

test('scoped links remove standalone switches and options regardless of their parameter names', async t => {
  const route = '/channels?q=session&page=2';
  const page = await open(t, route + '&plugin-basic=1&include-extra=1&extra-first=0', { holdBootstrap: true });
  const { register } = page.window.YTLibraryBrowserPlugins;
  register({ id: 'basic', search: { label: 'Basic', serverCollectionResults: true } });
  register({ id: 'extra', search: {
    label: 'Extra', hashParam: 'include-extra', serverCollectionResults: true,
    filters: [{ key: 'first', label: 'First', hashParam: 'extra-first', disabledPreferenceKey: 'plugins.extra.hide_first' }],
  } });
  page.last('bootstrap').reply({ ...responses['/api/bootstrap'],
    plugins: ['basic', 'extra'].map(id => ({ id, enabled: true, state: 'ready' })) });
  await settle();
  await page.tick(16);
  assert.equal(page.window.location.pathname + page.window.location.search, route);
  await input(page, 'new');
  assert.equal(page.window.location.search, '?q=new');
});

test('nested provider options narrow matches without disabling unrelated videos', async t => {
  const { window, $, last, click, tick } = await open(t, '/videos?q=session', { holdBootstrap: true });
  window.YTLibraryBrowserPlugins.register({ id: 'example', search: {
    label: 'Example', videoFacet: {},
    filters: ['first', 'second'].map(key => ({
      key, label: key, hashParam: 'example-' + key, disabledPreferenceKey: 'plugins.example.filters.hide_' + key,
    })),
  } });
  last('bootstrap').reply({ ...responses['/api/bootstrap'],
    plugins: [{ id: 'example', enabled: true, state: 'ready' }] });
  await settle();
  await tick(16);
  const reply = async () => {
    const payload = structuredClone(responses['/api/search']);
    payload.metaCounts.videoPlugins = { example: { present: 1, absent: 1 } };
    last('search').reply(payload);
    await settle();
  };
  const present = '[data-search-plugin-facet-filter="video:example:present"]';
  await reply();
  click(present);
  await settle();
  assert.equal(last('search').params.get('kinds'), 'video');
  assert.equal(last('search').params.get('video_exclude_filter_plugin'), 'example');
  assert.deepEqual(JSON.parse(last('search').params.get('plugin_filters_example')), { first: false, second: false });
  await reply();
  click('[data-plugin-search-option="example:first"]');
  await settle();
  assert.equal($(present).checked, true);
  assert.ok($(present).indeterminate);
  assert.deepEqual(JSON.parse(last('search').params.get('plugin_filters_example')), { first: true, second: false });
  await reply();
  click('[data-plugin-search-option="example:first"]');
  await settle();
  assert.equal($(present).checked, true);
  assert.equal(last('search').params.get('kinds'), 'video');
  assert.equal(last('search').params.has('video_exclude_filter_plugin'), false);
});

test('restoring empty roots cascades through their branches in Search', async t => {
  const { last, click, $, window, tick } = await open(t,
    '/search?vt=__none__&vbs=__none__&vr=none&co=__none__&cn=without_note'
    + '&plugin-vdemo-present=0&plugin-vdemo-absent=0&plugin-cdemo-clip-present=0&plugin-cdemo-clip-absent=0',
    { holdBootstrap: true });
  const plugins = [];
  for (const [id, facet] of [['vdemo', 'videoFacet'], ['cdemo', 'clipFacet']]) {
    window.YTLibraryBrowserPlugins.register({ id, search: {
      label: id, [facet]: {},
      filters: [{ group: 'Example', key: 'one', label: 'One', hashParam: id + '-one',
        disabledPreferenceKey: 'plugins.' + id + '.filters.hide_one' }],
    } });
    plugins.push({ id, enabled: true, state: 'ready' });
  }
  last('bootstrap').reply({ ...responses['/api/bootstrap'], plugins });
  await settle();
  await tick(16);
  const payload = structuredClone(responses['/api/search']);
  payload.metaCounts.clips = { total: 2, mine: 2, with_note: 1, without_note: 1 };
  payload.metaCounts.videoPlugins = { vdemo: { present: 1, absent: 1 } };
  payload.metaCounts.clipPlugins = { cdemo: { present: 1, absent: 1 } };
  assert.doesNotMatch(last('search').params.get('kinds'), /video|clip/);
  last('search').reply(payload);
  await settle();
  click('[data-search-meta-filter="reactions:liked"]');
  await settle();
  assert.match(last('search').params.get('kinds'), /video/);
  assert.doesNotMatch(last('search').params.get('kinds'), /clip/);
  assert.match(last('search').params.get('video_broadcast_status'), /ended/);
  assert.ok($('[data-search-plugin-facet-filter="video:vdemo:present"]').checked);
  last('search').reply(payload);
  await settle();
  click('[data-search-meta-filter="clipNotes:with_note"]');
  await settle();
  assert.match(last('search').params.get('kinds'), /clip/);
  assert.ok($('[data-search-plugin-facet-filter="clip:cdemo:absent"]').checked);
});

test('rapid filter changes retain counts and reuse the original page', async t => {
  const { $, click, last, requests } = await open(t, '/search?q=session');
  last('search').reply();
  await settle();
  const count = () => $(publicFilter).parentElement.querySelector('.meta-filter-count').textContent;
  const initial = count();
  assert.match(initial, /1/);
  click(publicFilter);
  await settle();
  const filtered = last('search');
  assert.equal(requests('search').length, 2);
  assert.match($('#grid').textContent, /Amber session/);
  click(publicFilter);
  await settle();
  assert.equal(requests('search').length, 2);
  filtered.reply({ ...responses['/api/search'], total: 0, results: [], metaCounts: {} });
  await settle();
  assert.ok($(publicFilter).checked);
  assert.match($('#grid').textContent, /Amber session/);
  click(publicFilter);
  await settle();
  assert.equal(count(), initial);
  assert.equal($('#grid .card'), null);
});

test('failed and partial responses are retried without reusing incomplete counts', async t => {
  const page = await open(t, '/search?q=one');
  const { last, $, requests } = page;
  last('search').reply({ message: 'offline' }, 503);
  await settle();
  assert.equal($('#empty').textContent, 'offline');
  assert.equal($('#view-title').textContent, 'Search unavailable');
  await input(page, 'one');
  last('search').reply(searchResult('Partial', {
    pluginErrors: [{ id: 'example', message: 'offline' }], metaCounts: {},
  }));
  await settle();
  assert.match($('#view-meta').textContent, /incomplete/);
  assert.match($('#grid').textContent, /Partial/);
  await input(page, 'one');
  last('search').reply();
  await settle();
  assert.equal(requests('search').length, 3);
  assert.match($('#grid').textContent, /Amber session/);
  assert.doesNotMatch($('#view-meta').textContent, /incomplete/);
  assert.ok($(publicFilter));
});

async function traverse(page, direction) {
  const moved = new Promise(resolve => page.window.addEventListener('popstate', resolve, { once: true }));
  page.window.history[direction]();
  await page.tick(0);
  await page.tick(0);
  await page.tick(0);
  await moved;
  await settle();
  await page.tick(16);
}

test('back and forward restore the query, filters, layout and cached history', { timeout: 5000 }, async t => {
  const page = await open(t, '/search?q=session', { config: { searchCardLayout: 'detailed' } });
  const { click, $, last, requests } = page;
  last('search').reply();
  await settle();
  click(publicFilter);
  await settle();
  last('search').reply();
  await settle();
  const href = page.window.location.href;
  click('#history-nav');
  await settle();
  last('history/search').reply();
  last('history/activity').reply();
  await settle();
  await traverse(page, 'back');
  assert.equal(page.window.location.href, href);
  assert.equal($('#search').value, 'session');
  assert.equal($(publicFilter).checked, false);
  assert.equal($('.card-layout-button.active').dataset.cardLayout, 'detailed');
  await traverse(page, 'forward');
  assert.equal(page.window.location.pathname, '/history');
  assert.ok($('.history-heatmap'));
  assert.equal(requests('history/search').length, 1);
  assert.equal(requests('history/activity').length, 1);
});

for (const target of ['videos/example0001', 'clips/UgkxExampleClip']) {
  test(target + ' hides filters and restores tab search without another detail request', async t => {
    const seed = '/search?q=session&sort=title';
    const { click, window, $, last, requests, tick } = await open(t, '/' + target, {
      config: {libraryId: 'amber'},
      setup: win => win.sessionStorage.setItem('yt-library-retained-search-url:amber', seed),
    });
    last(target).reply();
    await settle();
    assert.ok($('#search-filters').hidden);
    assert.equal($('[data-search-meta-filter]'), null);
    assert.equal(requests('search').length, 0);
    assert.match($('#grid').textContent, /Amber/);
    click('#search-nav');
    await tick(16);
    assert.equal(window.location.pathname + window.location.search, seed);
    assert.equal(last('search').params.get('q'), 'session');
    assert.equal(last('search').params.get('sort'), 'title');
    assert.equal(requests(target).length, 1);
  });
}

test('Clip sort changes serialize, reload in their own context and yield to an explicit link', async t => {
  const config = { sortPreferences: { videos: 'title', clips: 'oldest' } };
  const page = await open(t, '/clips', { config });
  const { $, last, requests, window } = page;
  const sort = () => $('[data-search-sort]');
  assert.equal(last('search').params.get('sort'), 'oldest');
  last('search').reply();
  await settle();
  for (const value of ['newest', 'title_desc', 'title']) {
    const select = sort();
    select.value = value;
    select.dispatchEvent(new window.Event('change', { bubbles: true }));
    await settle();
    last('search').reply();
    await settle();
    assert.equal(sort().value, value);
  }
  assert.equal(requests('settings/sort').length, 1);
  for (const value of ['newest', 'title_desc', 'title']) {
    const req = last('settings/sort');
    assert.equal(req.method, 'POST');
    assert.equal(req.params.get('context'), 'clips');
    assert.equal(req.params.get('value'), value);
    req.reply({ ok: true, context: 'clips', sort: value });
    await settle();
  }
  assert.equal(requests('settings/sort').length, 3);
  const linked = await open(t, '/clips?sort=newest', { config });
  assert.equal(linked.last('search').params.get('sort'), 'newest');
  assert.equal(linked.requests('settings/sort').length, 0);
  const videos = await open(t, '/videos', { config });
  assert.equal(videos.last('search').params.get('sort'), 'title');
});

test('Clip duration requires known bounds, including a real zero start', async t => {
  const target = 'clips/UgkxExampleClip';
  const base = responses['/api/' + target];
  const search = await open(t, '/clips');
  const intervals = [[0, 10500], [500, 800], [null, 5000], [-1, 5000], [0, null], [10, 10], [10, 9], [0, 3601000]];
  search.last('search').reply({
    ...responses['/api/search'], total: intervals.length,
    results: intervals.map(([start_ms, end_ms], i) => ({
      kind: 'clip', item: { ...base, start_ms, end_ms, clip_id: base.clip_id + i },
    })),
  });
  await settle();
  const cards = [...search.document.querySelectorAll('#grid .clip-card')];
  assert.deepEqual(cards.map(card => card.querySelector('.video-duration')?.textContent), [
    'Duration 0:11', 'Duration 0:01', undefined, undefined, undefined, undefined, undefined, 'Duration 1:00:01',
  ]);
  const detail = await open(t, '/' + target);
  detail.last(target).reply({ ...base, start_ms: null });
  await settle();
  assert.ok(detail.$('#grid .clip-card'));
  assert.equal(detail.$('#grid .clip-card .video-duration'), null);
});

test('Clip cards show the date prefix once and distinguish missing views from zero', async t => {
  const target = 'clips/UgkxExampleClip';
  const base = responses['/api/' + target];
  const search = await open(t, '/clips');
  const items = [
    { clipped_at_text: 'Clipped 4 months ago', view_count: null },
    { clipped_at_text: 'Clipped Yesterday', view_count: 0 },
    { clipped_at_text: 'Clipped 1 month ago', view_count: 1 },
    { clipped_at: '2026-03-01T20:00:00Z', clipped_at_text: 'Clipped today', view_count_text: 'No views' },
    { clipped_at_text: '', view_count: ' ' },
    { view_count: 'unknown' },
  ].map((fields, i) => ({ ...base, ...fields, clip_id: base.clip_id + i }));
  search.last('search').reply({
    ...responses['/api/search'], total: items.length, results: items.map(item => ({ kind: 'clip', item })),
  });
  await settle();
  const cards = [...search.document.querySelectorAll('#grid .clip-card')];
  assert.equal(cards.length, items.length);
  const dates = cards.map(card => card.querySelector('.video-published')?.textContent);
  assert.deepEqual(dates.slice(0, 3), ['Clipped 4 months ago', 'Clipped Yesterday', 'Clipped 1 month ago']);
  assert.match(dates[3], /^Clipped .*2026/);
  assert.doesNotMatch(dates[3], /today/i);
  assert.equal(dates[4], undefined);
  assert.doesNotMatch(cards[0].textContent, /\bviews?\b/i);
  assert.match(cards[1].textContent, /0 views/);
  assert.match(cards[2].textContent, /1 view\b/);
  assert.match(cards[3].textContent, /No views/);
  assert.doesNotMatch(cards[4].textContent, /\bviews?\b/i);
  assert.doesNotMatch(cards[5].textContent, /\bviews?\b/i);
  const detail = await open(t, '/' + target);
  detail.last(target).reply({ ...base, ...items[0], clip_id: base.clip_id });
  await settle();
  assert.equal(detail.$('#grid .clip-card .video-published').textContent, dates[0]);
});

test('refresh separates playlist counts from the old read, even before the fresh response', async t => {
  const page = await open(t, '/playlists/PLexample?q=session');
  const { $, last, click, requests } = page;
  const path = 'playlists/PLexample/videos';
  last('playlists/PLexample').reply();
  last(path).reply();
  await settle();
  await input(page, '');
  const old = last(path);
  click('#refresh');
  await settle();
  assert.equal(requests('bootstrap').length, 2);
  const fresh = last(path);
  assert.notEqual(fresh, old);
  old.reply({ ...responses['/api/' + path], reactionCounts: { liked: 99 } });
  await settle();
  last('playlists/PLexample').reply();
  fresh.reply();
  await settle();
  const liked = $('[data-search-meta-filter="reactions:liked"]');
  assert.ok(liked);
  assert.doesNotMatch(liked.parentElement.textContent, /99/);
});

test('immediate resume starts fresh polls; timers stay independent and late completions stay silent', async t => {
  const { $, window, last, requests, tick, streams } = await open(t, '/admin');
  const runtime = 'admin/runtime/status';
  const full = 'admin/status';
  const before = last(runtime);
  const previous = last(full);
  await tick(5000, true);
  assert.equal(requests(runtime).length, 1);
  window.dispatchEvent(new window.Event('pagehide'));
  assert.ok(before.signal.aborted && previous.signal.aborted && streams.every(stream => stream.closed));
  await tick(30000, true);
  assert.equal(requests(full).length, 1);
  window.dispatchEvent(new window.Event('pageshow'));
  window.dispatchEvent(new window.Event('online'));
  assert.equal(requests(runtime).length, 2);
  assert.equal(requests(full).length, 2);
  last(runtime).reply();
  last(full).reply();
  await settle();
  const status = $('#serviceStatus').textContent;
  before.reply({ service: { status: 'stopped', pid: 3 } });
  previous.reject(new Error('stale'));
  await settle();
  assert.equal($('#serviceStatus').textContent, status);
  await tick(5000, true);
  assert.equal(requests(runtime).length, 3);
  assert.equal(requests(full).length, 2);
  await tick(30000, true);
  assert.equal(requests(full).length, 3);
});

test('a closed event stream cannot reset a newer queue or log page', async t => {
  const { $, window, last, streams, requests } = await open(t, '/admin');
  last('admin/status').reply();
  last('admin/runtime/status').reply();
  await settle();
  window.dispatchEvent(new window.Event('pagehide'));
  window.dispatchEvent(new window.Event('pageshow'));
  assert.equal(streams.length, 4);
  streams[2].send('queue_reset', { total: 1 });
  streams[0].send('queue_delta', { total: 88 });
  streams[1].send('log_reset');
  assert.equal($('#commonQueueCount').textContent, '1');
  assert.equal(requests('admin/logs').length, 0);
});

test('channel tab count and rows use the same saved playlist visibility, not a prior playlist URL', async t => {
  for (const enabled of [false, true]) {
    const { $, click, last, requests, window } = await open(t, '/playlists/PLexample?vm=private', {
      config: { filterPreferences: { 'playlist_videos.unavailable': enabled, 'playlist_videos.removed': enabled } },
    });
    last('playlists/PLexample').reply();
    last('playlists/PLexample/videos').reply();
    await settle();
    assert.equal(last('playlists/PLexample/videos').params.get('public'), '0');
    window.history.pushState({}, '', '/channels/UCexample');
    window.dispatchEvent(new window.PopStateEvent('popstate'));
    await settle();
    last('channels/UCexample').reply();
    await settle();
    last('history/activity').reply();
    last('history/search').reply();
    await settle();
    const count = last('videos');
    const total = enabled ? 3 : 2;
    assert.equal(count.params.get('limit'), '1');
    assert.equal(count.params.get('offset'), '0');
    assert.equal(count.params.get('unavailable'), enabled ? '1' : '0');
    assert.equal(count.params.get('removed'), enabled ? '1' : '0');
    assert.equal(count.params.get('public'), '1');
    assert.equal(count.params.get('channel_id'), 'UCexample');
    assert.equal(count.params.get('scope'), 'playlist');
    count.reply({ total, results: [] });
    await settle();
    const tab = '[data-channel-tab="playlisted-videos"]';
    assert.equal($(tab).textContent, 'Playlisted videos (' + total + ')');
    click(tab);
    await settle();
    const list = last('videos');
    assert.equal(requests('videos').length, 2);
    assert.notEqual(list.params.get('limit'), '1');
    const scope = req => [...req.params].filter(([key]) => key !== 'limit');
    assert.deepEqual(scope(list), scope(count));
    list.reply({ total, results: [] });
    await settle();
    assert.equal($(tab).textContent, 'Playlisted videos (' + total + ')');
  }
});

test('channel History and lazy counts share zero, retry failures and keep the active total', async t => {
  const { $, click, last, requests } = await open(t, '/channels/UCexample');
  last('channels/UCexample').reply();
  await settle();
  last('history/activity').reply();
  last('history/search').reply();
  await settle();
  assert.match($('[data-channel-tab="history"]').textContent, /2/);
  last('videos').reply({ total: 0 });
  last('channels/UCexample/playlists').reject(new Error('unavailable'));
  await settle();
  assert.match($('[data-channel-tab="playlisted-videos"]').textContent, /\(0\)/);
  click('[data-channel-tab="playlists"]');
  await settle();
  last('channels/UCexample/playlists').reply();
  await settle();
  assert.equal(requests('history/search').length, 1);
  assert.equal(requests('videos').length, 1);
  assert.match($('[data-channel-tab="playlists"]').textContent, /1/);
});

test('Admin recovers from HTTP, timeout and forced request failures, without overlapping polls', async t => {
  const { $, last, requests, tick, window, streams, document } = await open(t, '/admin');
  const path = 'admin/runtime/status';
  const full = 'admin/status';
  last(path).reply({}, 503);
  last(full).reply();
  await settle();
  assert.equal($('#serviceStatus').textContent, 'Unavailable');
  await tick(5000, true);
  const slow = last(path);
  await tick(5000, true);
  assert.equal(requests(path).length, 2);
  await tick(5000);
  assert.ok(slow.signal.aborted);
  slow.reject(new window.DOMException('Aborted', 'AbortError'));
  await settle();
  assert.match($('#serviceStatus').title, /timed out/);
  await tick(5000, true);
  const cancelled = last(path);
  window.dispatchEvent(new window.Event('online'));
  assert.ok(cancelled.signal.aborted);
  cancelled.reject(new window.DOMException('Aborted', 'AbortError'));
  last(path).reply();
  last(full).reply();
  await settle();
  assert.match($('#serviceStatus').textContent, /^Running/);
  assert.equal(streams.length, 2);
  Object.defineProperty(document, 'visibilityState', { value: 'hidden' });
  document.dispatchEvent(new window.Event('visibilitychange'));
  window.dispatchEvent(new window.Event('online'));
  assert.equal(streams.length, 2);
});

test('log reset cancels a page, ignores stale rows, coalesces scrolling and allows retry', async t => {
  const { $, streams, window, last, requests } = await open(t, '/admin');
  const logs = streams[1];
  const scroll = () => $('#logPanel').dispatchEvent(new window.Event('scroll'));
  logs.send('log_reset');
  const stale = last('admin/logs');
  scroll();
  assert.equal(requests('admin/logs').length, 1);
  $('#logLevelFilter').dispatchEvent(new window.Event('change'));
  assert.ok(stale.signal.aborted);
  stale.reply({ rows: [{ id: 1, message: 'old' }], total: 1 });
  last('admin/logs').reject(new Error('offline'));
  await settle();
  assert.equal($('#logs').title, 'offline');
  scroll();
  last('admin/logs').reply({ rows: [{ id: 2, message: 'fresh' }], total: 2 });
  await settle();
  assert.doesNotMatch($('#logs').textContent, /old/);
  assert.match($('#logs').textContent, /fresh/);
  scroll();
  assert.equal(last('admin/logs').params.get('offset'), '1');
  last('admin/logs').reply({});
  await settle();
  scroll();
  assert.equal(requests('admin/logs').length, 4);
  logs.send('log_delta', {});
  logs.send('log_reset');
  last('admin/logs').reject(new Error('reset failed'));
  await settle();
  assert.equal($('#logs').title, 'reset failed');
});

test('live Admin logs match reloaded rows at every verbosity and reject stale selections', async t => {
  const { $, window, streams, last, tick } = await open(t, '/admin');
  const stream = streams[1];
  assert.equal(new URL(stream.url).searchParams.get('view'), 'rows');
  const filter = (selector, value) => {
    const control = $(selector);
    control.value = value;
    control.dispatchEvent(new window.Event('change'));
    return last('admin/logs');
  };
  const rows = () => Array.from($('#logs').rows, row => Array.from(row.cells, cell => cell.textContent));
  stream.send('log_reset');
  assert.equal(last('admin/logs').params.get('level'), 'error');
  let height = 150;
  Object.defineProperty($('#logPanel'), 'scrollHeight', { get: () => height });
  for (const [level, count] of [['debug', 7], ['error', 6], ['warn', 5], ['info', 3]]) {
    const page = filter('#logLevelFilter', level);
    assert.equal(page.params.get('level'), level);
    page.reply({ rows: [], total: 0 });
    await settle();
    $('#logPanel').scrollTop = 60;
    stream.send('log_delta', logFixture.delta);
    height += 100;
    await tick(16);
    assert.equal($('#logPanel').scrollTop, 160);
    const live = rows();
    assert.equal(live.length, count);
    stream.send('log_delta', logFixture.delta);
    assert.deepEqual(rows(), live, 'stream replay');
    stream.send('log_reset');
    last('admin/logs').reply({ rows: logFixture.pages[level], total: count });
    await settle();
    assert.deepEqual(live, rows(), level);
    assert.match($('#logs').textContent, /Archivarix request: archive changed/);
    assert.doesNotMatch($('#logs').textContent, /channel changed \(via/);
  }
  filter('#logLevelFilter', 'error');
  const stale = filter('#logSourceFilter', 'metadata');
  const selected = filter('#logSourceFilter', 'queue');
  assert.equal(selected.params.get('source'), 'queue');
  assert.equal(stale.signal.aborted, true);
  stream.send('log_delta', logFixture.delta);
  stale.reply({ rows: logFixture.pages.debug, total: 7 });
  selected.reply({ rows: [], total: 0 });
  await settle();
  assert.deepEqual(rows().map(row => [row[1], row[4]]), [['queue debug error', 'queue changed']]);
});

test('adjacent prefetch shares the pending page and does not keep warming after navigation', async t => {
  const page = await open(t, '/search?q=session&page=2');
  const { $, last, tick, requests, click } = page;
  const size = Number(last('search').params.get('limit'));
  const payload = searchResult('Second', { total: 3 * size });
  last('search').reply(payload);
  await settle();
  assert.match(page.document.title, /2/);
  await tick(150);
  const warm = last('search');
  assert.equal(warm.params.get('offset'), String(2 * size));
  assert.equal($('#loading-status').hidden, false);
  click('#bottom-pager [data-page="3"]');
  await settle();
  assert.equal(requests('search').length, 2);
  warm.reply(searchResult('Third', { total: 3 * size }));
  await settle();
  assert.equal(requests('search').length, 2);
  assert.equal($('#grid .playlist-title').textContent, 'Third');
  click('#history-nav');
  await settle();
  await tick(150);
  assert.equal(requests('search').length, 2);
});

test('collection scrolling reuses completed and pending prefetches and still paints Loading', async t => {
  const { window, $, last, requests, tick, click } = await open(t, '/example', { holdBootstrap: true });
  const path = 'plugins/example/collection';
  let host;
  window.YTLibraryBrowserPlugins.register({
    id: 'example',
    collection: { fetch(request, api) {
      host = api;
      return api.requestJson('collection', request);
    } },
    search: { label: 'Example', renderResult(item) {
      const card = window.document.createElement('article');
      card.textContent = item.title;
      return card;
    } },
  });
  last('bootstrap').reply({ plugins: [{ id: 'example', enabled: true, state: 'ready',
    browserCollection: { path: '/example', label: 'Example' } }] });
  await settle();
  await tick(16);
  const size = Number(last(path).params.get('limit'));
  function reply(page, title) {
    const offset = (page - 1) * size;
    assert.equal(last(path).params.get('offset'), String(offset));
    last(path).reply({ limit: size, offset, total: 3 * size, results: [{ title }] });
    return settle();
  }
  await reply(1, 'First');
  await tick(150);
  await reply(2, 'Second');
  assert.ok($('#loading-status').hidden);
  $('#grid article').dispatchEvent(new window.WheelEvent('wheel', { bubbles: true, deltaY: 100 }));
  assert.match($('#loading-status').textContent, /Loading/);
  await tick(16);
  assert.equal($('#grid').textContent, 'First');
  assert.equal($('#loading-status').hidden, false);
  await tick(16);
  assert.equal(requests(path).length, 2);
  assert.equal($('#grid').textContent, 'Second');
  assert.ok($('#loading-status').hidden);
  await tick(150);
  click('#bottom-pager [data-page="3"]');
  await settle();
  assert.equal(requests(path).length, 3);
  assert.equal($('#grid').textContent, 'Second');
  await reply(3, 'Third');
  assert.equal($('#grid').textContent, 'Third');
  click('#bottom-pager [data-page="1"]');
  await settle();
  assert.equal($('#grid').textContent, 'First');
  assert.equal(requests(path).length, 3);
  const refreshed = host.refreshSearch();
  await settle();
  assert.equal(requests(path).length, 4);
  await reply(1, 'Updated');
  await refreshed;
  assert.equal($('#grid').textContent, 'Updated');
  assert.equal(requests('search').length, 0);
});

test('page eviction skips pending reads and failed speculative pages can retry', async t => {
  const page = await open(t, '/search?q=old');
  const { $, requests, last, tick } = page;
  const first = last('search');
  for (let i = 0; i < 7; i++) {
    await input(page, 'query' + i);
    last('search').reply({ total: 500, results: [] });
    await settle();
  }
  await tick(150);
  last('search').reject(new Error('speculative'));
  await settle();
  assert.ok($('#loading-status').hidden);
  await input(page, 'old');
  assert.equal(requests('search').length, 9);
  first.reply(searchResult('Kept'));
  await settle();
  assert.equal($('#grid .playlist-title').textContent, 'Kept');
  await input(page, 'query0');
  assert.equal(requests('search').length, 10);
});

test('annotations invalidate detail and Search while retaining tab navigation without storage', async t => {
  const page = await open(t, '/search?q=session', {
    setup: window => Object.defineProperty(window, 'sessionStorage', { get() { throw new Error('blocked'); } }),
  });
  const { window, last, requests, click, tick, $ } = page;
  last('search').reply();
  await settle();
  window.history.pushState({}, '', '/videos/example0001');
  window.dispatchEvent(new window.PopStateEvent('popstate'));
  await settle();
  const path = 'videos/example0001';
  last(path).reply();
  await settle();
  $('[data-annotation-editor] textarea').value = 'new note';
  click('[data-annotation-editor] button[type=submit]');
  last('annotations/video/example0001').reply({ note: 'new note' });
  await settle();
  assert.equal(requests(path).length, 2);
  last(path).reply({ ...responses['/api/' + path], note: 'new note' });
  await settle();
  assert.equal($('[data-annotation-editor] textarea').value, 'new note');
  click('#search-nav');
  await tick(16);
  assert.equal(requests('search').length, 2);
  assert.equal(last('search').params.get('q'), 'session');
});

test('a failed refresh preserves the last result and allows a later complete refresh', async t => {
  const { $, click, last, tick } = await open(t, '/search?q=session', { holdBootstrap: true });
  last('bootstrap').reply({ plugins: [] });
  await settle();
  await tick(16);
  last('search').reply();
  await settle();
  click('#refresh');
  last('bootstrap').reply({}, 500);
  await settle();
  assert.equal($('#refresh').disabled, false);
  assert.match($('#grid').textContent, /Amber session/);
  click('#refresh');
  last('bootstrap').reply({});
  await settle();
  last('search').reply(searchResult('Updated'));
  await settle();
  assert.equal($('#grid .playlist-title').textContent, 'Updated');
});

test('inactive channel History count retries and a late old tab count cannot seed refreshed tabs', async t => {
  const { $, click, last, requests } = await open(t, '/channels/UCexample?tab=playlists');
  const channel = 'channels/UCexample';
  last(channel).reply();
  await settle();
  last(channel + '/playlists').reply();
  await settle();
  const previous = last('history/search');
  assert.equal(previous.params.get('limit'), '1');
  assert.equal(previous.params.get('channel_id'), 'UCexample');
  assert.equal(previous.params.has('search_fields'), false);
  click('#refresh');
  await settle();
  previous.reply({ totals: { watch_rows: 87 } });
  await settle();
  last(channel).reply();
  await settle();
  last(channel + '/playlists').reply();
  await settle();
  assert.equal(requests('history/search').length, 2);
  last('history/search').reply({}, 500);
  await settle();
  assert.doesNotMatch($('[data-channel-tab="history"]').textContent, /87/);
  click('[data-channel-tab="history"]');
  await settle();
  last('history/search').reply();
  last('history/activity').reply();
  await settle();
  assert.match($('[data-channel-tab="history"]').textContent, /2/);
});

test('an inactive channel tab counts filtered watches and uses the same scope when opened', async t => {
  const { $, click, last } = await open(t, '/channels/UCexample?tab=playlists');
  last('channels/UCexample').reply();
  await settle();
  last('channels/UCexample/playlists').reply();
  await settle();
  const count = last('history/search');
  const total = { filtered_watch_rows: 2, watch_rows: 900 };
  count.reply({ totals: total });
  await settle();
  assert.equal($('[data-channel-tab="history"]').textContent, 'History (2)');
  click('[data-channel-tab="history"]');
  await settle();
  const rows = last('history/search');
  const scope = req => [...req.params].filter(([key]) => key !== 'limit');
  assert.notEqual(rows.params.get('limit'), count.params.get('limit'));
  assert.deepEqual(scope(rows), scope(count));
  rows.reply({ ...responses['/api/history/search'], totals: total });
  last('history/activity').reply();
  await settle();
  assert.equal($('[data-channel-tab="history"]').textContent, 'History (2)');
});

test('Admin stream errors and action polls follow the active document', async t => {
  const { $, window, streams, last, tick, click, requests, timer } = await open(t, '/admin');
  const [queue, logs] = streams;
  for (const [stream, selector] of [[queue, '#commonQueueCount'], [logs, '#logs']]) {
    stream.onerror();
    assert.match($(selector).title, /reconnecting/);
    stream.onopen();
    assert.equal($(selector).title, '');
  }
  queue.send('queue_reset', {});
  queue.send('queue_snapshot', {});
  queue.send('queue_ready', {});
  logs.send('log_reset');
  last('admin/logs').reject(new window.DOMException('Stopped', 'AbortError'));
  await settle();
  click('#scanPlaylists');
  last('admin/playlists/start').reply({});
  await settle();
  const oldTimer = timer(500);
  click('#scanPlaylists');
  last('admin/playlists/start').reply({});
  await settle();
  assert.equal(timer(500), oldTimer);
  window.dispatchEvent(new window.Event('pagehide'));
  for (const stream of [queue, logs]) {
    stream.onerror();
    stream.onopen();
  }
  assert.equal($('#commonQueueCount').title, '');
  window.dispatchEvent(new window.Event('pageshow'));
  const before = requests('admin/status').length;
  await oldTimer();
  assert.equal(requests('admin/status').length, before);
  await tick(500);
  assert.equal(requests('admin/status').length, before + 1);
  const stale = last('admin/status');
  window.dispatchEvent(new window.Event('pagehide'));
  window.dispatchEvent(new window.Event('pageshow'));
  stale.reply();
  requests('admin/runtime/status').at(-2).reply();
  await settle();
  await tick(1000);
  assert.equal(requests('admin/status').length, before + 2);
  for (let i = 0; i < 10; i++) {
    await tick(i === 0 ? 500 : 1000);
    last('admin/runtime/status').reply();
    last('admin/status').reply();
    await settle();
  }
  await tick(1000);
  assert.equal(requests('admin/status').length, before + 12);
});

test('scoped and broad searches accept sparse and contributed counts', async t => {
  const page = await open(t, '/videos?q=session');
  const { last, window, click, $, tick } = page;
  const metaCounts = { videoPlugins: { example: { present: 1 } }, clipPlugins: { other: { absent: 2 } } };
  last('search').reply(searchResult('Scoped', { metaCounts }));
  await settle();
  await input(page, 'test');
  assert.equal(window.sessionStorage.length, 0);
  last('search').reply({ results: [], total: 0 });
  await settle();
  window.history.pushState({}, '', '/playlists/PLexample');
  window.dispatchEvent(new window.PopStateEvent('popstate'));
  await settle();
  const path = 'playlists/PLexample/videos';
  last('playlists/PLexample').reply();
  last(path).reply({ total: 0, results: [], resultsIncomplete: true });
  await settle();
  await input(page, 'one');
  last(path).reply({ total: 0, results: [], metaCounts });
  await settle();
  await input(page, 'two');
  last(path).reply({ total: 0, results: [] });
  await settle();
  click('#search-nav');
  await tick(16);
  assert.equal(window.location.pathname, '/search');
  last('search').reply();
  await settle();
  assert.ok($(publicFilter));
});

test('channel count failures retry independently without replacing valid or inactive plugin totals', async t => {
  const { $, click, last, window } = await open(t, '/channels/UCexample', { holdBootstrap: true });
  const attempts = [];
  const channelVideoTabs = ['valid', 'invalid', 'retry'].map(id => ({
    id, label: id, capability: 'read',
    async count(channel) {
      attempts.push([id, channel.channel_id]);
      if (id === 'retry' && attempts.length === 3) throw new Error('unavailable');
      return { valid: 3, invalid: NaN, retry: 0 }[id];
    },
    async load() { return { videoIds: [], total: 0 }; },
  }));
  window.YTLibraryBrowserPlugins.register({ id: 'panel', channelVideoTabs });
  last('bootstrap').reply({
    ...responses['/api/bootstrap'],
    plugins: [{ id: 'panel', enabled: true, state: 'ready', capabilities: ['read'] }],
  });
  await settle();
  last('channels/UCexample').reply();
  await settle();
  last('history/activity').reply();
  last('history/search').reply();
  await settle();
  const tab = id => $('[data-channel-tab="plugin-panel-' + id + '"]').textContent;
  assert.equal(tab('valid'), 'valid (3)');
  assert.equal(tab('invalid'), 'invalid (0)');
  assert.equal(tab('retry'), 'retry (...)');
  last('videos').reply({ results: [] });
  click('[data-channel-tab="playlists"]');
  await settle();
  last('channels/UCexample/playlists').reply();
  await settle();
  assert.equal(tab('retry'), 'retry (0)');
  assert.equal(tab('valid'), 'valid (3)');
  assert.deepEqual(attempts, ['valid', 'invalid', 'retry', 'retry'].map(id => [id, 'UCexample']));
});

test('independent channel tabs retry a failed count and handle a zero fallback', async t => {
  const { $, click, last, requests } = await open(t, '/channels/UCexample?tab=playlists');
  last('channels/UCexample').reply();
  await settle();
  last('channels/UCexample/playlists').reply();
  await settle();
  last('history/search').reply({}, 503);
  await settle();
  click('[data-channel-tab="playlisted-videos"]');
  await settle();
  last('videos').reply({ total: 0, results: [] });
  await settle();
  assert.equal(requests('history/search').length, 2);
  last('history/search').reply({ totals: { watch_rows: 0 } });
  await settle();
  assert.match($('[data-channel-tab="history"]').textContent, /\(0\)/);
});

test('missing totals fall back to displayed History rows or zero', async t => {
  for (const watch of [[], null]) {
    const { $, last } = await open(t, '/channels/UCexample?tab=playlists');
    last('channels/UCexample').reply({ title: 'Channel without ID' });
    await settle();
    last('channels/UCexample/playlists').reply();
    await settle();
    last('history/search').reply({ watch });
    await settle();
    assert.equal($('[data-channel-tab="history"]').textContent, 'History (0)');
  }
});

test('back-forward cache restore rejects the old bootstrap, results and loading cleanup', async t => {
  const { window, $, last, tick, requests } = await open(t, '/search?q=session', { holdBootstrap: true });
  const hide = () => window.dispatchEvent(new window.PageTransitionEvent('pagehide', { persisted: true }));
  const show = () => window.dispatchEvent(new window.PageTransitionEvent('pageshow', { persisted: true }));
  const initial = last('bootstrap');
  hide();
  show();
  initial.reply();
  await settle();
  assert.equal(requests('search').length, 0);
  assert.equal($('#refresh').disabled, true);
  last('bootstrap').reply();
  await settle();
  await tick(16);
  const stale = last('search');
  hide();
  show();
  last('bootstrap').reply();
  await settle();
  await tick(16);
  last('search').reply(searchResult('Cobalt', { metaCounts: { videos: { public: 2 } } }));
  await settle();
  stale.reply(searchResult('Amber', { metaCounts: { videos: { public: 87 } } }));
  await settle();
  assert.equal(requests('search').length, 2);
  assert.equal($('#grid .playlist-title').textContent, 'Cobalt');
  assert.equal($(publicFilter).parentElement.querySelector('.meta-filter-count').textContent, '2');
  assert.equal($('#refresh').disabled, false);
});

test('a plugin refresh starts a new search and stale results cannot seed its facets', async t => {
  const { window, $, last, tick, requests } = await open(t, '/search?q=session', { holdBootstrap: true });
  let host;
  window.YTLibraryBrowserPlugins.register({
    id: 'example',
    search: { label: 'Example', defaultEnabled: true, fetch: async (_, api) => {
      host = api;
      return { total: 0, results: [] };
    } },
  });
  last('bootstrap').reply({ plugins: [{ id: 'example', enabled: true, state: 'ready' }] });
  await settle();
  await tick(16);
  const stale = last('search');
  const fresh = host.refreshSearch();
  await tick(16);
  assert.equal(requests('search').length, 2);
  stale.reply(searchResult('Old', { metaCounts: { videos: { public: 77 } } }));
  await settle();
  last('search').reply();
  await fresh;
  assert.equal($('#grid .playlist-title').textContent, 'Amber session');
  assert.equal($(publicFilter).parentElement.querySelector('.meta-filter-count').textContent, '1');
});

test('group memberships and restored disclosure survive load; a detail error can be retried', async t => {
  const page = await open(t, '/videos/example0001', {
    holdBootstrap: true, config: { navigationGroupTreeCollapsed: ['channel-group:top'] },
  });
  const { $, click, last } = page;
  const groups = [
    { group_key: 'top', name: 'Parent' }, { group_key: 'other', name: 'Sibling' },
    { group_key: 'sub', parent_key: 'top', name: 'Child' },
  ];
  const bootstrap = {
    groups, channelGroups: groups,
    memberships: ['p1', 'p2'].map(playlist_id => ({ group_key: 'sub', playlist_id })),
    channelMemberships: ['a', 'b'].map(channel_id => ({ group_key: 'sub', channel_id })),
  };
  const path = 'videos/example0001';
  last('bootstrap').reply(bootstrap);
  await settle();
  assert.equal($('[data-group-tree-toggle="channel-group:top"]').getAttribute('aria-expanded'), 'false');
  assert.equal($('[data-group-key="top"] .count').textContent, '2');
  for (const [error, expected] of [
    [{ message: 'missing' }, 'missing'], [{ error: 'not found' }, 'not found'], [{}, 'View fetch failed: 404'],
  ]) {
    last(path).reply(error, 404);
    await settle();
    assert.equal($('#empty').textContent, expected);
    click('#refresh');
    last('bootstrap').reply(bootstrap);
    await settle();
  }
  last(path).reply('not json', 502);
  await settle();
  assert.equal($('#empty').textContent, 'View fetch failed: 502');
  click('#refresh');
  last('bootstrap').reply(bootstrap);
  await settle();
  last(path).reply();
  await settle();
  assert.match($('#grid').textContent, /Amber session/);
});

test('a restored document keeps an unsaved note intact', async t => {
  const { window, $, requests, last } = await open(t, '/videos/example0001');
  last('videos/example0001').reply();
  await settle();
  const editor = $('[data-annotation-editor] textarea');
  editor.value = 'draft';
  for (const type of ['pagehide', 'pageshow']) {
    window.dispatchEvent(new window.PageTransitionEvent(type, { persisted: true }));
  }
  await settle();
  assert.equal(requests('bootstrap').length, 1);
  assert.equal($('[data-annotation-editor] textarea').value, 'draft');
});

test('two browser instances isolate identical keys and protect newer counts from older loads', async t => {
  const { window } = await open(t, '/search');
  const { createBrowser } = window.YTLibraryBrowserState;
  const amber = createBrowser();
  const cobalt = createBrowser();
  const a = amber.reads.channelCounts;
  const b = cobalt.reads.channelCounts;
  const key = 'example:history';
  const old = a.read(key, async () => 88);
  a.store(key, 2);
  b.store(key, 1);
  await old;
  assert.equal(a.peek(key), 2);
  assert.equal(b.peek(key), 1);
  const failed = a.read('other', async () => { throw new Error('late'); });
  a.store('other', 0);
  await assert.rejects(failed, /late/);
  assert.equal(a.peek('other'), 0);
  const { facets } = amber.reads.search;
  const partial = { resultsIncomplete: true, metaCounts: { videos: { public: 99 } } };
  assert.equal(facets.search(partial, 'q', 'video', 'clip'), partial);
  assert.equal(facets.search(responses['/api/search'], 'q', 'video', 'clip').metaCounts.videos.public, 1);
  amber.refresh();
  assert.equal(amber.reads.channelCounts.peek(key), null);
  assert.equal(cobalt.reads.channelCounts.peek(key), 1);
});

test('retired History activity cannot select a page or extend speculative work after navigation', async t => {
  const { window, click, last, requests, tick, $ } = await open(t, '/history?date=2026-07-02');
  const first = last('history/activity');
  click('#search-nav');
  await tick(16);
  first.reply();
  last('search').reply();
  await settle();
  assert.equal(requests('history/search').length, 0);
  assert.equal(window.location.pathname, '/search');
  click('#history-nav');
  await settle();
  last('history/search').reply();
  await settle();
  assert.ok($('.history-heatmap'));
  await tick(150);
  const warm = last('history/activity');
  assert.notEqual(warm, first);
  click('#search-nav');
  await tick(16);
  warm.reply({ activity: [{ watch_date: '2025-07-02', offset: 500 }] });
  await settle();
  assert.equal(requests('history/search').length, 1);
  assert.equal(window.location.pathname, '/search');
  assert.ok($('#loading-status').hidden);
});

const catalogPath = 'admin/plugin-packages';
function catalog(overrides = {}) {
  return {
    supported: true, token: 'offline', busy: false, operation: null, unlisted: [],
    plugins: [
      { id: 'example', name: 'Example', description: 'A plugin', can_toggle: true, enabled: true,
        installed: { version: '1', mode: 'editable', source: 'local' }, config_path: 'own.json',
        runtime: { state: 'ready', version: '1', message: 'loaded' }, reason: 'Editable',
        latest: { version: '2', release_url: 'https://example.test/' } },
      { id: 'empty', name: 'Empty', enabled: false, can_install: true },
      { id: 'other', name: 'Other', can_toggle: true, installed: { version: '1', mode: 'wheel' },
        runtime: { state: 'disabled' } },
    ], ...overrides,
  };
}

test('Admin shows catalog progress and enables recovery only while busy', async t => {
  const { $, last, tick, click, requests } = await open(t, '/admin');
  last(catalogPath).reply(catalog({ busy: true, unlisted: [{ id: 'manual' }],
    operation: { id: 'one', state: 'prepared', action: 'install', plugin_id: 'example', message: 'Waiting' } }));
  await settle();
  assert.match($('#pluginPackages').textContent, /Waiting/);
  assert.ok($('[data-action=refresh]').disabled);
  click('[data-action=recover]');
  click('[data-action=recover]');
  assert.equal(requests(catalogPath).length, 2);
  assert.deepEqual(JSON.parse(last(catalogPath).body), { action: 'recover' });
  last(catalogPath).reply({ ok: true });
  await settle();
  last(catalogPath).reply(catalog());
  await settle();
  assert.equal($('[data-action=recover]'), null);
  assert.equal($('[data-action=refresh]').disabled, false);
  await tick(15000);
  last(catalogPath).reply(catalog());
  await settle();
  assert.match($('#pluginPackages').textContent, /Example/);
});

test('Admin toggle requests go through the package controller once', async t => {
  const { window, last, requests } = await open(t, '/admin');
  const packages = window.YTLibraryPluginPackages;
  await assert.rejects(packages.setEnabled('unknown', true), /not in/);
  last(catalogPath).reply(catalog());
  await settle();
  const first = packages.setEnabled('example', false);
  await assert.rejects(packages.setEnabled('example', false), /current/);
  assert.equal(requests(catalogPath).length, 2);
  assert.deepEqual(JSON.parse(last(catalogPath).body), {
    action: 'disable', plugin_id: 'example', version: '', expected_version: '1',
  });
  last(catalogPath).reply({ ok: true });
  await settle();
  last(catalogPath).reply(catalog({ busy: true }));
  await first;
  await assert.rejects(packages.setEnabled('example', true), /current/);
});

test('Admin sends selected version for a fresh install', async t => {
  const { click, last, window } = await open(t, '/admin');
  window.confirm = () => true;
  const data = catalog();
  data.plugins[1].latest = { version: '1' };
  last(catalogPath).reply(data);
  await settle();
  click('[data-action=install]');
  assert.equal(last(catalogPath).headers.get('X-YT-Library-Token'), 'offline');
  assert.equal(last(catalogPath).headers.get('X-YT-Library-Admin'), '1');
  assert.equal(last(catalogPath).headers.get('X-YT-Library-Id'), window.YTLibraryClient.libraryId);
  assert.deepEqual(JSON.parse(last(catalogPath).body), {
    action: 'install', plugin_id: 'empty', version: '1', expected_version: '',
  });
});

test('Custom launch is read-only regardless of which Admin response arrives first', async t => {
  for (const first of ['catalog', 'status']) {
    const { $, window, last, requests, tick } = await open(t, '/admin');
    const status = () => last('admin/status').reply({
      ...responses['/api/admin/status'], plugins: [{ id: 'example', enabled: true, state: 'ready' }],
    });
    const inventory = busy => last(catalogPath).reply(catalog({ supported: false, busy }));
    if (first === 'status') status();
    else inventory(false);
    await settle();
    if (first === 'catalog') status();
    else inventory(false);
    await settle();
    assert.ok($('.plugin-enabled-toggle').disabled);
    assert.ok($('[data-action=refresh]').disabled);
    assert.ok($('[data-action=disable]').disabled);
    await assert.rejects(window.YTLibraryPluginPackages.setEnabled('example', false), /standard configured/);
    assert.equal(requests(catalogPath).length, 1);
    await tick(15000);
    inventory(true);
    await settle();
    assert.equal($('[data-action=recover]'), null);
    assert.ok($('.plugin-enabled-toggle').disabled);
  }
});

test('Admin disables the workstream toggle during a pending action and restores it after recovery', async t => {
  const { $, last, click, tick } = await open(t, '/admin');
  last('admin/status').reply({
    ...responses['/api/admin/status'], plugins: [{ id: 'example', enabled: true, state: 'ready' }],
  });
  last(catalogPath).reply(catalog());
  await settle();
  assert.equal($('.plugin-enabled-toggle').disabled, false);
  click('.plugin-enabled-toggle');
  assert.ok($('.plugin-enabled-toggle').disabled);
  last(catalogPath).reply({ ok: true });
  await settle();
  last(catalogPath).reply(catalog({ busy: true }));
  await settle();
  assert.ok($('.plugin-enabled-toggle').disabled);
  await tick(2000);
  last(catalogPath).reply(catalog());
  await settle();
  assert.equal($('.plugin-enabled-toggle').disabled, false);
});


test('shell and Admin bind their requests and streams to the document, not mutable settings', async t => {
  const page = await open(t, '/search?q=session');
  const id = page.window.YT_LIBRARY_CONFIG.libraryId;
  assert.match(id, /^[0-9a-f]{64}$/);
  const assertBound = request => {
    assert.equal(request.headers.get('X-YT-Library-Id'), id);
    assert.equal(request.mode, 'same-origin');
  };
  assertBound(page.last('bootstrap'));
  assertBound(page.last('search'));
  const admin = await open(t, '/admin');
  assertBound(admin.last('admin/cookies/status'));
  assertBound(admin.last('admin/plugin-packages'));
  for (const stream of admin.streams) assert.equal(new URL(stream.url).searchParams.get('_ytl'), id);
  admin.window.YT_LIBRARY_CONFIG.libraryId = 'replacement';
  const work = admin.window.YTLibraryAdminTransport.postBody('/api/admin/demo', {enabled: true});
  const post = admin.last('admin/demo');
  assertBound(post);
  assert.equal(post.method, 'POST');
  assert.equal(post.headers.get('Content-Type'), 'application/json');
  assert.equal(post.body, '{"enabled":true}');
  post.reply({ok: true});
  assert.ok((await work).ok);
});

test('retained Search ignores another library and legacy unscoped history', async t => {
  const page = await open(t, '/videos/example0001', {
    config: {libraryId: 'cobalt'},
    setup(win) {
      win.sessionStorage.setItem('yt-library-retained-search-url:amber', '/search?q=amber');
      win.sessionStorage.setItem('yt-library-retained-search-url', '/search?q=old');
    },
  });
  page.last('videos/example0001').reply();
  await settle();
  page.click('#search-nav');
  await page.tick(16);
  assert.equal(page.window.location.search, '');
  assert.equal(page.window.sessionStorage.getItem('yt-library-retained-search-url:amber'), '/search?q=amber');
});


test('changed target reports one reload notice, distinct from a maintenance conflict', async t => {
  const page = await open(t, '/admin');
  const client = page.window.YTLibraryClient;
  const route = '/api/settings/timezone';
  const maintenance = client.request(route);
  page.last('settings/timezone').reply({error: 'busy'}, 409);
  assert.equal((await maintenance).status, 409);
  assert.ok(page.$('[role=alert]#library-changed').hidden);
  for (let i = 0; i < 2; ++i) {
    const changed = client.request(route, {method: 'DELETE'});
    page.last('settings/timezone').reply({error: 'changed'}, 409, {'X-YT-Library-Changed': '1'});
    await assert.rejects(changed, /Request stopped/);
  }
  assert.equal(page.requests('settings/timezone').length, 3);
  assert.equal(page.document.querySelectorAll('[role=alert]#library-changed').length, 1);
  assert.match(page.$('#library-changed').textContent, /library changed.*Reload/);
});

test('Refresh keeps the last detail on target change and does not replay the request', async t => {
  const page = await open(t, '/videos/example0001', {holdBootstrap: true});
  page.last('bootstrap').reply();
  await settle();
  page.last('videos/example0001').reply();
  await settle();
  page.click('#refresh');
  page.last('bootstrap').reply({error: 'wrong library'}, 409, {'X-YT-Library-Changed': '1'});
  await settle();
  assert.match(page.$('#grid').textContent, /Amber/);
  assert.match(page.$('#view-meta').textContent, /Request stopped/);
  assert.match(page.$('#library-changed').textContent, /library changed.*Reload/);
  assert.equal(page.requests('bootstrap').length, 2);
});

test('binding is local to the library for cached images and versioned assets', async t => {
  const page = await open(t, '/search');
  const {YTLibraryClient: client, YTLibraryVideoCard: cards, YTLibraryCollectionCard: collections} = page.window;
  const paths = [cards.create({thumbnailPath: '/thumbs/cached.jpg'}),
    collections.create({title: 'local', thumbnailPath: 'thumbs/cached.jpg'})];
  for (const card of paths) {
    const src = new URL(card.querySelector('img').src);
    assert.equal(src.pathname, '/thumbs/cached.jpg');
    assert.equal(src.searchParams.get('_ytl'), client.libraryId);
  }
  const remote = 'https://images.example.com/photo.png';
  assert.equal(cards.create({thumbnailUrl: remote}).querySelector('img').src, remote);
  const plugin = new URL(client.resource('/plugins/demo/assets/demo.js?v=2'));
  assert.equal(plugin.searchParams.get('v'), '2');
  assert.equal(plugin.searchParams.get('_ytl'), client.libraryId);
  assert.throws(() => client.resource('//elsewhere.test/asset'), /local library/);
  await assert.rejects(client.request(remote), /local library/);
});


test('a document without an identity cannot silently create an unbound client', async t => {
  await assert.rejects(open(t, '/search', {config: {libraryId: ''}}), /Missing library identity/);
});
