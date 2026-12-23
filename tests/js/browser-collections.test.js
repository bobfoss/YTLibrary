const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const browserState = require('./browser-state');

const source = fs.readFileSync(path.join(process.cwd(), 'yt_library/templates/index.js'), 'utf8');
const browserSections = {
  history: {label: 'History'},
  videos: {label: 'Videos', detailLabel: 'Video'}, clips: {label: 'Clips', detailLabel: 'Clip'},
  playlists: {label: 'Playlists', detailLabel: 'Playlist'}, channels: {label: 'Channels', detailLabel: 'Channel'},
};
function load(context, ...names) {
  context.browserState ??= browserState({ clearTimeout });
  context.browserSections = browserSections;
  context.searchScopes = Object.keys(browserSections).filter(kind => kind !== 'history');
  vm.createContext(context);
  for (const name of names) {
    const start = source.search(new RegExp(`(?:async )?function ${name}\\(`));
    const end = start + source.slice(start).search(/\n}\r?\n/) + 2;
    assert.ok(start >= 0 && end > start, name);
    vm.runInContext(source.slice(start, end), context);
  }
  return context;
}

function setup() {
  const plugin = {id: 'example', collection: {sorts: ['newest', 'oldest', 'most_liked'], fetch: async () => ({total: 0, results: []})}};
  const context = {
    selected: '__collection__:example', search: {value: ''}, URLSearchParams,
    searchResultsSort: 'newest', searchSortExplicit: false, sortPreferences: {meta: 'oldest'},
    window: {location: {pathname: '/example', search: ''}},
    browserSearchPlugins: () => [plugin],
    browserPagePlugins: () => [], data: {plugins: []},
    browserPluginStatus: () => ({browserCollection: {path: '/example', label: 'Example'}}),
    paginationParams: () => new URLSearchParams('page=2'),
    appendUrlParams: (base, params) => `${base}?${params}`,
    applyPaginationParams: () => {},
    pluginSearchFilters: new Map(), filterPreferenceEnabled: () => false,
    syncPluginOptionGroups: () => {},
  };
  load(context, 'browserPluginSearchFilters', 'applyPluginSearchFilterLocation', 'appendPluginSearchFilterParams',
    'browserCollectionPlugins', 'activeBrowserCollection', 'browserCollectionUrl');
  return {plugin, context};
}

function titleHarness() {
  const {context, plugin} = setup();
  Object.assign(context, {
    document: {}, title: {}, viewIdentity: {}, defaultDocumentTitle: 'YT Library',
    historyNavigationDate: '', historyDayLabel: row => 'Date ' + row.watch_date,
    bottomPager: {hidden: true, replaceChildren() {}}, pagerHtml: () => '', currentLocationHasPaginationParams: () => false,
    finishPageBoundaryLanding() {}, pageSizeNumber: () => 10,
  });
  load(context, 'selectedEntityCategory', 'selectedViewLabel', 'beginViewTitle', 'updateDocumentTitle',
    'renderPager', 'remotePageInfo', 'hidePager');
  return {context, plugin};
}

test('all collection headings are immediate and tab numbers follow the confirmed page only', () => {
  const {context: c} = titleHarness();
  for (const [selected, scope, label] of [
    ['__history__', '', 'History'], ['__search__', 'videos', 'Videos'], ['__search__', 'clips', 'Clips'],
    ['__search__', 'playlists', 'Playlists'], ['__search__', 'channels', 'Channels'],
    ['__collection__:example', '', 'Example'], ['__search__', '', ''],
  ]) {
    Object.assign(c, {selected, activeSearchScope: scope, currentPage: 99});
    c.beginViewTitle();
    const base = label ? 'YT Library - ' + label : 'YT Library';
    assert.equal(c.document.title, base);
    assert.equal(c.title.textContent, label);
    c.renderPager(c.remotePageInfo(23, 3));
    assert.equal(c.document.title, base + (label ? ' page 3' : ' - page 3'));
    assert.equal(c.title.textContent, label);
    c.beginViewTitle();
    assert.equal(c.document.title, base);
    c.renderPager({page: 1, total: 23});
    assert.equal(c.document.title, base);
    c.renderPager({total: 0});
    assert.equal(c.document.title, base);
  }
});

test('detail names survive pagination within the item and never leak to the next item', () => {
  const {context: c} = titleHarness();
  for (const [kind, label] of [['video', 'Video'], ['clip', 'Clip'], ['channel', 'Channel'], ['playlist', 'Playlist']]) {
    c.selected = '__' + kind + '__:abc';
    c.beginViewTitle();
    assert.equal(c.document.title, 'YT Library - ' + label);
    c.updateDocumentTitle({itemTitle: 'An item'});
    assert.equal(c.document.title, 'YT Library - An item');
    if (kind === 'playlist') {
      c.title.textContent = 'An item with actions';
      c.title.childElementCount = 1;
    }
    c.renderPager({page: 2, total: 32});
    assert.equal(c.document.title, 'YT Library - An item page 2');
    c.beginViewTitle();
    assert.equal(c.document.title, 'YT Library - An item');
    if (kind === 'playlist') assert.equal(c.title.textContent, 'An item with actions');
    c.selected = '__' + kind + '__:other';
    c.beginViewTitle();
    assert.equal(c.title.textContent, label);
    assert.equal(c.document.title, 'YT Library - ' + label);
  }
});

test('history date replaces pagination and Today removes the date without reloading', async () => {
  const {context: c} = titleHarness();
  class Heatmap {}
  Object.assign(c, {selected: '__history__', historyNavigationDate: '2026-11-24',
    currentPage: 5, historyActivityYearOffset: 0, HTMLElement: Heatmap,
    viewContext: {querySelector: () => new Heatmap()}, updateCurrentUrl() {},
    scrollResultsToTop() {}, scheduleHistoryHeatmapCurrentDay() {}});
  load(c, 'jumpToCurrentHistoryActivity');
  c.beginViewTitle();
  assert.equal(c.document.title, 'YT Library - History');
  c.renderPager({page: 5, total: 100});
  assert.equal(c.document.title, 'YT Library - History Date 2026-11-24');
  c.currentPage = 1;
  c.renderPager({page: 1, total: 100});
  await c.jumpToCurrentHistoryActivity();
  assert.equal(c.document.title, 'YT Library - History');
});

test('future plugin collection uses the shared title before fetch and rejects stale results after navigation', async () => {
  const {context: c, plugin} = titleHarness();
  c.data.plugins = [
    {id: 'example', enabled: true, browserCollection: {label: 'Bookmarks', path: '/example', itemDetails: true}},
    {id: 'analysis', enabled: true, browserPage: {label: 'Reports', path: '/reports'}},
  ];
  let release;
  plugin.collection.fetch = () => new Promise(resolve => { release = resolve; });
  Object.assign(c, {
    pendingPageBoundaryLanding: '', currentPage: 2, viewTop: {classList: {toggle() {}, remove() {}}},
    meta: {}, empty: {}, grid: {replaceChildren() {}}, viewContext: {querySelector: () => null, replaceChildren() {}},
    searchResultsRendered: true, syncSearchFiltersForSelection() {},
    stopSearchProgress() {}, stopSearchMetaProgress() {}, unmountBrowserPage() {}, syncSidebarSelection() {},
    scopedVideoDetailSearchActive: () => false, showSearchProgress() {}, browserPluginHost: () => ({}),
    browserPagePlugins: () => [{id: 'analysis'}], renderBrowserPage() {},
    prepareBrowserSearchResultPresentations: async () => new Map(), stopSearchFilterProgress() {},
    rightPanelListMetaHtml: () => '', searchResultsSortHtml: () => '', appendPluginSearchWarnings() {},
    renderCollectionSearchFilters() {}, refreshBrowserFilterCounts() {}, applyCardLayout() {},
    decorateEntityCardBatch() {}, cardLayoutFor: () => 'compact', scheduleAdjacentPagePrefetch() {},
    searchResultCardFor: () => ({}),
  });
  load(c, 'browserPluginStatus', 'selectionFromLocation', 'fetchOmniSearch', 'renderCurrentView');
  const work = c.renderCurrentView();
  assert.equal(c.title.textContent, 'Bookmarks');
  assert.equal(c.document.title, 'YT Library - Bookmarks');
  await Promise.resolve();
  release({results: [{}], total: 11, limit: 10, offset: 10});
  await work;
  assert.equal(c.document.title, 'YT Library - Bookmarks page 2');
  c.currentPage = 1;
  const stale = c.renderCurrentView();
  await Promise.resolve();
  assert.equal(c.document.title, 'YT Library - Bookmarks');
  c.window.location.pathname = '/reports';
  c.selected = c.selectionFromLocation();
  await c.renderCurrentView();
  release({results: [], total: 0});
  await stale;
  assert.equal(c.title.textContent, 'Reports');
  assert.equal(c.document.title, 'YT Library - Reports');
});

function setupSearch() {
  const {plugin, context} = setup();
  plugin.search = {filters: [
    {key: 'first', label: 'First', hashParam: 'example-first', disabledPreferenceKey: 'plugins.example.filters.hide_first'},
    {key: 'second', label: 'Second', hashParam: 'example-second', disabledPreferenceKey: 'plugins.example.filters.hide_second'},
  ]};
  Object.assign(context, {
    selected: '__search__', activeSearchPreset: '', activeSearchScope: '',
    searchPlaylistGroupKey: '', searchChannelGroupKey: '', currentPage: 1,
    searchPresetDefinition: () => null, activeSearchFields: () => new Set(['titles']),
    applicableSearchFields: () => [{ dataset: { searchField: 'titles' }, checked: true, defaultChecked: true }],
    searchMetaParamNames: {}, searchOptInMetaFilters: [],
    browserVideoFacetDefinition: () => null, browserClipFacetDefinition: () => null,
    searchKindEnabled: () => false, preferredSearchResultsSort: () => 'newest',
  });
  load(context, 'appendUrlParams', 'searchFieldDefaultChecked', 'browserResultSearchPlugins', 'nativeSearchFieldApplies',
    'removeStandaloneSearchParams', 'searchUrl');
  return {plugin, context};
}

test('opt-in search fields honor defaults and round-trip explicit selections through URLs', () => {
  const {plugin, context} = setupSearch();
  const titleField = {dataset: {searchField: 'titles'}, checked: true, defaultChecked: true};
  Object.assign(context, {
    searchFields: [titleField], document: {createElement: () => ({dataset: {}, append() {}}), createTextNode: String},
    searchInFields: {append() {}}, bindSearchField() {},
    pluginSearchVisibility: new Map(), defaultSearchMetaVisibility: {}, searchMetaVisibility: {},
    browserSearchPlugin: () => plugin, searchOptInKeys: () => [],
    searchSortOptions: new Set(['newest']), currentBrowserUrl: () => '/search',
    updateSearchUrl() {},
  });
  load(context, 'registerBrowserPluginSearchField', 'activeSearchFields', 'applicableSearchFields',
    'searchFieldParamValue', 'resetSearchMetaVisibility', 'applySearchLocation', 'applyMetaFilterParam',
    'searchSortAllowed', 'activateSearchPreset');
  context.applySearchPresetState = () => context.resetSearchMetaVisibility();
  context.registerBrowserPluginSearchField(plugin, {
    definition: {defaultEnabled: false}, key: 'example', labelText: 'Example',
  });
  const optInField = context.searchFields[1];
  assert.equal(optInField.checked, false);
  context.applySearchLocation('/search', new URLSearchParams());
  assert.equal(titleField.checked, true);
  assert.equal(optInField.checked, false);
  assert.equal(context.searchUrl(), '/search');

  for (const title of [true, false]) for (const optIn of [true, false]) {
    titleField.checked = title;
    optInField.checked = optIn;
    const url = context.searchUrl();
    if (title && optIn) assert.equal(new URLSearchParams(url.split('?')[1]).get('in'), 'example,titles');
    context.applySearchLocation('/search', new URLSearchParams(url.split('?')[1]));
    assert.equal(titleField.checked, title);
    assert.equal(optInField.checked, optIn);
  }

  optInField.checked = true;
  context.searchPresetDefinition = () => ({kind: 'videos'});
  context.setBrowserUrl = () => true;
  context.activateSearchPreset('videos');
  assert.equal(titleField.checked, true);
  assert.equal(optInField.checked, false);
});

test('channel lists omit Titles and channel details omit Channels from controls, requests and links', () => {
  const {context: c, plugin} = setupSearch();
  const field = (key, pluginId) => {
    const label = {dataset: {browserPluginSearchField: pluginId}, style: {}};
    return {dataset: {searchField: key}, checked: true, defaultChecked: true, closest: () => label};
  };
  const channels = field('channel_names');
  const titles = field('titles');
  const provider = field('example', plugin.id);
  const urls = [];
  Object.assign(c, {
    searchFields: [channels, titles, field('descriptions'), field('ids'), field('notes'), field('tags'), provider],
    browserPlugins: new Map([[plugin.id, plugin]]), browserPluginSupports: () => true,
    browserSearchFieldAppliesToCurrentContext: () => c.searchContextKind() === 'videos',
    defaultHistorySearchFields: ['channel_names', 'descriptions', 'ids', 'titles'],
    searchPresetDefinition: key => key === 'channels' ? {kind: 'channels'} : null,
    applySearchPresetState() {}, searchOptInKeys: () => [], searchMetaVisibility: {},
    searchSortOptions: new Set(['newest']), pluginSearchVisibility: new Map(),
    history: {replaceState: (_state, _title, url) => urls.push(url)},
  });
  load(c, 'syncSearchFieldVisibility', 'searchContextKind', 'selectedEntityCategory',
    'activeSearchFields', 'applicableSearchFields', 'searchFieldParamValue',
    'applySearchLocation', 'applyMetaFilterParam', 'searchSortAllowed');
  c.window.location.pathname = '/channels';
  c.applySearchLocation('/channels', new URLSearchParams());
  c.syncSearchFieldVisibility();
  assert.equal(titles.closest().hidden, true);
  assert.equal(titles.disabled, true);
  assert.equal(channels.closest().hidden, false);
  assert.equal(c.searchFieldParamValue(), 'channel_names,descriptions,ids,notes,tags');
  assert.equal(c.searchUrl(), '/channels');
  for (const [selected, scope] of [['__channel__:example', 'videos'], ['__search__', 'videos'],
    ['__search__', 'playlists'], ['__search__', 'clips'], ['__search__', ''], ['__history__', '']]) {
    Object.assign(c, {selected, activeSearchScope: scope});
    c.syncSearchFieldVisibility();
    const channelDetail = selected.startsWith('__channel__:');
    assert.equal(channels.closest().hidden, channelDetail);
    assert.equal(channels.disabled, channelDetail);
    assert.equal(c.activeSearchFields().has('channel_names'), !channelDetail);
    assert.equal(titles.closest().hidden, false);
    assert.equal(c.activeSearchFields().has('titles'), true);
    assert.equal(provider.disabled, scope !== 'videos');
  }
  assert.equal(c.searchFieldParamValue(), 'channel_names,descriptions,ids,titles');
  c.selected = '__search__';
  c.applySearchLocation('/channels', new URLSearchParams('q=needle&in=channel_names,titles&page=2'));
  c.syncSearchFieldVisibility();
  assert.equal(urls.pop(), '/channels?q=needle&in=channel_names&page=2');
  assert.equal(c.searchFieldParamValue(), 'channel_names');
  c.applySearchLocation('/channels', new URLSearchParams('in=titles'));
  assert.equal(urls.pop(), '/channels?in=__none__');
  assert.equal(c.activeSearchFields().size, 0);
});

test('home-only search field defaults keep scoped fields enabled and explicit home choices shareable', () => {
  const {plugin, context} = setupSearch();
  Object.assign(context, {
    searchFields: [], document: {createElement: () => ({dataset: {}, append() {}}), createTextNode: String},
    searchInFields: {append() {}}, bindSearchField() {},
    applySearchPresetState() {}, pluginSearchVisibility: new Map(), searchOptInKeys: () => [],
    searchMetaVisibility: {},
    searchSortOptions: new Set(['newest']), currentBrowserUrl: () => '/search',
    updateSearchUrl() {},
  });
  load(context, 'registerBrowserPluginSearchField', 'activeSearchFields', 'applicableSearchFields',
    'searchFieldParamValue', 'applySearchLocation', 'applyMetaFilterParam', 'searchSortAllowed');
  context.registerBrowserPluginSearchField(plugin, {
    definition: {homeDefaultEnabled: false}, key: 'example', labelText: 'Example',
  });
  const field = context.searchFields[0];
  context.applySearchLocation('/search', new URLSearchParams());
  assert.equal(field.checked, false);
  assert.equal(context.searchUrl(), '/search');
  field.checked = true;
  assert.equal(context.searchUrl(), '/search?in=example');
  context.applySearchLocation('/search', new URLSearchParams('in=example'));
  assert.equal(field.checked, true);
  context.applySearchLocation('/videos', new URLSearchParams());
  assert.equal(field.checked, true);
  assert.equal(context.searchUrl(), '/videos');
});

test('a saved empty video facet cannot disable Videos on the home page', () => {
  const {plugin, context} = setupSearch();
  plugin.search.videoFacet = {
    presentHashParam: 'with-example', absentHashParam: 'without-example',
    presentDisabledPreferenceKey: 'plugins.example.hide_present',
    absentDisabledPreferenceKey: 'plugins.example.hide_absent',
  };
  const facet = {present: false, absent: false};
  const preferences = new Set(Object.values(plugin.search.videoFacet).filter(key => key.startsWith('plugins.')));
  const searchField = {dataset: {searchField: 'example', homeDefaultEnabled: 'false'}, defaultChecked: true};
  Object.assign(context, {
    searchFields: [searchField], searchMetaVisibility: {}, defaultSearchMetaVisibility: {},
    filterPreferenceEnabled: key => preferences.has(key),
    saveFilterPreference: (key, enabled) => enabled ? preferences.add(key) : preferences.delete(key),
    browserSearchPlugin: () => null, browserVideoFilterPlugins: () => [plugin],
    browserVideoFacetDefinition: item => item?.search?.videoFacet,
    browserVideoFacetState: () => facet, searchKindFacetKeys: () => [], searchOptInKeys: () => [],
    searchSortOptions: new Set(['newest']), currentBrowserUrl: () => '/search',
    updateSearchUrl() {},
  });
  load(context, 'defaultBrowserVideoFacetVisibility', 'resetSearchMetaVisibility', 'applySearchPresetState',
    'browserVideoFacetPresetBaseline', 'applySearchLocation', 'applyMetaFilterParam', 'searchSortAllowed',
    'searchKindEnabled', 'saveBrowserVideoFacetPreferences');

  context.applySearchLocation('/search', new URLSearchParams());
  assert.equal(context.searchKindEnabled('videos'), true);
  assert.deepEqual(facet, {present: true, absent: true});
  assert.equal(searchField.checked, false);
  assert.equal(context.searchUrl(), '/search');

  Object.assign(facet, {present: false, absent: false});
  const explicit = new URL(context.searchUrl(), 'http://example.test').searchParams;
  assert.equal(explicit.get('with-example'), '0');
  assert.equal(explicit.get('without-example'), '0');
  context.applySearchLocation('/search', explicit);
  assert.equal(context.searchKindEnabled('videos'), false);

  preferences.delete(plugin.search.videoFacet.absentDisabledPreferenceKey);
  context.applySearchLocation('/search', new URLSearchParams());
  assert.deepEqual(facet, {present: false, absent: true});
  facet.absent = false;
  context.saveBrowserVideoFacetPreferences(plugin);
  assert.deepEqual([...preferences], [plugin.search.videoFacet.presentDisabledPreferenceKey]);
  context.applySearchLocation('/search', new URLSearchParams());
  assert.deepEqual(facet, {present: false, absent: true});
  assert.equal(context.searchUrl(), '/search');
});

test('blank Search URLs stay clean for every saved provider filter combination', () => {
  const {plugin, context} = setupSearch();
  for (const first of [true, false]) for (const second of [true, false]) {
    context.filterPreferenceEnabled = key => key.endsWith('hide_first') ? !first : !second;
    for (const query of ['', '   ']) {
      context.search.value = query;
      context.applyPluginSearchFilterLocation(plugin);
      assert.equal(context.searchUrl(), '/search');
      assert.deepEqual({...context.browserPluginSearchFilters(plugin)}, {first, second});
      const api = new URLSearchParams();
      context.appendPluginSearchFilterParams(api, plugin, true);
      assert.deepEqual(JSON.parse(api.get('plugin_filters_example')), {first, second});
      // A fresh page restores the same saved choices without URL options.
      context.pluginSearchFilters.clear();
      context.applyPluginSearchFilterLocation(plugin, new URLSearchParams());
      assert.deepEqual({...context.browserPluginSearchFilters(plugin)}, {first, second});
    }
    context.search.value = 'needle';
    assert.equal(context.searchUrl(), `/search?q=needle&example-first=${+first}&example-second=${+second}`);
    context.search.value = '';
    assert.equal(context.searchUrl(), '/search');
  }
});

test('explicit provider URLs override saved filters and remain shareable with a query', () => {
  const {plugin, context} = setupSearch();
  context.filterPreferenceEnabled = key => key.endsWith('hide_second');
  const explicit = new URLSearchParams('q=needle&example-first=0&example-second=1');
  context.applyPluginSearchFilterLocation(plugin, explicit);
  context.search.value = explicit.get('q');
  assert.equal(context.searchUrl(), `/search?${explicit}`);
  context.pluginSearchFilters.clear();
  context.applyPluginSearchFilterLocation(plugin, explicit);
  assert.deepEqual({...context.browserPluginSearchFilters(plugin)}, {first: false, second: true});
  // Legacy blank links still parse; URL generation does not change their in-memory selection.
  context.search.value = '';
  context.applyPluginSearchFilterLocation(plugin, new URLSearchParams('example-first=0&example-second=1'));
  assert.equal(context.searchUrl(), '/search');
  assert.deepEqual({...context.browserPluginSearchFilters(plugin)}, {first: false, second: true});
  assert.match(context.browserCollectionUrl(plugin), /example-first=0&example-second=1/);
});

test('rapid global query edits finish at clean Search without resetting provider filters', () => {
  const {plugin, context} = setupSearch();
  context.filterPreferenceEnabled = key => key.endsWith('hide_second');
  context.applyPluginSearchFilterLocation(plugin);
  const timers = new Map();
  let serial = 0;
  let input;
  let renders = 0;
  const urls = [];
  Object.assign(context, {
    searchInputTimer: null, activeBrowserCollection: () => null, renderGroups: () => {},
    updateSearchUrl: () => { urls.push(context.searchUrl()); return true; },
    setTimeout: callback => { timers.set(++serial, callback); return serial; },
    clearTimeout: id => timers.delete(id), render: () => { renders++; },
  });
  context.search.addEventListener = (_, callback) => { input = callback; };
  const start = source.indexOf("search.addEventListener('input',");
  vm.runInContext(source.slice(start, source.indexOf("\nhistoryNav?.addEventListener", start)), context);
  for (const value of ['n', 'ne', 'needle', '']) { context.search.value = value; input(); }
  assert.equal(timers.size, 1);
  for (const callback of timers.values()) callback();
  assert.equal(renders, 1);
  assert.equal(urls.at(-1), '/search');
  assert.match(urls.at(-2), /q=needle&example-first=1&example-second=0/);
  assert.deepEqual({...context.browserPluginSearchFilters(plugin)}, {first: true, second: false});
});

test('collection deep links restore query, page and sort without applying native search filters', () => {
  const {context} = setup();
  load(context, 'selectionFromLocation');
  context.window.location.search = '?q=thread-id&page=2&sort=most_liked';
  let page;
  context.applyPaginationParams = params => { page = params.get('page'); };
  assert.equal(context.selectionFromLocation(), '__collection__:example');
  assert.equal(context.search.value, 'thread-id');
  assert.equal(context.searchResultsSort, 'most_liked');
  assert.equal(page, '2');
  assert.equal(context.browserCollectionUrl(context.browserSearchPlugins()[0]), '/example?page=2&q=thread-id&sort=most_liked');
  context.window.location.search = '';
  context.selectionFromLocation();
  assert.equal(context.search.value, '');
  assert.equal(context.searchResultsSort, 'oldest');
});

test('enabled collection items have stable local links and resolve independently of the collection list', () => {
  const {context} = setup();
  const definition = {path: '/example', label: 'Example', itemDetails: true};
  context.data.plugins = [{id: 'example', enabled: true, browserCollection: definition}];
  context.browserPluginStatus = id => context.data.plugins.find(plugin => plugin.id === id);
  load(context, 'selectionFromLocation', 'localCollectionItemHref', 'localViewHref');
  const path = context.localCollectionItemHref('example', '-item_123');
  assert.equal(path, '/example/-item_123');
  context.window.location.pathname = path;
  context.selected = context.selectionFromLocation();
  assert.equal(context.selected, '__collection_item__:example:-item_123');
  assert.equal(context.localViewHref(context.selected), path);
  assert.equal(context.activeBrowserCollection(), null);
  assert.equal(context.localCollectionItemHref('example', '../other'), '');
  assert.equal(context.localCollectionItemHref('disabled', 'record'), '');
});

test('blank collection requests only its provider, independent of disabled global search fields', async () => {
  const {plugin, context} = setup();
  context.currentPage = 2;
  context.pageSizeNumber = () => 50;
  context.browserPluginHost = id => ({id});
  context.searchFieldParamValue = () => { throw new Error('Native filters must not apply'); };
  const requests = [];
  plugin.collection.fetch = async (request, host) => {
    requests.push({request, host});
    return {total: 75, limit: 50, offset: 50, results: [{id: 'thread'}]};
  };
  load(context, 'fetchOmniSearch');
  const payload = await context.fetchOmniSearch('');
  assert.equal(requests.length, 1);
  assert.equal(requests[0].request.query, '');
  assert.equal(requests[0].request.offset, 50);
  assert.equal(requests[0].request.sort, 'newest');
  assert.equal(payload.counts.plugins.example, 75);
  assert.equal(payload.results[0].kind, 'plugin');
  assert.equal(payload.results[0].pluginId, 'example');
});

test('collection pages share the Search cache and isolate provider inputs and presentation state', async () => {
  const {plugin, context: c} = setup();
  const other = {id: 'other', collection: plugin.collection};
  const filters = {first: true};
  c.pluginSearchFilters.set(plugin.id, filters);
  c.pluginSearchFilters.set(other.id, filters);
  c.browserSearchPlugins = () => [plugin, other];
  c.browserPluginHost = id => ({id});
  c.pageSizeNumber = () => 50;
  const requests = [];
  plugin.collection.fetch = async (request, host) => {
    requests.push({request, host});
    return {total: 1, results: [{id: requests.length}]};
  };
  load(c, 'fetchOmniSearch');
  const first = c.fetchOmniSearch('text', 1);
  filters.first = false;
  (await first).results[0].item.decorated = true;
  assert.equal(requests[0].request.filters.first, true);
  assert.equal(c.browserState.reads.search.pages.size, 1);
  await c.fetchOmniSearch('text', 1);
  filters.first = true;
  const hit = await c.fetchOmniSearch('text', 1);
  assert.deepEqual({...hit.results[0].item}, {id: 1});
  await c.fetchOmniSearch('another', 1);
  await c.fetchOmniSearch('text', 2);
  c.searchResultsSort = 'oldest';
  await c.fetchOmniSearch('text', 1);
  c.pageSizeNumber = () => 100;
  await c.fetchOmniSearch('text', 1);
  c.selected = '__collection__:other';
  const second = await c.fetchOmniSearch('text', 1);
  assert.equal(second.results[0].item.id, 7);
  assert.equal(requests[6].host.id, 'other');
  assert.equal(c.browserState.reads.search.pages.size, 6);
});

test('failed and partial collection pages retry and retired requests cannot refill the cache', async () => {
  const {plugin, context: c} = setup();
  Object.assign(c, {currentPage: 1, pageSizeNumber: () => 50, browserPluginHost: () => ({})});
  load(c, 'fetchOmniSearch');
  const read = () => c.fetchOmniSearch('');
  plugin.collection.fetch = async () => { throw new Error('offline'); };
  await assert.rejects(read(), /offline/);
  for (const partial of [{resultsIncomplete: true}, {pluginErrors: [{message: 'missing'}]}]) {
    plugin.collection.fetch = async () => ({...partial, results: []});
    await read();
    assert.equal(c.browserState.reads.search.pages.size, 0);
  }
  let release;
  plugin.collection.fetch = () => new Promise(resolve => { release = resolve; });
  const retired = read();
  await Promise.resolve();
  c.browserState.invalidateSearch();
  plugin.collection.fetch = async () => ({total: 1, results: [{id: 'fresh'}]});
  await read();
  release({total: 1, results: [{id: 'old'}]});
  await retired;
  assert.equal((await read()).results[0].item.id, 'fresh');
  c.browserState.invalidateAnnotations();
  assert.equal(c.browserState.reads.search.pages.size, 0);
});

test('collection shows only its provider sidebar options and restores native controls on leaving', () => {
  const {context, plugin} = setupSearch();
  context.selected = '__collection__:example';
  plugin.search.label = 'Example';
  context.applyPluginSearchFilterLocation(plugin);
  Object.assign(context, {
    searchFilters: {hidden: false}, searchFilterTree: {hidden: false},
    collectionSearchFilters: {hidden: true, innerHTML: ''}, escapeHtml: String,
    searchInFields: {querySelectorAll: () => []},
    searchContextKind: () => '', renderedSearchFilterContext: '',
    syncSearchFieldVisibility: () => {},
    renderedMetaFilterTreeGroups: new Map(), hideEmptyFilters: true,
  });
  load(context, 'browserSearchFilterGroups', 'browserSearchFilterOptionsHtml', 'renderCollectionSearchFilters',
    'registerMetaFilterTreeGroup', 'metaFilterControlsHtml', 'metaFilterChildrenHtml', 'visibleMetaFilterDefinitions',
    'metaFilterCount', 'filterCountText',
    'usesSearchFacets', 'syncSearchFiltersForSelection');
  context.syncSearchFiltersForSelection();
  assert.equal(context.searchFilters.hidden, true);
  assert.equal(context.searchFilterTree.hidden, true);
  assert.equal(context.collectionSearchFilters.hidden, false);
  assert.match(context.collectionSearchFilters.innerHTML, /data-plugin-search-option="example:first"/);
  assert.match(context.collectionSearchFilters.innerHTML, /data-meta-child-filter="search-options-example-0"/);
  assert.doesNotMatch(context.collectionSearchFilters.innerHTML, /data-meta-all-filter|data-search-kind-filter/);
  assert.equal(context.search.placeholder, 'Search example');
  context.selected = '__collection_item__:example:track';
  context.syncSearchFiltersForSelection();
  assert.equal(context.collectionSearchFilters.hidden, true);
  assert.equal(context.collectionSearchFilters.innerHTML, '');
  assert.equal(context.searchFilters.hidden, true);
  context.selected = '__search__';
  context.syncSearchFiltersForSelection();
  assert.equal(context.searchFilters.hidden, false);
  assert.equal(context.searchFilterTree.hidden, false);
  assert.equal(context.collectionSearchFilters.hidden, true);
  assert.equal(context.collectionSearchFilters.innerHTML, '');
  assert.equal(context.search.placeholder, 'Search everything');
});

test('the shared video facet tree cascades to provider controls and search options', () => {
  const {context, plugin} = setupSearch();
  plugin.search.label = 'Example';
  context.filterPreferenceEnabled = key => key.endsWith('hide_second');
  context.applyPluginSearchFilterLocation(plugin);
  const presence = {present: true, absent: false};
  const authorsGroup = 'search-options-example-0';
  const authorInputs = ['first', 'second'].map((metaTreeKey, index) => ({
    checked: index === 0, dataset: {metaTreeGroup: authorsGroup, metaTreeKey},
  }));
  Object.assign(context, {
    renderedMetaFilterTreeGroups: new Map(), searchFilterRegion: {querySelectorAll: selector => (
      selector === `[data-meta-child-filter="${authorsGroup}"]` || selector === '[data-meta-tree-group]' ? authorInputs : []
    )},
    escapeHtml: String, searchFilterTreeExpanded: new Set(['facet:plugin-example', 'facet:plugin-example-present']),
    browserVideoFilterPlugins: () => [plugin], browserClipFilterPlugins: () => [],
    browserResultSearchPlugins: () => [], browserVideoFacetDefinition: () => ({}),
    browserVideoFacetState: () => presence, searchKindEnabled: () => true,
    searchContextKind: () => '', uploaderCategoryMetaFilterDefinitions: () => [],
    visibleVideoMetaFilterDefinitions: () => [], completionMetaFilterDefinitions: () => [],
    hideEmptyFilters: true, partialCompletionMinimumPercent: 1,
    searchMetaVisibility: {}, parentFilterCheckboxHtml: () => '<input data-presence-parent>',
    browserSearchPlugin: () => null, searchKindFacetKeys: () => [], syncMetaFilterGroup() {},
  });
  for (const name of ['videoType', 'broadcastStatus', 'video', 'reaction', 'playlistMembership',
    'aiDisclosure', 'note', 'playlistOwnership', 'playlistAvailability', 'channelSubscription', 'channelNotification', 'channelStatus']) {
    context[`${name}MetaFilterDefinitions`] = [];
  }
  load(context, 'browserSearchFilterGroups', 'browserSearchFilterOptionsHtml', 'searchFilterTreeChildrenId',
    'searchFilterTreeNodeId', 'searchFilterTreeToggleHtml', 'filterCountText', 'searchFacetHtml', 'searchMetaFiltersHtml',
    'visibleMetaFilterDefinitions', 'metaFilterChildrenHtml', 'metaFilterCount', 'registerMetaFilterTreeGroup',
    'metaFilterGroupVisibility', 'metaFilterGroupExcludedKeys', 'setMetaFilterGroupState', 'setMetaFilterGroup',
    'setRenderedMetaFilterBranch', 'setRenderedMetaFilterGroup', 'enableMetaFilterAncestors', 'setMetaFilterBranch',
    'setSearchKindFilter');
  const pluginCounts = present => ({videoPlugins: {example: {present, absent: 3}}});
  const loading = context.searchMetaFiltersHtml();
  assert.match(loading, /data-search-tree-node="facet:plugin-example"/);
  assert.match(loading, /id="search-filter-tree-facet-plugin-example"[^>]*data-search-tree-children\s+hidden/);
  assert.doesNotMatch(loading, /data-search-plugin-facet-filter="video:example:|data-plugin-search-option="example:/);
  const zeroPresence = context.searchMetaFiltersHtml(pluginCounts(0));
  assert.doesNotMatch(zeroPresence, /data-search-plugin-facet-filter="video:example:present"/);
  const counted = context.searchMetaFiltersHtml(pluginCounts(2), null, null, null, null, null, null, null,
    null, true, {example: {first: 2, second: null}});
  assert.match(counted, /data-plugin-search-option="example:first"[\s\S]*?First <span class="meta-filter-count">2</);
  assert.match(counted, /data-plugin-search-option="example:second"[\s\S]*?Count unavailable\. Use Refresh to retry\.">\?/);
  for (const [counts, exact] of [[pluginCounts(2), true], [null, false]]) {
    const html = context.searchMetaFiltersHtml(counts, null, null, null, null, null, null, null, null, exact);
    assert.equal((html.match(/data-plugin-search-option="example:first"/g) || []).length, 1);
    assert.match(html, /data-search-tree-node="facet:plugin-example"/);
    assert.match(html, /id="search-filter-tree-facet-plugin-example"[^>]*data-search-tree-children\s*>/);
    assert.match(html, /data-plugin-search-option="example:first"\s+checked/);
    assert.doesNotMatch(html, /data-plugin-search-option="example:second"\s+checked/);
    assert.match(html, /data-search-tree-node="facet:plugin-example-present"[\s\S]*?data-search-plugin-facet-filter="video:example:present"[\s\S]*?class="meta-filter-nested-content"[\s\S]*?data-meta-child-filter="search-options-example-0"[^>]*data-plugin-search-option="example:first"/);
    assert.match(html, /id="search-filter-tree-facet-plugin-example-present"[^>]*data-search-tree-children\s*>/);
    if (counts) assert.ok(html.indexOf('data-search-plugin-facet-filter="video:example:absent"')
      < html.indexOf('class="meta-filter-nested-option"'));
  }
  const parent = context.renderedMetaFilterTreeGroups.get('search-plugin-example');
  const authors = context.renderedMetaFilterTreeGroups.get(authorsGroup);
  assert.equal(parent.visibility, presence);
  assert.equal(authors.pluginId, 'example');
  assert.equal(authors.visibility, context.browserPluginSearchFilters(plugin));
  assert.equal(parent.childGroups.get('present'), authorsGroup);
  context.setMetaFilterBranch('search-plugin-example', 'present', false);
  assert.deepEqual(authorInputs.map(input => input.checked), [false, false]);
  const api = new URLSearchParams();
  context.appendPluginSearchFilterParams(api, plugin, true);
  assert.deepEqual(JSON.parse(api.get('plugin_filters_example')), {first: false, second: false});
  assert.doesNotMatch(context.searchMetaFiltersHtml(pluginCounts(2)), /data-plugin-search-option="example:first"\s+checked/);
  context.setMetaFilterBranch(authorsGroup, 'second', true);
  assert.equal(presence.present, true);
  assert.deepEqual({...context.browserPluginSearchFilters(plugin)}, {first: false, second: true});
  context.setMetaFilterGroup('search-plugin-example', false);
  assert.deepEqual(authorInputs.map(input => input.checked), [false, false]);
  context.setSearchKindFilter('videos', true);
  assert.deepEqual(authorInputs.map(input => input.checked), [true, true]);
  assert.deepEqual({...context.browserPluginSearchFilters(plugin)}, {first: true, second: true});
  context.searchFilterTreeExpanded.delete('facet:plugin-example-present');
  assert.match(context.searchMetaFiltersHtml(pluginCounts(2)),
    /id="search-filter-tree-facet-plugin-example-present"[^>]*data-search-tree-children\s+hidden/);
  context.registerMetaFilterTreeGroup(context.browserSearchFilterGroups(plugin)[0]);
  assert.equal(context.renderedMetaFilterTreeGroups.get(authorsGroup).parents.length, 0);
  presence.present = false;
  context.setMetaFilterBranch(authorsGroup, 'second', true);
  assert.equal(presence.present, false);
  context.browserVideoFilterPlugins = () => [];
  assert.doesNotMatch(context.searchMetaFiltersHtml(), /data-plugin-search-option/);
});

test('optional provider counts update the shared facets without applying a stale query response', async () => {
  const {context, plugin} = setupSearch();
  let resolveCounts;
  plugin.search.fetchFilterCounts = ({query}) => new Promise(resolve => {
    assert.equal(query, context.search.value);
    resolveCounts = resolve;
  });
  const renders = [];
  Object.assign(context, {
    renderedSearchFilterPayload: {pluginFilterCounts: {music: {sample: 7}}},
    browserVideoFilterPlugins: () => [plugin], browserPluginHost: () => ({}),
    fetchViewData: url => new Promise(resolve => {
      const params = new URL(url, 'http://example.test').searchParams;
      assert.equal(params.get('q'), context.search.value);
      assert.equal(params.get('video_option_count_plugin'), 'example');
      assert.equal(params.get('video_type'), 'livestream');
      resolveCounts = counts => resolve({filterCounts: counts});
    }),
    renderSearchMetaFilters: payload => renders.push(payload.pluginFilterCounts),
    renderCollectionSearchFilters: (collection, counts) => renders.push(counts),
  });
  load(context, 'fetchBrowserFilterCounts', 'refreshBrowserFilterCounts');
  context.browserState.invalidateView();
  context.search.value = 'before';
  context.refreshBrowserFilterCounts(null, 'before', 1, 'q=before&video_type=livestream');
  context.search.value = 'after';
  resolveCounts({first: 2, second: 3});
  await new Promise(setImmediate);
  assert.deepEqual(renders, []);
  context.refreshBrowserFilterCounts(null, 'after', 1, 'q=after&video_type=livestream');
  resolveCounts({first: 2, second: 3});
  await new Promise(setImmediate);
  assert.deepEqual(JSON.parse(JSON.stringify(renders[0])), {music: {sample: 7}, example: {first: 2, second: 3}});
  plugin.search.fetchFilterCounts = async () => { throw new Error('offline'); };
  context.refreshBrowserFilterCounts(plugin, 'after', 1);
  await new Promise(setImmediate);
  assert.deepEqual({...renders[1]}, {first: null, second: null});
});

test('search toolbar never duplicates provider options and sidebar changes use the shared handler', () => {
  const render = source.slice(source.indexOf('async function renderCurrentView()'), source.indexOf('function externalLinkSvg()'));
  assert.doesNotMatch(render, /browserSearchFilterOptionsHtml/);
  assert.match(source, /searchFilterRegion\.addEventListener\('change', handleMetaChange\)/);
  const html = fs.readFileSync(path.join(process.cwd(), 'yt_library/templates/index.html'), 'utf8');
  assert.doesNotMatch(html, /id="collection-search-filters"/);
  assert.match(html, /\.search-filter-slot\[hidden\] \{ display: none; \}/);
  assert.match(source, /collectionSearchFilters.className = 'search-filter-slot'/);
  assert.doesNotMatch(html.slice(html.indexOf('<main>')), /id="collection-search-filters"/);
});

test('rapid collection input debounces locally and never activates global search', () => {
  const {context} = setup();
  const timers = new Map();
  let serial = 0;
  let input;
  let renders = 0;
  const urls = [];
  Object.assign(context, {
    searchInputTimer: null, currentPage: 5,
    updateCurrentUrl: () => urls.push(context.browserCollectionUrl(context.browserSearchPlugins()[0])),
    setTimeout: callback => { timers.set(++serial, callback); return serial; },
    clearTimeout: id => timers.delete(id), render: () => { renders++; },
  });
  context.search.addEventListener = (_, callback) => { input = callback; };
  const start = source.indexOf("search.addEventListener('input',");
  vm.runInContext(source.slice(start, source.indexOf("\nhistoryNav?.addEventListener", start)), context);
  for (const value of ['a', 'ab', 'thread-id']) { context.search.value = value; input(); }
  assert.equal(timers.size, 1);
  for (const callback of timers.values()) callback();
  assert.equal(renders, 1);
  assert.equal(context.currentPage, 1);
  assert.match(urls.at(-1), /q=thread-id/);
  assert.equal(context.selected, '__collection__:example');
});

test('collections share default Meta or declare another section between Videos and Playlists', () => {
  const sections = [];
  const node = () => ({children: [], dataset: {}, replaceChildren() {}, addEventListener() {},
    appendChild(child) { this.children.push(child); }});
  const context = {
    data: {counts: {}}, groupsEl: node(), searchFilterTree: node(), historyNav: null,
    sectionFor: name => { const section = node(); sections.push({name, section}); return section; },
    presetLink: node, searchFilterMount: () => ({}), appendSearchFilterCategory() {},
    appendNavigationGroupTrees() {}, appendPluginSearchFilters() {}, syncSidebarSelection() {},
    selected: '__collection__:first', activeBrowserCollection: () => ({}), playlistChildren: new Map(), channelChildren: new Map(),
    playlistMemberships: [], channelMemberships: [], document: {createElement: node},
    browserCollectionPlugins: () => ['first', 'second', 'third'].map(id => ({id, search: {catalogCount: () => 2}})),
    browserPagePlugins: () => [],
    browserPluginStatus: id => ({browserCollection: {label: id, path: `/${id}`, ...(id === 'third' ? {section: 'Custom'} : {})}}),
    escapeHtml: text => text, filterCountText: String,
  };
  load(context, 'usesSearchFacets', 'renderGroups');
  context.renderGroups();
  assert.deepEqual(sections.map(item => item.name), ['Videos', 'Meta', 'Custom', 'Playlists', 'Channels']);
  assert.equal(sections[1].section.children.length, 2);
  assert.equal(sections[2].section.children[0].href, '/third');
});

test('sidebar mounts filters only for searchable lists and keeps navigation on playable details', () => {
  for (const [selected, activeSearchScope, expected] of [
    ['__search__', '', ['videos', 'clips', 'playlists', 'channels', 'example']],
    ['__search__', 'videos', ['videos']],
    ['__search__', 'clips', ['clips']],
    ['__search__', 'playlists', ['playlists']],
    ['__search__', 'channels', ['channels']],
    ['__playlist__:list', '', ['videos']],
    ['__channel__:creator', '', ['videos']],
    ['__video__:video', 'videos', []],
    ['__clip__:clip', 'clips', []],
    ['__collection_item__:example:track', '', []],
    ['__history__', '', []],
    ['__collection__:example', '', []],
    ['__page__:example', '', []],
  ]) {
    const sections = new Map();
    const node = () => ({children: [], dataset: {}, replaceChildren() { this.children = []; },
      addEventListener() {}, appendChild(child) { this.children.push(child); }});
    const provider = {id: 'example', search: {label: 'Example', catalogCount: () => 2}};
    const context = {
      data: {counts: {videos: 10, clips: 2, playlists: 3, channels: 4}},
      selected, activeSearchScope, search: {}, searchFilters: {}, searchFilterTree: node(),
      groupsEl: node(), historyNav: null, collectionSearchFilters: node(),
      activeBrowserCollection: () => selected === '__collection__:example' ? provider : null,
      syncSearchFieldVisibility() {}, renderCollectionSearchFilters() {}, clearSearchMetaVisibility() {},
      renderedSearchFilterContext: '',
      sectionFor: label => { const section = node(); sections.set(label, section); return section; },
      presetLink: node, appendNavigationGroupTrees() {}, syncSidebarSelection() {},
      renderSearchMetaFilters() {}, renderedSearchFilterPayload: {},
      playlistChildren: new Map(), channelChildren: new Map(), playlistMemberships: [], channelMemberships: [],
      document: {createElement: node}, browserCollectionPlugins: () => [provider], browserPagePlugins: () => [],
      browserResultSearchPlugins: () => [provider],
      browserPluginStatus: () => ({browserCollection: {label: 'Example', path: '/example', section: 'Custom'}}),
      escapeHtml: String, filterCountText: String, searchKindEnabled: () => true,
      searchFilterTreeExpanded: new Set(['kind:videos', 'kind:playlists']),
      searchFilterTreeToggleHtml: () => '', parentFilterCheckboxHtml: () => '',
      searchFilterTreeChildrenId: id => id,
    };
    load(context, 'selectedEntityCategory', 'searchContextKind', 'usesSearchFacets', 'syncSearchFiltersForSelection',
      'searchFilterSlot', 'appendSearchFilterCategory', 'appendPluginSearchFilters', 'renderGroups');
    context.renderGroups();
    context.syncSearchFiltersForSelection();
    const slots = element => element.children.flatMap(child => [child.dataset.searchFilterSlot, ...slots(child)]).filter(Boolean);
    assert.equal(context.searchFilters.hidden, !expected.length && selected !== '__history__', selected);
    assert.equal(context.searchFilterTree.hidden, !expected.length, selected);
    assert.deepEqual(slots(context.searchFilterTree), []);
    for (const [label, kinds] of Object.entries({
      Videos: ['videos', 'clips'], Playlists: ['playlists'], Channels: ['channels'], Custom: ['example'],
    })) {
      const section = sections.get(label);
      assert.deepEqual(slots(section), kinds.filter(kind => expected.includes(kind)), selected);
      assert.ok(section.children.length >= kinds.length, selected);
    }
    const custom = sections.get('Custom').children;
    assert.equal(custom.includes(context.collectionSearchFilters), selected === '__collection__:example');
    if (selected === '__collection__:example') assert.equal(custom[1], context.collectionSearchFilters);
  }
});

test('multiple independent collections share Meta and require search registration', () => {
  const {context, plugin} = setup();
  const second = {id: 'second', collection: {fetch: async () => ({total: 0, results: []})}};
  context.browserPluginStatus = id => ({browserCollection: {path: `/${id}`, label: id}});
  context.browserSearchPlugins = () => [plugin, second];
  assert.deepEqual(Array.from(context.browserCollectionPlugins(), value => value.id), ['example', 'second']);
  context.browserSearchPlugins = () => [second];
  assert.deepEqual(Array.from(context.browserCollectionPlugins(), value => value.id), ['second']);
  context.browserSearchPlugins = () => [];
  assert.equal(context.browserCollectionPlugins().length, 0);
});

test('provider options round-trip independent URL and preference state and forward API booleans', async () => {
  const {context, plugin} = setup();
  plugin.search = {label: 'Example', filters: [
    {key: 'first', label: 'first', hashParam: 'example-first', disabledPreferenceKey: 'plugins.example.filters.hide_first'},
    {key: 'second', label: 'second', hashParam: 'example-second', disabledPreferenceKey: 'plugins.example.filters.hide_second'},
  ]};
  context.filterPreferenceEnabled = key => key.endsWith('hide_second');
  context.applyPluginSearchFilterLocation(plugin);
  assert.equal(context.browserPluginSearchFilters(plugin).second, false);
  context.applyPluginSearchFilterLocation(plugin, new URLSearchParams('example-first=0&example-second=1'));
  assert.equal(context.browserPluginSearchFilters(plugin).first, false);
  assert.equal(context.browserPluginSearchFilters(plugin).second, true);
  const params = new URLSearchParams();
  context.appendPluginSearchFilterParams(params, plugin, true);
  assert.deepEqual(JSON.parse(params.get('plugin_filters_example')), {first: false, second: true});
  const url = context.browserCollectionUrl(plugin);
  assert.match(url, /example-first=0&example-second=1/);
  context.pluginSearchFilters.clear();
  context.applyPluginSearchFilterLocation(plugin, new URLSearchParams(url.split('?')[1]));
  assert.equal(context.browserPluginSearchFilters(plugin).first, false);
  let request;
  plugin.collection.fetch = async value => { request = value; return {total: 0, results: []}; };
  Object.assign(context, {currentPage: 1, pageSizeNumber: () => 50, browserPluginHost: () => ({})});
  load(context, 'fetchOmniSearch');
  await context.fetchOmniSearch('phrase');
  assert.deepEqual(JSON.parse(JSON.stringify(request.filters)), {first: false, second: true});
});

test('rapid provider toggles reset pagination and remain inside the active collection', () => {
  const {context, plugin} = setup();
  plugin.search = {filters: [{key: 'first', disabledPreferenceKey: 'plugins.example.filters.hide_first'}]};
  context.applyPluginSearchFilterLocation(plugin);
  const groupName = 'search-options-example-0';
  class Input {
    constructor(checked) {
      this.checked = checked;
      this.dataset = {pluginSearchOption: 'example:first', metaTreeGroup: groupName, metaTreeKey: 'first'};
    }
  }
  const saved = [];
  const urls = [];
  Object.assign(context, {
    HTMLInputElement: Input, HTMLSelectElement: class {}, currentPage: 4,
    renderedMetaFilterTreeGroups: new Map(), searchFilterRegion: {querySelectorAll: () => []},
    browserSearchPlugin: () => plugin, syncMetaFilterGroup() {},
    saveFilterPreference: (key, disabled) => saved.push([key, disabled]),
    syncSearchUrlAndRender: () => urls.push(context.browserPluginSearchFilters(plugin).first),
  });
  load(context, 'browserSearchFilterGroups', 'registerMetaFilterTreeGroup', 'setMetaFilterBranch',
    'metaFilterGroupVisibility', 'metaFilterGroupExcludedKeys', 'setRenderedMetaFilterBranch', 'enableMetaFilterAncestors',
    'savePluginOptions', 'handleMetaChange');
  context.registerMetaFilterTreeGroup(context.browserSearchFilterGroups(plugin)[0]);
  for (const checked of [false, true, false]) context.handleMetaChange({target: new Input(checked)});
  assert.equal(context.currentPage, 1);
  assert.equal(context.selected, '__collection__:example');
  assert.deepEqual(urls, [false, true, false]);
  assert.deepEqual(saved.at(-1), ['plugins.example.filters.hide_first', true]);
});


test('collection groups retain stable counts while a new request loads and escape labels', () => {
  const {context, plugin} = setupSearch();
  plugin.search.label = 'Example';
  plugin.search.filters[0].group = 'Availability';
  plugin.search.filters[1].group = 'Reactions';
  context.applyPluginSearchFilterLocation(plugin);
  context.collectionSearchFilters = {hidden: true, innerHTML: ''};
  context.escapeHtml = value => String(value).replaceAll('<', '&lt;');
  Object.assign(context, {renderedMetaFilterTreeGroups: new Map(), searchFilterTreeExpanded: new Set(),
    hideEmptyFilters: false, searchKindEnabled: () => true});
  load(context, 'searchFacetHtml', 'registerMetaFilterTreeGroup', 'visibleMetaFilterDefinitions',
    'searchFilterTreeNodeId', 'searchFilterTreeChildrenId', 'searchFilterTreeToggleHtml',
    'parentFilterCheckboxHtml', 'metaFilterChildrenHtml', 'metaFilterCount', 'filterCountText',
    'browserSearchFilterGroups', 'browserSearchFilterOptionsHtml', 'renderCollectionSearchFilters');
  context.renderCollectionSearchFilters(plugin, {first: 7, second: 3});
  assert.match(context.collectionSearchFilters.innerHTML, /aria-label="Expand Availability"/);
  assert.match(context.collectionSearchFilters.innerHTML, /aria-label="Expand Reactions"/);
  assert.match(context.collectionSearchFilters.innerHTML, /data-meta-all-filter="search-options-example-0"/);
  assert.match(context.collectionSearchFilters.innerHTML, /data-meta-child-filter="search-options-example-0"/);
  assert.doesNotMatch(context.collectionSearchFilters.innerHTML, /class="filter-title"/);
  context.browserPluginSearchFilters(plugin).first = false;
  context.renderCollectionSearchFilters(plugin);
  assert.match(context.collectionSearchFilters.innerHTML, /meta-filter-count">7/);
  assert.doesNotMatch(context.collectionSearchFilters.innerHTML, /example:first"\s+checked/);
  plugin.search.filters[0].group = '<unsafe>';
  context.renderCollectionSearchFilters(plugin, {first: 0, second: 3});
  assert.match(context.collectionSearchFilters.innerHTML, /&lt;unsafe>/);
  assert.match(context.collectionSearchFilters.innerHTML, /meta-filter-count">0/);
  context.searchFilterTreeExpanded.add('facet:options-example-0');
  context.renderCollectionSearchFilters(plugin);
  assert.match(context.collectionSearchFilters.innerHTML, /aria-label="Collapse &lt;unsafe>"/);
  context.hideEmptyFilters = true;
  context.renderCollectionSearchFilters(plugin);
  assert.doesNotMatch(context.collectionSearchFilters.innerHTML, /data-plugin-search-option="example:first"/);
  assert.match(context.collectionSearchFilters.innerHTML, /data-plugin-search-option="example:second"/);
});

test('plugin group selection uses core state transitions and persists only its own children', () => {
  const {context, plugin} = setupSearch();
  plugin.search.filters[0].group = 'First group';
  plugin.search.filters[1].group = 'Second group';
  context.applyPluginSearchFilterLocation(plugin);
  const saved = [];
  Object.assign(context, {renderedMetaFilterTreeGroups: new Map(),
    browserSearchPlugin: () => plugin, searchFilterRegion: {querySelectorAll: () => []},
    saveFilterPreference: (...args) => saved.push(args), syncMetaFilterGroup: () => {}});
  load(context, 'browserSearchFilterGroups', 'registerMetaFilterTreeGroup', 'metaFilterGroupVisibility', 'metaFilterGroupExcludedKeys',
    'setMetaFilterGroupState', 'setRenderedMetaFilterGroup', 'setMetaFilterGroup',
    'allMetaFilterChildrenChecked', 'savePluginOptions', 'setPluginOptionGroup');
  const groupName = 'search-options-example-0';
  context.registerMetaFilterTreeGroup(context.browserSearchFilterGroups(plugin)[0]);
  for (const expected of [false, true, false]) {
    assert.equal(context.setPluginOptionGroup(groupName), true);
    assert.equal(context.browserPluginSearchFilters(plugin).first, expected);
    assert.equal(context.browserPluginSearchFilters(plugin).second, true);
    assert.deepEqual(saved.at(-1), ['plugins.example.filters.hide_first', !expected]);
  }
  assert.equal(context.setPluginOptionGroup('search-videos'), false);
  assert.match(source, /appendSearchFilterCategory\(sectionForPlugin\(plugin\), kind, label/);
  assert.match(source, /const facetHtml = options => searchFacetHtml/);
});

test('standalone result inclusion changes the cache key even with saved child options', () => {
  const {context, plugin} = setupSearch();
  context.applyPluginSearchFilterLocation(plugin);
  let enabled = false;
  context.searchKindEnabled = () => enabled;
  load(context, 'browserPluginStateKey');
  const disabledKey = context.browserPluginStateKey(plugin);
  enabled = true;
  assert.notEqual(context.browserPluginStateKey(plugin), disabledKey);
  enabled = false;
  assert.equal(context.browserPluginStateKey(plugin), disabledKey);
});


test('collection options move below the active link when switching sections and survive navigation rebuilds', () => {
  const sections = new Map();
  const node = () => ({children: [], dataset: {}, replaceChildren() { this.children = []; },
    addEventListener() {}, appendChild(child) { this.children.push(child); }});
  const providers = ['music', 'comments'].map(id => ({id, search: {catalogCount: () => 3}}));
  const context = {
    data: {counts: {}}, groupsEl: node(), searchFilterTree: node(), historyNav: null,
    selected: '__collection__:music', collectionSearchFilters: node(), activeBrowserCollection: () => providers[0],
    sectionFor: name => { const section = node(); sections.set(name, section); return section; },
    presetLink: node, appendSearchFilterCategory() {}, appendNavigationGroupTrees() {},
    appendPluginSearchFilters() {}, syncSidebarSelection() {}, renderSearchMetaFilters() {}, renderedSearchFilterPayload: {},
    playlistChildren: new Map(), channelChildren: new Map(), playlistMemberships: [], channelMemberships: [],
    document: {createElement: node}, browserCollectionPlugins: () => providers, browserPagePlugins: () => [],
    browserPluginStatus: id => ({browserCollection: {label: id, path: `/${id}`, section: id === 'music' ? 'Music' : 'Meta'}}),
    escapeHtml: String, filterCountText: String,
  };
  load(context, 'usesSearchFacets', 'renderGroups');
  for (const active of [providers[0], providers[0], providers[1], null, providers[0]]) {
    context.selected = active ? `__collection__:${active.id}` : '__search__';
    context.activeBrowserCollection = () => active;
    context.renderGroups();
    const mounts = [...sections].filter(([, section]) => section.children.includes(context.collectionSearchFilters));
    assert.equal(mounts.length, active ? 1 : 0);
    if (active) {
      assert.equal(mounts[0][0], active.id === 'music' ? 'Music' : 'Meta');
      assert.equal(mounts[0][1].children[0].href, `/${active.id}`);
      assert.equal(mounts[0][1].children[1], context.collectionSearchFilters);
    }
    assert.equal(context.searchFilterTree.children.length, 0);
  }
});

test('default-on result providers preserve an explicit off choice across Search URL reloads', () => {
  const {plugin, context} = setupSearch();
  plugin.search.defaultEnabled = true;
  Object.assign(context, {
    pluginSearchVisibility: new Map(), defaultSearchMetaVisibility: {}, searchMetaVisibility: {},
    browserSearchPlugin: () => plugin, searchFields: [],
    searchOptInKeys: () => [], historyNavigationDate: '', pendingHistoryDate: '',
    searchSortOptions: new Set(['newest']), currentBrowserUrl: () => '/search',
    updateSearchUrl() {},
  });
  load(context, 'resetSearchMetaVisibility', 'setSearchKindFilter', 'applySearchLocation', 'applyMetaFilterParam', 'searchSortAllowed');
  context.applySearchPresetState = () => context.resetSearchMetaVisibility();
  context.searchKindEnabled = () => context.pluginSearchVisibility.get(plugin.id) === true;
  context.applySearchLocation('/search', new URLSearchParams());
  assert.equal(context.searchKindEnabled(), true);
  assert.equal(context.searchUrl(), '/search');
  context.applySearchLocation('/search', new URLSearchParams('plugin-example=1'));
  assert.equal(context.searchKindEnabled(), true);
  assert.equal(context.searchUrl(), '/search');
  context.setSearchKindFilter(plugin.id, false);
  const url = context.searchUrl();
  assert.equal(new URLSearchParams(url.split('?')[1]).get('plugin-example'), '0');
  context.applySearchLocation('/search', new URLSearchParams(url.split('?')[1]));
  assert.equal(context.searchKindEnabled(), false);
  for (const enabled of [true, false, true, false, true]) context.setSearchKindFilter(plugin.id, enabled);
  assert.equal(context.searchUrl(), '/search');
  context.applySearchLocation('/search', new URLSearchParams(context.searchUrl().split('?')[1]));
  assert.equal(context.searchKindEnabled(), true);
  delete plugin.search.defaultEnabled;
  context.applySearchLocation('/search', new URLSearchParams());
  assert.equal(context.searchKindEnabled(), false);
  assert.equal(context.searchUrl(), '/search');
  context.setSearchKindFilter(plugin.id, true);
  assert.equal(context.searchUrl(), '/search?plugin-example=1');
});

test('scoped links omit standalone result options and retain their query and page on reload', () => {
  const {plugin, context} = setupSearch();
  Object.assign(plugin.search, {defaultEnabled: true, serverCollectionResults: true});
  const replaced = [];
  Object.assign(context, {
    pluginSearchVisibility: new Map(), searchMetaVisibility: {}, searchFields: [], searchOptInKeys: () => [],
    channelDetailSearchActive: false, channelDetailTab: 'history', acceptedBrowserUrl: '',
    searchSortOptions: new Set(['newest']), searchPresetDefinition: key => key === 'videos' ? {kind: 'videos'} : null,
    applySearchPresetState: preset => { context.activeSearchPreset = preset; },
    channelDetailTabFromParams: () => 'history',
    history: {state: {ytLibraryHistoryIndex: 3}, replaceState: (...args) => replaced.push(args)},
  });
  load(context, 'selectionFromLocation', 'applySearchLocation', 'applyMetaFilterParam', 'searchSortAllowed', 'channelSelection');

  context.window.location = {pathname: '/videos', search: '?plugin-example=0&example-first=0&q=needle&page=2'};
  assert.equal(context.selectionFromLocation(), '__search__');
  assert.deepEqual(replaced.pop(), [context.history.state, '', '/videos?q=needle&page=2']);
  assert.equal(context.searchUrl(), '/videos?q=needle&page=2');
  assert.equal(context.browserPluginSearchFilters(plugin).first, true);

  context.window.location = {pathname: '/channels/@example', search: '?plugin-example=0&q=&in=channel_names,titles&page=2'};
  assert.equal(context.selectionFromLocation(), '__channel__:@example');
  assert.equal(context.channelDetailSearchActive, true);
  assert.deepEqual(replaced.pop(), [context.history.state, '', '/channels/@example?q=&in=titles&page=2']);
  assert.equal(context.acceptedBrowserUrl, '/channels/@example?q=&in=titles&page=2');
  context.window.location.search = '?q=needle&in=channel_names';
  assert.equal(context.selectionFromLocation(), '__channel__:@example');
  assert.equal(context.acceptedBrowserUrl, '/channels/@example?q=needle&in=__none__');
});
