const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const templateDirectory = path.join(process.cwd(), 'yt_library', 'templates');
const assetNames = [
  'theme.js',
  'timezone.js',
  'video-card.js',
  'collection-card.js',
  'entity-card-extensions.js',
  'search-result-presentations.js',
  'history-workflow.js',
  'index.js',
  'admin-transport.js',
  'admin.js',
];

function source(name) {
  return fs.readFileSync(path.join(templateDirectory, name), 'utf8');
}

function namedFunctionSource(script, name) {
  const start = script.search(new RegExp(`^(?:async )?function ${name}\\(`, 'm'));
  assert.notEqual(start, -1, `${name} must exist`);
  const end = script.indexOf('\n}', start);
  assert.notEqual(end, -1, `${name} must end at top level`);
  return script.slice(start, end + 2);
}

function timezoneHelpers(displayTimezone) {
  const context = {
    CustomEvent: class CustomEvent {},
    Date,
    Intl,
    URLSearchParams,
    console,
    window: {
      YT_LIBRARY_CONFIG: { displayTimezone },
      dispatchEvent() {},
    },
  };
  vm.runInNewContext(source('timezone.js'), context, { filename: 'timezone.js' });
  return context.window.YTLibraryTime;
}

function videoCardHelpers(overrides = {}) {
  const context = { console, window: {}, ...overrides };
  vm.runInNewContext(source('video-card.js'), context, { filename: 'video-card.js' });
  return context.window.YTLibraryVideoCard;
}

test('detailed watch timelines align dates across cards and keep nearby watches countable', () => {
  const cards = videoCardHelpers({
    document: { createElement: () => ({ clientWidth: 640, setAttribute() {} }) },
  });
  const range = { start: '2021-01-01', end: '2026-11-30' };
  const sparse = cards.createWatchTimeline(['2026-11-29'], range);
  const dense = cards.createWatchTimeline(['2021-01-01', ...Array(9).fill('2026-11-29')], range);
  const grid = {
    classList: { contains: value => value === 'layout-detailed' },
    querySelectorAll: () => [sparse, dense],
  };
  cards.layoutWatchTimelines(grid);
  const axis = html => html.match(/<div class="watch-timeline-axis">.*?<\/div>/)[0];
  const stacks = html => [...html.matchAll(/--watch-x:([\d.]+)%" title="([^"]+)"/g)];
  assert.equal(axis(sparse.innerHTML), axis(dense.innerHTML));
  assert.equal(stacks(sparse.innerHTML)[0][1], stacks(dense.innerHTML).at(-1)[1]);
  assert.match(stacks(dense.innerHTML).at(-1)[2], /9 watches/);
  assert.match(dense.innerHTML, /<span>9<\/span>/);
  assert.equal((dense.innerHTML.match(/<i\b/g) || []).length, 9);
  const oldAxis = axis(dense.innerHTML);
  dense.clientWidth = 210;
  cards.layoutWatchTimelines(grid);
  assert.notEqual(axis(dense.innerHTML), oldAxis);
  assert.equal(cards.createWatchTimeline([''], range), null);
});

test('all served browser assets have valid JavaScript syntax', () => {
  for (const name of assetNames) {
    assert.doesNotThrow(
      () => new vm.Script(source(name), { filename: name }),
      `${name} must parse`,
    );
  }
});

test('empty entity notes collapse behind a shared add-notes control', () => {
  const editorSource = namedFunctionSource(source('index.js'), 'annotationEditorFor');
  const htmlSource = source('index.html');

  assert.match(editorSource, /const hasNote = Boolean\(note\.trim\(\)\)/);
  assert.match(editorSource, />Add notes<\/button>/);
  assert.match(editorSource, /class="entity-annotation-note-field"/);
  assert.match(editorSource, /noteToggle\?\.addEventListener\('click'/);
  assert.match(editorSource, /noteField\.hidden = false/);
  assert.match(editorSource, /noteInput\.focus\(\)/);
  assert.match(htmlSource, /\.entity-annotation-note-field\[hidden\] \{ display: none; \}/);
});

function annotationHelpers() {
  const indexSource = source('index.js');
  const {escapeHtml, searchHighlight} = videoCardHelpers();
  const context = vm.createContext({escapeHtml, searchHighlight});
  for (const name of ['noteIconHtml', 'youtubeWatchUrl', 'noteTextHtml', 'annotationCardOptions']) {
    vm.runInContext(namedFunctionSource(indexSource, name), context);
  }
  return context;
}

test('shared card annotations render tags with and without notes', () => {
  const context = annotationHelpers();
  const tagsOnly = context.annotationCardOptions({ tags: ['Favorite', 'Deep < Dive'] });
  const withNote = context.annotationCardOptions({ note: 'Remember this', tags: ['Reference'] });

  assert.match(tagsOnly.annotationMetaHtml, /#Favorite/);
  assert.match(tagsOnly.annotationMetaHtml, /#Deep &lt; Dive/);
  assert.equal(tagsOnly.annotationNoteHtml, '');
  assert.match(withNote.annotationMetaHtml, />Notes</);
  assert.match(withNote.annotationMetaHtml, /#Reference/);
  assert.match(withNote.annotationNoteHtml, /Remember this/);
});

test('playable note timestamps open the bare video at the requested offset', () => {
  const {annotationCardOptions} = annotationHelpers();
  const note = '0:00 intro <script>\n[12:36] & 1:02:03 to 65:17';
  for (const entity of [{playlist_id: 'list'}, {provider_label: 'Music'}]) {
    const {annotationNoteHtml: html} = annotationCardOptions({...entity, video_id: 'abcdefghijk', note});
    const links = [...html.matchAll(/<a class="note-timestamp" href="([^"]+)" target="_blank" rel="noreferrer">([^<]*)<\/a>/g)];
    assert.deepEqual(links.map(link => link[2]), ['0:00', '12:36', '1:02:03', '65:17']);
    assert.deepEqual(links.map(link => link[1]), [0, 756, 3723, 3917].map(seconds =>
      `https://www.youtube.com/watch?v=abcdefghijk&amp;t=${seconds}s`));
    assert.ok(html.includes('intro &lt;script&gt;\n['));
    assert.ok(html.includes('] &amp; '));
  }
});

test('clip notes seek from the clip start and unrelated numbers and non-playable notes stay plain', () => {
  const {annotationCardOptions} = annotationHelpers();
  const clip = {clip_id: 'clip', source_video_id: 'abcdefghijk', start_ms: 381493, note: '0:05'};
  assert.match(annotationCardOptions(clip).annotationNoteHtml, /watch\?v=abcdefghijk&amp;t=386s"/);
  for (const entity of [{...clip, start_ms: null}, {...clip, source_video_id: ''},
    {channel_id: 'creator'}, {playlist_id: 'list'}, {video_id: ''}]) {
    assert.equal(annotationCardOptions({...entity, note: '0:05'}).annotationNoteHtml,
      '<div class="entity-note-text">0:05</div>');
  }
  const note = '1:60 1:77:25 3:20 PM 12:00am 12:345 1:23:45:00 a1:22 0:33x';
  assert.doesNotMatch(annotationCardOptions({video_id: 'abcdefghijk', note}).annotationNoteHtml, /<a /);
});

test('search hits can start or end inside a note timestamp without breaking the link or escaping', () => {
  const context = annotationHelpers();
  const segments = [{text: '<i> '}, {text: '12', match: true}, {text: ':36 and '},
    {text: '0:05 & 0:', match: true}, {text: '10'}];
  const text = segments.map(part => part.text).join('');
  const video = {video_id: 'abcdefghijk', searchHits: [{field: 'notes', segments}]};
  const note = {textContent: text + '\n1:23 outro'};
  const slot = {classList: {add() {}}};
  const card = {querySelector: selector => ({
    '[data-card-search-matches]': slot, '.entity-note-text': note,
  })[selector]};
  Object.assign(context, {
    nativeHitFields: {notes: ['Notes', '']}, videoMatchRenderers: new WeakMap(),
    renderSearchMatchGroups: (node, groups) => { node.groups = groups; },
  });
  vm.runInContext(namedFunctionSource(source('index.js'), 'applyCardSearchHits'), context);
  context.applyCardSearchHits(card, video, 'compact');
  const html = slot.groups[0].rows[0].html;
  assert.equal(html.replace(/<[^>]+>/g, ''), '&lt;i&gt; 12:36 and 0:05 &amp; 0:10');
  assert.equal(html.match(/<a /g).length, 3);
  assert.ok(html.includes('><mark class="search-highlight">12</mark>:36</a>'));
  assert.ok(html.includes('><mark class="search-highlight">0:05</mark></a>'));
  assert.ok(html.includes('><mark class="search-highlight">0:</mark>10</a>'));
  context.applyCardSearchHits(card, video, 'detailed', [], {inlineLongFields: true});
  assert.equal(slot.groups.length, 0);
  assert.ok(note.innerHTML.startsWith(html + '\n'));
  assert.ok(note.innerHTML.includes('&amp;t=83s"'));
});

test('unsaved entity notes guard browser and in-app navigation', () => {
  const indexSource = source('index.js');
  const editorSource = namedFunctionSource(indexSource, 'annotationEditorFor');
  const dirtySource = namedFunctionSource(indexSource, 'hasUnsavedNoteChanges');
  const routeSource = namedFunctionSource(indexSource, 'setBrowserUrl');
  const popstateSource = namedFunctionSource(indexSource, 'handleBrowserPopState');

  assert.match(editorSource, /editor\.dataset\.annotationSavedNote = note/);
  assert.match(dirtySource, /note\.value !== \(editor\.dataset\.annotationSavedNote \|\| ''\)/);
  assert.match(routeSource, /if \(!confirmDiscardUnsavedNotes\(\)\)/);
  assert.match(popstateSource, /history\.go\(acceptedBrowserHistoryIndex - targetHistoryIndex\)/);
  assert.match(indexSource, /window\.addEventListener\('beforeunload',[\s\S]{0,180}event\.returnValue = ''/);
  assert.match(indexSource, /editor\.dataset\.annotationSavedNote = savedNote/);
});

test('note dirty state clears when content matches the saved baseline', () => {
  const indexSource = source('index.js');
  const textarea = { value: 'saved note' };
  class FakeForm {}
  class FakeTextarea {}
  Object.setPrototypeOf(textarea, FakeTextarea.prototype);
  const editor = new FakeForm();
  editor.dataset = { annotationSavedNote: 'saved note' };
  editor.elements = { namedItem: () => textarea };
  const confirmations = [];
  const context = {
    document: { querySelectorAll: () => [editor] },
    HTMLFormElement: FakeForm,
    HTMLTextAreaElement: FakeTextarea,
    window: {
      confirm(message) {
        confirmations.push(message);
        return false;
      },
    },
  };
  vm.runInNewContext(
    `${namedFunctionSource(indexSource, 'hasUnsavedNoteChanges')}\n`
      + `${namedFunctionSource(indexSource, 'confirmDiscardUnsavedNotes')}`,
    context,
  );

  assert.equal(context.hasUnsavedNoteChanges(), false);
  assert.equal(context.confirmDiscardUnsavedNotes(), true);
  textarea.value = 'changed note';
  assert.equal(context.hasUnsavedNoteChanges(), true);
  assert.equal(context.confirmDiscardUnsavedNotes(), false);
  assert.deepEqual(confirmations, ['You have unsaved notes. Leave without saving them?']);
  textarea.value = 'saved note';
  assert.equal(context.hasUnsavedNoteChanges(), false);
});

test('canceling guarded in-app navigation restores route-derived selection', () => {
  const routeSource = namedFunctionSource(source('index.js'), 'setBrowserUrl');
  const historyCalls = [];
  const context = {
    selected: '__history__',
    currentBrowserUrl: () => '/videos/current',
    confirmDiscardUnsavedNotes: () => false,
    selectionFromLocation: () => '__video__:current',
    history: {
      replaceState: (...args) => historyCalls.push(['replace', ...args]),
      pushState: (...args) => historyCalls.push(['push', ...args]),
    },
  };
  vm.runInNewContext(routeSource, context);

  assert.equal(context.setBrowserUrl('/history'), true);
  assert.equal(context.selected, '__video__:current');
  assert.deepEqual(historyCalls, []);
});

test('video cards render raw YouTube reaction statuses', () => {
  const helpers = videoCardHelpers();

  assert.equal(helpers.reactionLabel({ reaction: 'LIKE' }), 'Liked');
  assert.equal(helpers.reactionLabel({ reaction: 'DISLIKE' }), 'Disliked');
  assert.equal(helpers.reactionLabel({ reaction: 'INDIFFERENT' }), '');
  assert.match(helpers.reactionIconsHtml({ reaction: 'LIKE' }), /reaction-icon like active/);
  assert.match(helpers.reactionIconsHtml({ reaction: 'DISLIKE' }), /reaction-icon dislike active/);
  assert.doesNotMatch(helpers.reactionIconsHtml({ reaction: 'INDIFFERENT' }), / active/);
});

test('video cards and details render server availability separately from Archivarix evidence', () => {
  const indexSource = source('index.js');
  const context = {
    badgeRowsHtml(rows) {
      return rows.map(row => row.label).filter(Boolean).join(' ');
    },
    escapeHtml(value) {
      return String(value);
    },
    visibilityLabelHtml(_category, label) {
      return label;
    },
  };
  vm.runInNewContext(
    [
      namedFunctionSource(indexSource, 'videoAvailabilityValue'),
      namedFunctionSource(indexSource, 'videoAvailabilityHtml'),
      namedFunctionSource(indexSource, 'archivarixStatusLabel'),
      namedFunctionSource(indexSource, 'archivarixStatusHtml'),
    ].join('\n'),
    context,
    { filename: 'video-availability-functions.js' },
  );

  const publicWithRecovery = {
    availability_category: 'public',
    availability: 'unavailable',
    is_playable: 0,
    recovered_status: 'DELETED_FULL_META',
  };
  assert.equal(context.videoAvailabilityValue(publicWithRecovery), 'public');
  assert.match(context.videoAvailabilityHtml(publicWithRecovery), />Public</);
  assert.doesNotMatch(context.videoAvailabilityHtml(publicWithRecovery), /Unavailable/);
  assert.match(
    context.archivarixStatusHtml(publicWithRecovery),
    /Archivarix: DELETED_FULL_META/,
  );
  assert.equal(
    context.videoAvailabilityValue({
      availability_category: 'unknown',
      recovered_status: 'LIVE',
    }),
    'unknown',
  );
  assert.equal(
    context.videoAvailabilityValue({ availability_category: 'members_only' }),
    'members_only',
  );

  const availabilityValueSource = namedFunctionSource(
    indexSource,
    'videoAvailabilityValue',
  );
  assert.doesNotMatch(availabilityValueSource, /recovered_status|\.availability\b|is_playable/);
  assert.match(
    namedFunctionSource(indexSource, 'videoDecoratorOptions'),
    /availabilityHtml: videoAvailabilityHtml\(video\)/,
  );
  assert.match(namedFunctionSource(indexSource, 'videoDetailCardFor'), /\.\.\.videoDecoratorOptions\(video\)[\s\S]*archivarixStatusHtml\(video\)/);
  assert.match(namedFunctionSource(indexSource, 'playlistVideoCardFor'), /archivarixStatusHtml\(video\)[\s\S]*\.\.\.videoDecoratorOptions\(video\)/);
});

test('single-video detail uses a bare YouTube watch URL', () => {
  const indexSource = source('index.js');
  const context = {};
  vm.runInNewContext(namedFunctionSource(indexSource, 'youtubeWatchUrl'), context);
  const video = { video_id: 'abc123_-XYZ', playlist_id: 'PLcontext' };

  assert.equal(
    context.youtubeWatchUrl(video),
    'https://www.youtube.com/watch?v=abc123_-XYZ&list=PLcontext',
  );
  assert.equal(
    context.youtubeWatchUrl(video, false),
    'https://www.youtube.com/watch?v=abc123_-XYZ',
  );
  assert.match(
    namedFunctionSource(indexSource, 'videoDetailCardFor'),
    /youtubeWatchUrl\(video, false\)/,
  );
  assert.match(
    namedFunctionSource(indexSource, 'playlistVideoCardFor'),
    /youtubeWatchUrl\(video\)/,
  );
});

test('shared video cards use the supplied provider icon and default to the external arrow', () => {
  const indexSource = source('index.js');
  const context = {VideoCard: {create: videoCardHelpers().titleRowHtml}};
  vm.runInNewContext(['externalLinkSvg', 'videoCardFor'].map(name => namedFunctionSource(indexSource, name)).join('\n'), context);
  const externalIconHtml = '<svg aria-hidden="true" data-provider="example"></svg>';
  const provider = context.videoCardFor({
    title: 'Sample', externalUrl: 'https://example.org/play', externalLabel: 'Example', externalIconHtml,
  });
  assert.ok(provider.includes(externalIconHtml));
  assert.ok(!provider.includes(context.externalLinkSvg()));
  assert.match(provider, /aria-label="Open Sample on Example"/);
  const native = context.videoCardFor({title: 'Sample', externalUrl: 'https://www.youtube.com/watch?v=abcdefghijk'});
  assert.ok(native.includes(context.externalLinkSvg()));
  assert.match(native, /aria-label="Open Sample on YouTube"/);
});

test('playlist cards render observed and temporary YouTube update dates', () => {
  const indexSource = source('index.js');
  const context = {
    Date,
    Intl,
    escapeHtml: value => String(value).replaceAll('&', '&amp;').replaceAll('<', '&lt;'),
    window: {
      YTLibraryTime: {
        detected: () => 'America/Los_Angeles',
        formatDate: value => `date:${value}`,
        timeZone: 'America/Los_Angeles',
      },
    },
  };
  vm.runInNewContext(
    `${namedFunctionSource(indexSource, 'cardTimestampLabel')}\n`
      + `${namedFunctionSource(indexSource, 'playlistLastUpdatedHtml')}\n`
      + `${namedFunctionSource(indexSource, 'playlistYoutubeLastUpdatedLabel')}\n`
      + `${namedFunctionSource(indexSource, 'playlistYoutubeLastUpdatedHtml')}`,
    context,
  );

  const rendered = context.playlistLastUpdatedHtml({
    last_changed_at: '2026-08-26T03:34:17Z',
    updated_at: '2026-08-27T03:34:17Z',
  });
  assert.match(rendered, /class="details last-updated-line"/);
  assert.match(rendered, /Last updated Aug 25, 2026 8:34 PM/);
  assert.equal(context.playlistLastUpdatedHtml({ updated_at: '2026-08-27T03:34:17Z' }), '');
  const youtubeRendered = context.playlistYoutubeLastUpdatedHtml({
    youtube_updated_date: '2026-08-26',
  });
  assert.match(youtubeRendered, /class="details yt-last-updated-line"/);
  assert.match(youtubeRendered, /YT Last updated date:2026-08-26/);
  assert.equal(context.playlistYoutubeLastUpdatedHtml({}), '');

  assert.doesNotMatch(source('video-card.js'), /lastUpdatedHtml/);
  assert.match(source('collection-card.js'), /metadataHtml:[^\n]*lastUpdatedHtml/);
  assert.match(
    namedFunctionSource(indexSource, 'cardFor'),
    /lastUpdatedHtml: `\$\{playlistLastUpdatedHtml\(playlist\)\}\$\{playlistYoutubeLastUpdatedHtml\(playlist\)\}`/,
  );
  assert.match(indexSource, /playlistHeadingMeta[\s\S]{0,350}YT Last updated/);
  assert.doesNotMatch(namedFunctionSource(indexSource, 'clipCardFor'), /lastUpdatedHtml/);
  assert.doesNotMatch(namedFunctionSource(indexSource, 'channelCardFor'), /lastUpdatedHtml/);
  assert.doesNotMatch(namedFunctionSource(indexSource, 'videoDetailCardFor'), /lastUpdatedHtml/);
  assert.doesNotMatch(namedFunctionSource(indexSource, 'channelDetailCardFor'), /lastUpdatedHtml/);
});

test('playlist member added dates retain their precision and configured timezone', () => {
  const indexSource = source('index.js');
  const context = {
    Date,
    Intl,
    escapeHtml: videoCardHelpers().escapeHtml,
    window: { YTLibraryTime: timezoneHelpers('America/Los_Angeles') },
  };
  vm.runInNewContext(
    namedFunctionSource(indexSource, 'cardTimestampLabel') + '\n'
      + namedFunctionSource(indexSource, 'playlistAddedDateHtml'),
    context,
  );
  const html = context.playlistAddedDateHtml({
    playlist_id: 'PLdated', added_at: '2026-10-19T23:48:39Z',
  });
  assert.match(html, /class="details playlist-added-date-line"/);
  assert.match(html, /Date added Oct 19, 2026 4:48 PM/);
  assert.equal(context.playlistAddedDateHtml({ playlist_id: 'PLdated' }), '');
  assert.equal(context.playlistAddedDateHtml({ added_at: '2026-10-19T23:48:39Z' }), '');
  assert.equal(context.playlistAddedDateHtml({
    playlist_id: 'PLdated', metadata_upload_date: '2026-10-19', updated_at: '2026-10-20',
  }), '');
  const dateOnly = context.playlistAddedDateHtml({ playlist_id: 'PLdated', added_at: '2026-10-19' });
  assert.match(dateOnly, /Date added Oct 19, 2026/);
  assert.doesNotMatch(dateOnly, /AM|PM|12:00/);
  const firstSeen = context.playlistAddedDateHtml({ playlist_id: 'PLdated', first_seen_at: '2026-10-19T23:48:39Z' });
  assert.match(firstSeen, /First seen Oct 19, 2026 4:48 PM/);
  assert.doesNotMatch(firstSeen, /Date added/);
  const both = context.playlistAddedDateHtml({ playlist_id: 'PLdated', added_at: '2025-01-01', first_seen_at: '2026-10-19T23:48:39Z' });
  assert.match(both, /Date added Jan 1, 2025/);
  assert.doesNotMatch(both, /First seen/);
  assert.match(context.playlistAddedDateHtml({ playlist_id: 'PLdated', added_at: '<img>' }), /&lt;img&gt;/);
});

test('only scoped playlist cards opt into the added date line in grid and detail layouts', () => {
  const indexSource = source('index.js');
  assert.match(indexSource, /const options = \{ showPosition: true, showAddedDate: true \}/);
  assert.match(namedFunctionSource(indexSource, 'playlistVideoCardFor'),
    /addedDateHtml: options\.showAddedDate \? playlistAddedDateHtml\(video\) : ''/);
  assert.doesNotMatch(namedFunctionSource(indexSource, 'videoDetailCardFor'), /playlistAddedDateHtml/);
  assert.doesNotMatch(namedFunctionSource(indexSource, 'searchVideoCardFor'), /showAddedDate: true/);
  assert.doesNotMatch(namedFunctionSource(indexSource, 'historyRowCardFor'), /showAddedDate: true/);
  assert.match(source('video-card.js'), /\$\{playableRowsHtml\(options\)\}\s*\$\{options\.addedDateHtml \|\| ''\}/);
  assert.match(source('index.html'), /\.search-grid\.layout-compact \.playlist-added-date-line,/);
});

test('timezone reset persists the detected zone in one request', () => {
  const timezoneSource = source('timezone.js');

  assert.match(
    timezoneSource,
    /async reset\(\) \{\s*return persist\(detected\(\)\);\s*\}/,
  );
  assert.doesNotMatch(timezoneSource, /method: 'DELETE'/);
});

test('admin header shows a locally ticking clock calibrated from server time', () => {
  const adminSource = source('admin.js');
  const adminHtml = source('admin.html');

  assert.match(adminHtml, /id="currentDateTime" class="metric header-current-time"/);
  assert.match(adminHtml, /\.admin-header\s*\{[^}]*position: sticky; top: 0;[^}]*border-bottom:/);
  assert.match(adminHtml, /id="currentDateTime"[^>]*><\/div>\s*<\/div>\s*<\/header>\s*<div class="timezone-settings-row advanced-only">/);
  const header = adminHtml.match(/<header class="admin-header">([\s\S]*?)<\/header>/)[1];
  assert.match(header, /class="service-state"[\s\S]*?id="serviceStatus"[\s\S]*?id="serviceUptime" class="metric service-uptime"/);
  assert.match(header, /<button id="restartService" type="button">Restart<\/button>/);
  assert.doesNotMatch(header, /advanced-only/);
  assert.doesNotMatch(adminHtml, /id="serviceStartedAt"/);
  assert.match(adminSource, /const serverClockSyncIntervalMs = 60 \* 60 \* 1000;/);
  assert.match(adminSource, /function syncServerClock\(serverTime, requestStartedAt,/);
  assert.match(adminSource, /serverClock\.epochMs = serverEpochMs \+ halfRoundTripMs;/);
  assert.match(adminSource, /function currentServerTime\(nowMonotonic = performance\.now\(\)\)/);
  assert.match(adminSource, /syncServerClock\(data\.service\?\.serverTime, requestStartedAt\);/);
  assert.match(adminSource, /serviceStartedAtEpochMs = Number\.isFinite\(parsedStartedAt\) \? parsedStartedAt : null;/);
  assert.match(adminSource, /service\.startedAt \? `Started \$\{fmtTime\(service\.startedAt\)\}` : ''/);
  assert.match(adminSource, /`Uptime: \$\{formatServiceUptime\(now\.getTime\(\) - serviceStartedAtEpochMs\)\}`/);
  assert.doesNotMatch(adminSource, /function updateCurrentDateTime\(now = new Date\(\)\)/);
  assert.match(
    adminSource,
    /setInterval\(\(\) => \{\s*if \(adminPageIsActive\(\)\) updateCurrentDateTime\(\);\s*\}, 1000\);/,
  );
  assert.match(adminSource, /window\.addEventListener\('ytlibrarytimezonechange', \(\) => updateCurrentDateTime\(\)\);/);
});

test('admin formats service uptime as a stable ticking clock', () => {
  const adminSource = source('admin.js');
  const context = {};
  vm.runInNewContext(namedFunctionSource(adminSource, 'formatServiceUptime'), context);

  assert.equal(context.formatServiceUptime(3661000), '01:01:01');
  assert.equal(context.formatServiceUptime(90061000), '1d 01:01:01');
  assert.equal(context.formatServiceUptime(-1000), '00:00:00');
});

test('detail navigation retains the active search state', () => {
  const indexSource = source('index.js');

  assert.match(indexSource, /let retainedSearchUrl = loadRetainedSearchUrl\(\);/);
  assert.match(indexSource, /window\.sessionStorage\.getItem\('yt-library-retained-search-url'\)/);
  assert.match(indexSource, /window\.sessionStorage\.setItem\('yt-library-retained-search-url', href\)/);
  assert.match(indexSource, /rememberSearchUrl\(currentBrowserUrl\(\)\)/);
  assert.match(indexSource, /setBrowserUrl\(retainedSearchUrl \|\| '\/search'\)/);
  assert.match(
    indexSource,
    /searchNav\?\.addEventListener\('click', event => \{[\s\S]{0,120}handleSidebarLinkClick\(event, activateSearchNavigation\)/,
  );
  assert.doesNotMatch(
    indexSource,
    /if \(selected !== '__search__'\) search\.value = '';/,
  );
});

test('history keeps search fields focused on occurrence results without showing facets', () => {
  const indexSource = source('index.js');
  const indexHtml = source('index.html');

  assert.match(indexHtml, /\.filters\[hidden\] \{ display: none; \}/);
  assert.match(indexHtml, /id="search-in-fields"[^>]*>\s*<label[^>]*><input[^>]*data-search-field="channel_names"[^>]*> Channels<\/label>/);
  assert.match(indexHtml, /data-search-field="descriptions"[^>]*> Descriptions<\/label>\s*<label[^>]*><input[^>]*data-search-field="ids"[^>]*> IDs<\/label>/);
  assert.match(indexHtml, /id="search-filters"[^>]* hidden>/);
  assert.match(
    indexSource,
    /search\.placeholder = selected === '__history__'[\s\S]{0,50}'Search history'/,
  );
  assert.match(
    indexSource,
    /search\.addEventListener\('input'[\s\S]{0,600}selected === '__history__'[\s\S]{0,260}updateCurrentUrl\(true\)[\s\S]{0,180}void render\(\)/,
  );
  assert.match(
    indexSource,
    /if \(pathname === '\/history'\)[\s\S]{0,120}search\.value = params\.get\('q'\) \|\| ''[\s\S]{0,80}applyHistorySearchFieldLocation\(params\)/,
  );
  assert.match(
    indexSource,
    /async function fetchHistoryPage[\s\S]{0,900}params\.set\('search_fields', searchFieldsValue\)/,
  );
  assert.match(
    indexSource,
    /async function fetchHistoryActivity[\s\S]{0,800}params\.set\('search_fields', searchFieldsValue\)/,
  );
  assert.match(
    indexSource,
    /function bindSearchField\(input\)[\s\S]{0,180}selected === '__history__'[\s\S]{0,260}updateCurrentUrl\(true\)[\s\S]{0,80}void render\(\)/,
  );
});

test('sidebar navigation uses real links without intercepting modified clicks', () => {
  const indexSource = source('index.js');
  const indexHtml = source('index.html');

  assert.match(indexHtml, /<a id="history-nav" class="group" href="\/history"/);
  assert.match(indexHtml, /<a id="search-nav" class="group search-nav" href="\/search"/);
  assert.match(indexSource, /function searchPresetHref\(preset, groupKey = ''\)/);
  assert.match(indexSource, /function handleSidebarLinkClick\(event, navigate\)[\s\S]{0,240}event\.ctrlKey[\s\S]{0,120}event\.preventDefault\(\)/);
  assert.match(indexSource, /function groupLinkFor[\s\S]{0,160}document\.createElement\('a'\)/);
  assert.match(indexSource, /function presetLink[\s\S]{0,160}document\.createElement\('a'\)/);
  assert.match(indexSource, /link\.href = searchPresetHref\(preset/);
});

test('browser routes use path scope as the authoritative search context', () => {
  const indexSource = source('index.js');

  assert.match(indexSource, /activeSearchScope = searchScopes\.find\(kind => pathname ===/);
  assert.match(indexSource, /const contextKind = searchContextKind\(\)[\s\S]{0,120}selectedKinds\.filter\(kind => kind === contextKind\)/);
  assert.match(indexSource, /const base = scope \? `\/\$\{scope\}` : '\/search'/);
  assert.match(indexSource, /if \(contextKind && kind !== contextKind\) return '';/);
  assert.match(indexSource, /data-search-filter-section="\$\{escapeHtml\(kind\)\}"/);
  assert.match(indexSource, /window\.addEventListener\('popstate', handleBrowserPopState\)/);
  assert.doesNotMatch(indexSource, /window\.location\.hash|addEventListener\('hashchange'/);
});

test('entity details enter their scoped category context', () => {
  const indexSource = source('index.js');

  assert.match(indexSource, /function selectedEntityCategory\(\)[\s\S]{0,320}'__video__:'[\s\S]*?'videos'[\s\S]*?'__clip__:'[\s\S]*?'clips'[\s\S]*?'__playlist__:'[\s\S]*?'playlists'[\s\S]*?'__channel__:'[\s\S]*?'channels'/);
  assert.match(indexSource, /function searchContextKind\(\)[\s\S]{0,300}selected === '__search__' \? activeSearchScope : selectedEntityCategory\(\)/);
  assert.match(indexSource, /function activeSidebarCategory\(\)[\s\S]{0,260}return selectedEntityCategory\(\)/);
  assert.match(indexSource, /function activateSearchFromSelection[\s\S]{0,240}const scope = searchContextKind\(\)[\s\S]{0,160}activeSearchScope = scope/);
  assert.match(indexSource, /search\.placeholder = selected === '__history__'[\s\S]{0,320}selected\.startsWith\('__playlist__:'\)[\s\S]{0,180}selected\.startsWith\('__channel__:'\)[\s\S]{0,120}placeholders\[contextKind\]/);
  assert.doesNotMatch(indexSource, /fetchEntitySearchFilters|hydrateEntitySearchFilters/);
});

test('playlist detail reuses the sidebar video search facets', () => {
  const indexSource = source('index.js');

  assert.match(indexSource, /search\.placeholder = selected === '__history__'[\s\S]{0,220}selected\.startsWith\('__playlist__:'\)[\s\S]{0,100}'Search this playlist'/);
  assert.match(indexSource, /function searchContextKind\(\)[\s\S]{0,100}selected\.startsWith\('__playlist__:'\)[\s\S]{0,40}'videos'/);
  assert.match(indexSource, /fetchVideoCollection\(\{[\s\S]{0,650}useSearchFacets: true/);
  assert.match(indexSource, /reactionCounts: payload\.reactionCounts/);
  assert.match(indexSource, /uploaderCategoryCounts: payload\.uploaderCategoryCounts/);
  assert.match(indexSource, /const distinctVideoCount = Number\([\s\S]{0,180}payload\.distinctTotal/);
  assert.match(indexSource, /setPresetLinkCount\('videos', distinctVideoCount\)/);
  assert.doesNotMatch(indexSource, /function playlistVideoFiltersHtml/);
});

test('scoped searches surface incomplete results without caching their facet counts', async () => {
  const indexSource = source('index.js');
  const fetchCollection = indexSource.slice(indexSource.indexOf('async function fetchVideoCollection('),
    indexSource.indexOf('async function fetchChannelPlaylists('));
  assert.match(fetchCollection, /const payload = await fetchViewData\(path\);\s*if \(payload.resultsIncomplete \|\| payload.pluginErrors\?\.length\) return payload;/);
  assert.equal((indexSource.match(/const pluginErrors = \[\.\.\.\(payload.pluginErrors \|\| \[\]\)\];/g) || []).length, 3);
  assert.match(indexSource, /if \(!payload.resultsIncomplete\) scheduleAdjacentPagePrefetch\(pageInfo, page => fetchVideoCollection/);
  const context = {
    pageSizeNumber: () => 100,
    remotePageInfo: (total, length, limit) => ({total, length, limit}),
    viewDataCache: new Map(),
    viewDataCacheLimit: 1,
    cachedRequest: (cache, path, fetchData) => fetchData(),
    fetch: async () => ({ok: false, status: 404, json: async () => ({message: 'Item missing'})}),
  };
  vm.createContext(context);
  vm.runInContext(namedFunctionSource(indexSource, 'remotePayloadPageInfo'), context);
  vm.runInContext(namedFunctionSource(indexSource, 'fetchViewData'), context);
  await assert.rejects(context.fetchViewData('/api/videos/example'), {message: 'Item missing', status: 404});
  assert.equal(context.remotePayloadPageInfo({total: 1, limit: 100, resultsIncomplete: true}, 1).resultsIncomplete, true);
  assert.equal(context.remotePayloadPageInfo({total: 2, limit: 100}, 2).resultsIncomplete, false);
});

test('channel detail search stays scoped to channel-owned videos', () => {
  const indexSource = source('index.js');

  assert.match(indexSource, /let channelDetailSearchActive = false/);
  assert.match(indexSource, /function searchContextKind\(\)[\s\S]{0,160}selected\.startsWith\('__channel__:'\)[\s\S]{0,40}'videos'/);
  assert.match(indexSource, /channelDetailSearchActive = params\.has\('q'\)[\s\S]{0,100}applySearchLocation\('\/videos', params, 'channel-detail'\)/);
  assert.match(indexSource, /selected\.startsWith\('__channel__:'\)[\s\S]{0,120}'Search channel'/);
  assert.match(indexSource, /function hydrateChannelVideoSearchFilters\(channelId, channelLabel, generation\)[\s\S]{0,100}fetchChannelSearch\(channelId, '', 1, 1\)/);
  assert.match(indexSource, /function hydrateChannelVideoSearchFilters[\s\S]{0,650}renderChannelVideoSearchFacets\(payload\)[\s\S]{0,120}setPresetLinkLabel\('videos', channelLabel \|\| channelId\)/);
  assert.match(indexSource, /if \(!channelDetailSearchActive\) \{[\s\S]{0,220}hydrateChannelVideoSearchFilters\([\s\S]{0,160}channel\.title \|\| channelReference/);
  assert.match(indexSource, /if \(channelDetailSearchActive\)[\s\S]{0,700}fetchChannelSearch\(channelId, query\)/);
  assert.match(indexSource, /function fetchChannelSearch[\s\S]{0,400}video_channel_id: channelId/);
  assert.match(indexSource, /setPresetLinkLabel\('videos', channel\.title \|\| channelReference\)/);
  assert.match(indexSource, /updateDocumentTitle\(\{ itemTitle: channel\.title \|\| channelReference \}\);[\s\S]{0,140}search\.placeholder = channel\.title \? `Search \$\{channel\.title\}` : 'Search channel'/);
  assert.match(indexSource, /function activeSidebarCategory\(\)[\s\S]{0,180}selected\.startsWith\('__channel__:'\)[\s\S]{0,80}return 'videos'/);
  assert.match(indexSource, /function browserSearchFieldAppliesToCurrentContext\(plugin\)[\s\S]{0,220}selected\.startsWith\('__channel__:'\)[\s\S]{0,60}'videos'/);
  assert.match(indexSource, /if \(selected\.startsWith\('__channel__:'\)\)[\s\S]{0,220}const nextActive = Boolean\(search\.value\.trim\(\)\)[\s\S]{0,140}activeSearchScope = 'videos'[\s\S]{0,140}if \(nextActive\) applySearchPresetState\(activeSearchScope\)[\s\S]{0,100}updateCurrentUrl\(true\)/);
  assert.match(indexSource, /fetchChannelSearch\(channelId, query\);[\s\S]{0,2400}groupedVideoCard\(result, query/);
});

test('video facets open and refresh an empty-query search on the current channel', () => {
  const calls = [];
  const context = {
    URL, URLSearchParams, window: { location: { origin: 'http://library.test' } },
    selected: '__channel__:@example', channelDetailSearchActive: false,
    channelDetailTab: 'playlisted-videos', defaultChannelDetailTab: 'history', currentPage: 2,
    localChannelHref: channel => `/channels/${channel}`,
    appendUrlParams: (base, params) => `${base}?${params}`,
    searchUrl: () => '/videos?vr=none&plugin-chat-present=1',
    searchKindForFacet: () => 'videos', syncSearchKindFilter() {},
    syncSearchFieldVisibility() {}, showSearchMetaProgress() {},
    setBrowserUrl: (href, replace) => { calls.push([href, replace]); return true; },
    render: () => calls.push('render'),
  };
  const indexSource = source('index.js');
  vm.createContext(context);
  for (const name of [
    'channelDetailParams', 'hrefForCurrentSelection', 'updateCurrentUrl',
    'usesSearchFacets', 'activateSearchFromSelection', 'scopedVideoDetailSearchActive', 'refreshSearchAfterFilterChange',
  ]) vm.runInContext(namedFunctionSource(indexSource, name), context);
  assert.equal(context.activateSearchFromSelection(), false);
  context.refreshSearchAfterFilterChange('reactions', false);
  const href = '/channels/@example?vr=none&plugin-chat-present=1&q=&tab=playlisted-videos';
  assert.equal(context.channelDetailSearchActive, true);
  assert.equal(context.currentPage, 1);
  assert.deepEqual(calls, [[href, false]]);
  context.refreshSearchAfterFilterChange('reactions', false);
  assert.deepEqual(calls.slice(1), [[href, true], 'render']);
});

test('foreground loads share the app loading status lifecycle', () => {
  const indexSource = source('index.js');
  const renderStart = indexSource.indexOf('async function renderCurrentView()');
  const playlistStart = indexSource.indexOf("if (selected.startsWith('__playlist__:')) {", renderStart);
  const historyStart = indexSource.indexOf("if (selected === '__history__')", playlistStart);
  const playlistSource = indexSource.slice(playlistStart, historyStart);

  assert.match(indexSource, /function beginLoadingStatus\(\{ reset = false \} = \{\}\)/);
  assert.match(indexSource, /function finishLoadingStatus\(token\)/);
  assert.match(indexSource, /async function withLoadingStatus\(load\)/);
  assert.match(indexSource, /async function render\(\) \{\s*const loadingToken = beginLoadingStatus\(\{ reset: true \}\)/);
  assert.match(source('index.html'), /\.loading-dots \{[^}]*animation: loading-dots-grow [\d.]+ms steps\(3, jump-start\)/);
  assert.match(
    indexSource,
    /function hydrateChannelTabCounts[\s\S]{0,900}withLoadingStatus\(\(\) => \([\s\S]{0,160}fetchChannelTabCount/,
    'lazy channel tab counts must keep the shared loading status active',
  );
  assert.match(
    indexSource,
    /if \(selected !== '__search__' && !collection && !selected\.startsWith\('__playlist__:'\)\) \{\s*searchResultsRendered = false;\s*stopSearchMetaProgress\(\);/,
  );
  assert.equal(
    (playlistSource.match(/stopSearchFilterProgress\(\);/g) || []).length,
    2,
    'the active playlist render must clear progress after success or failure',
  );
  assert.doesNotMatch(indexSource, /meta\.textContent = ['`]Loading /);
  assert.match(indexSource, /stopSearchProgress\(\);\s*empty\.hidden = true;\s*empty\.textContent = '';\s*const preserveHistoryChrome/);
  assert.match(source('index.html'), /<div id="empty"[^>]*><\/div>/);
  assert.match(
    indexSource,
    /function scheduleAdjacentPagePrefetch[\s\S]{0,900}await withLoadingStatus\(\(\) => Promise\.all/,
    'background page warming must share the visible loading status',
  );
});

test('scroll pagination shows loading before rendering an already available page', async () => {
  const frames = [];
  const classes = new Set();
  const status = {
    hidden: true, children: [],
    classList: {toggle: (name, enabled) => enabled ? classes.add(name) : classes.delete(name)},
    setAttribute() {}, removeAttribute() {}, replaceChildren(...children) { this.children = children; },
  };
  const context = {
    loadingStatus: status, loadingStatusEpoch: 0, loadingStatusToken: 0,
    activeLoadingStatusTokens: new Set(), pendingPageBoundaryLanding: 'top', renderGeneration: 0,
    document: {hidden: false, createElement: () => ({setAttribute() {}})},
    window: {requestAnimationFrame: callback => frames.push(callback)},
    cancelAdjacentPagePrefetch() {}, activeBrowserCollection: () => null,
    selected: '__search__', data: null, title: {textContent: 'Previous page'}, meta: {textContent: ''},
  };
  const indexSource = source('index.js');
  vm.createContext(context);
  for (const name of ['renderLoadingMessage', 'renderLoadingStatus', 'resetLoadingStatus', 'beginLoadingStatus', 'finishLoadingStatus',
    'renderCurrentView', 'render']) vm.runInContext(namedFunctionSource(indexSource, name), context);

  const rendering = context.render();
  assert.equal(status.hidden, false);
  assert.equal(status.children[0].textContent, 'Loading');
  assert.equal(status.children[1].className, 'loading-dots');
  assert.equal(status.children[1].innerHTML, '<span>.</span><span>.</span><span>.</span>');
  assert.ok(classes.has('scroll-page-loading'));
  frames.shift()();
  assert.equal(context.title.textContent, 'Previous page');
  assert.equal(status.hidden, false);
  frames.shift()();
  await rendering;
  assert.equal(context.title.textContent, 'Previous page', 'preserve the shell heading before bootstrap');
  assert.equal(status.hidden, true);
  assert.equal(status.children.length, 0);
  assert.equal(classes.has('scroll-page-loading'), false);
});

test('internal channel links prefer aliases while channel queries use canonical ids', () => {
  const indexSource = source('index.js');

  assert.match(indexSource, /video\.metadata_channel_reference \|\| channelId/);
  assert.match(indexSource, /playlist\.owner_channel_reference \|\| playlist\.owner_channel_id/);
  assert.match(indexSource, /channel\.preferred_reference \|\| channel\.channel_id/);
  assert.match(indexSource, /replace\(\/%40\/gi, '@'\)/);
  assert.match(
    indexSource,
    /fetchViewData\(\s*`\/api\/channels\/\$\{encodeChannelReference\(channelReference\)\}`/,
  );
  assert.match(indexSource, /const channelId = channel\.channel_id \|\| channelReference/);
});

test('playlist unavailable and removed filters are persisted opt-ins', () => {
  const indexSource = source('index.js');

  assert.match(indexSource, /unavailable: filterPreferenceEnabled\(filterPreferenceKeys\.unavailablePlaylistVideos\)/);
  assert.match(indexSource, /removed: filterPreferenceEnabled\(filterPreferenceKeys\.removedPlaylistVideos\)/);
  assert.match(indexSource, /function savePlaylistVideoOptInPreferences\(\)[\s\S]{0,180}playlistVideoOptInFilters/);
  assert.match(indexSource, /selected\.startsWith\('__playlist__:'\) && groupName === 'videos'[\s\S]{0,160}savePlaylistVideoOptInPreferences\(\)/);
});

test('playlist search groups unavailable under availability without a status facet', () => {
  const indexSource = source('index.js');
  const availabilityStart = indexSource.indexOf('const playlistAvailabilityMetaFilterDefinitions');
  const ownershipStart = indexSource.indexOf('const playlistOwnershipMetaFilterDefinitions');
  const availabilitySource = indexSource.slice(availabilityStart, ownershipStart);

  assert.ok(availabilityStart >= 0);
  assert.ok(availabilitySource.indexOf("key: 'unavailable'") < availabilitySource.indexOf("key: 'unknown'"));
  assert.match(indexSource, /key: 'playlistAvailability'[\s\S]{0,220}allLabel: 'Availability'/);
  assert.doesNotMatch(indexSource, /key: 'playlistStatus'/);
  assert.doesNotMatch(indexSource, /allLabel: 'Status', kind: 'playlists'/);
});

test('playlist cards show visibility before counts and pluralize video counts', () => {
  const indexSource = source('index.js');
  const cardSource = indexSource.slice(
    indexSource.indexOf('function cardFor('),
    indexSource.indexOf('function playlistStatusLabelHtml('),
  );

  assert.ok(
    cardSource.indexOf('playlistVisibilityLabelHtml(playlist)')
      < cardSource.indexOf('playlistCount ?'),
  );
  assert.match(indexSource, /count === 1 \? 'video' : 'videos'/);
});

test('native card IDs share a title-adjacent copy control and detailed-only layout', () => {
  const indexSource = source('index.js');
  const indexHtml = source('index.html');
  const document = {createElement: () => ({children: [], append(child) { this.children.push(child); }})};
  const video = videoCardHelpers({document});
  assert.match(
    video.titleRowHtml({title: 'Example title', localUrl: '/videos/example123', videoId: 'example123'}),
    /<a class="playlist-title" href="\/videos\/example123">Example title<\/a> <button type="button" class="entity-card-id" data-copy-entity-id="example123"[^>]*>example123<\/button>/,
  );
  const context = {
    window: { YTLibraryVideoCard: video },
    document,
  };
  vm.runInNewContext(source('collection-card.js'), context);
  for (const [kind, functionName] of [['playlist', 'cardFor'], ['channel', 'channelCardFor'], ['clip', 'clipCardFor']]) {
    const renderer = namedFunctionSource(indexSource, functionName);
    assert.ok(renderer.includes(`entityKind: '${kind}'`));
    assert.ok(renderer.includes(`entityId: ${kind}.${kind}_id`));
    const article = context.window.YTLibraryCollectionCard.create({
      titleHtml: '<a href="/details">Title</a>', entityKind: kind, entityId: 'example&lt;"',
    });
    assert.match(article.children[0].innerHTML,
      /<a href="\/details">Title<\/a> <button type="button" class="entity-card-id" data-copy-entity-id="example&amp;lt;&quot;"/);
    assert.ok(article.children[0].innerHTML.includes(`aria-label="Copy ${kind} ID example&amp;lt;&quot;"`));
  }
  assert.doesNotMatch(video.entityTitleGroupHtml('<span>Unknown</span>', 'channel', ''), /button/);
  assert.match(indexSource, /VideoCard\.entityTitleGroupHtml\([^\n]*'playlist', playlist\.playlist_id\)/);
  assert.match(
    indexHtml,
    /\.search-grid:not\(\.layout-detailed\) \.entity-card-id \{ display: none; \}/,
  );
});

test('the same card slot and exact detail links serve any playable match provider', () => {
  const indexSource = source('index.js');
  const nodes = tag => ({
    tag, dataset: {}, children: [], classList: {add() {}},
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = nodes; },
    setAttribute(name, value) { this[name] = value; },
  });
  const helpers = videoCardHelpers();
  const videoMatchRenderers = new WeakMap();
  const context = {
    URLSearchParams, videoMatchRenderers, document: {createElement: nodes},
    escapeHtml: helpers.escapeHtml, searchHighlight: helpers.searchHighlight,
    localVideoHref: id => `/videos/${id}`, localCollectionItemHref: (id, item) => `/${id}/${item}`,
    appendUrlParams: (base, params) => `${base}?${params}`,
    appendPluginSearchFilterParams: () => {},
    browserSearchPlugin: id => ({search: {label: id}}),
    searchVideoCardFor: (video, options) => {
      const slot = nodes('div');
      return {video, ...options, searchMatches: slot, querySelector: () => slot};
    },
  };
  for (const name of ['groupedVideoCard', 'applyCardSearchHits', 'renderSearchMatchGroups']) {
    vm.runInNewContext(namedFunctionSource(indexSource, name), context);
  }
  context.nativeHitFields = {};
  const rows = name => [1, 2, 3, 4].map(n => ({target: `${name}/${n}`, snippet: '<mark>needle</mark>'}));
  const hits = {existing: rows('a'), test_provider: rows('b').map(({target}) => ({
    target, field: 'chapter_heading', label: 'Chapter',
    segments: [{text: 'Café', match: true}, {text: ' <mark>example</mark>'}],
  }))};
  for (const result of [
    {kind: 'video', item: {video_id: 'abcdefghijk'}, channelMatches: hits},
    {kind: 'plugin', pluginId: 'music', item: {video_id: 'ABCDEFGHIJK'},
      trackSummary: {title: 'A track', count: 2}, channelMatches: hits},
  ]) {
    const card = context.groupedVideoCard(result, 'cafe', [], 'compact');
    const slot = card.searchMatches;
    assert.deepEqual(Array.from(slot.children, group => group.children.length), [3, 3]);
    const render = videoMatchRenderers.get(slot);
    render('grid');
    assert.deepEqual(Array.from(slot.children, group => group.children.length), [5, 5]);
    render('detailed');
    assert.deepEqual(Array.from(slot.children, group => group.children.length), [5, 5]);
    for (const [index, provider] of ['existing', 'test_provider'].entries()) {
      const href = new URL(slot.children[index].children[4].href, 'http://test');
      assert.equal(href.pathname, `/videos/${result.item.video_id}`);
      assert.equal(href.searchParams.get('panel'), provider);
      assert.equal(href.searchParams.get('hit'), hits[provider][3].target);
    }
    const rendered = '<mark class="search-highlight">Café</mark> &lt;mark&gt;example&lt;/mark&gt;';
    assert.ok(slot.children[1].children[4].innerHTML.endsWith(rendered));
    const detail = nodes('span');
    helpers.searchHighlight.apply(detail, hits.test_provider[0]);
    assert.equal(detail.innerHTML, rendered);
    const standalone = context.searchVideoCardFor({}, {});
    context.applyCardSearchHits(standalone, {searchHits: [hits.test_provider[0]]}, 'grid');
    assert.equal(standalone.searchMatches.children[0].children[1].innerHTML, rendered);
  }
});

test('content warnings render only on detailed video cards', () => {
  const indexSource = source('index.js');
  const indexHtml = source('index.html');

  assert.match(
    indexSource,
    /function contentWarningHtml\(video\)[\s\S]*?<strong>Content warning<\/strong>/,
  );
  assert.match(indexSource, /contentWarningHtml: contentWarningHtml\(video\)/);
  assert.match(namedFunctionSource(indexSource, 'videoDetailCardFor'), /contentWarningHtml: contentWarningHtml\(video\)/);
  assert.match(
    indexHtml,
    /\.search-grid:not\(\.layout-detailed\) \.content-warning \{ display: none; \}/,
  );
  assert.match(indexHtml, /\.details\.content-warning \{ color: var\(--warn\); \}/);
  assert.match(indexHtml, /\.content-warning strong \{ font-weight: 650; \}/);
});

test('compact channel cards retain only a right-aligned YouTube link', () => {
  const indexSource = source('index.js');
  const indexHtml = source('index.html');
  const channelCardSource = indexSource.slice(
    indexSource.indexOf('function channelCardFor('),
    indexSource.indexOf('function externalLinkSvg('),
  );

  assert.match(channelCardSource, /className: 'channel-card'/);
  assert.match(channelCardSource, /entityId: channel\.channel_id/);
  assert.match(channelCardSource, /class="channel-archivarix-id">Archivarix/);
  assert.match(channelCardSource, /class="playlist-link channel-youtube-link"/);
  assert.match(channelCardSource, /class="playlist-link channel-archivarix-link"/);
  assert.match(indexHtml, /\.search-grid\.layout-compact \.channel-archivarix-link \{ display: none; \}/);
  assert.match(indexHtml, /\.search-grid\.layout-compact \.channel-card-links \{ justify-content: flex-end; \}/);
});

test('channel detail titles link to YouTube with the video title treatment', () => {
  const indexSource = source('index.js');
  const document = {
    createElement() {
      return {children: [], append(...children) { this.children.push(...children); }};
    },
  };
  const video = videoCardHelpers({document});
  const context = {
    window: {YTLibraryVideoCard: video},
    escapeHtml: video.escapeHtml,
    document,
    isSubscribedChannel: () => false,
    annotationCardOptions: () => ({}),
    externalLinkSvg: () => '',
    channelNotificationHtml: () => '',
    channelDatesHtml: () => '',
    featuredChannelsHtml: () => '',
  };
  vm.runInNewContext(source('collection-card.js'), context);
  context.CollectionCard = context.window.YTLibraryCollectionCard;
  vm.runInNewContext(namedFunctionSource(indexSource, 'channelDetailCardFor'), context);
  const htmlFor = channel => context.channelDetailCardFor(channel).children[0].children[0].children[1].innerHTML;
  const suppliedUrl = htmlFor({
    channel_id: 'UCexample', title: 'Music & <More>', url: 'https://www.youtube.com/@example',
  });
  assert.match(suppliedUrl, /<a class="video-title playlist-title" href="https:\/\/www\.youtube\.com\/@example" target="_blank" rel="noreferrer">Music &amp; &lt;More&gt;<\/a>/);
  assert.match(suppliedUrl, /<\/a> <button[^>]*data-copy-entity-id="UCexample"[^>]*>UCexample<\/button>/);
  assert.match(htmlFor({ channel_id: 'UC example' }), /class="video-title playlist-title" href="https:\/\/www\.youtube\.com\/channel\/UC%20example"/);
  const noUrl = htmlFor({ title: 'Unresolved channel' });
  assert.match(noUrl, /<span class="video-title">Unresolved channel<\/span>/);
  assert.doesNotMatch(noUrl, /<a class="video-title/);
  assert.match(namedFunctionSource(indexSource, 'channelCardFor'), /localChannelHref\(channelReference\)/);
});

test('channel cards render only exceptional persisted statuses', () => {
  const indexSource = source('index.js');
  const channelCardSource = namedFunctionSource(indexSource, 'channelCardFor');
  const channelDetailSource = namedFunctionSource(indexSource, 'channelDetailCardFor');

  for (const cardSource of [channelCardSource, channelDetailSource]) {
    assert.match(cardSource, /const status = String\(channel\.status \|\| ''\)\.toLowerCase\(\)/);
    assert.match(
      cardSource,
      /\$\{status \? `<span class="badge">\$\{escapeHtml\(status\)\}<\/span>` : ''\}/,
    );
    assert.doesNotMatch(cardSource, /status \|\| ['"]active['"]/i);
  }
});

test('featured channels render only on detailed cards with internal and external links', () => {
  const indexSource = source('index.js');
  const indexHtml = source('index.html');
  const featuredSource = namedFunctionSource(indexSource, 'featuredChannelsHtml');
  const channelCardSource = namedFunctionSource(indexSource, 'channelCardFor');
  const channelDetailSource = namedFunctionSource(indexSource, 'channelDetailCardFor');

  assert.match(featuredSource, /Featured:/);
  assert.match(featuredSource, /featured\.cataloged && featured\.preferred_reference/);
  assert.match(featuredSource, /localChannelHref\(featured\.preferred_reference\)/);
  assert.match(featuredSource, /featured-channel-external/);
  assert.match(featuredSource, /externalLinkSvg\(\)/);
  assert.match(channelCardSource, /featuredChannelsHtml\(channel\)/);
  assert.match(channelDetailSource, /featuredChannelsHtml\(channel\)/);
  assert.match(
    indexHtml,
    /\.search-grid:not\(\.layout-detailed\) \.channel-featured-channels \{ display: none; \}/,
  );
});

test('playlist cards render one owner separately from collaborators', () => {
  const indexSource = source('index.js');
  const videoCardSource = source('video-card.js');

  assert.match(indexSource, /const people = \[owner, \.\.\.collaborators\]/);
  assert.match(indexSource, /names \+= ` and \$\{playlistPersonNameHtml\(collaborators\[0\]\)\}`/);
  assert.match(indexSource, /names \+= ` and \$\{collaborators\.length\} others`/);
  assert.match(indexSource, /playlist-creator-avatars/);
  assert.match(
    videoCardSource,
    /value\.startsWith\('\/'\) \|\| value\.startsWith\('#'\)/,
  );
  assert.match(indexSource, /return linkTargetAttributes\(href\);/);
});

test('admin runtime polling owns queue controls and recovers on tab return', () => {
  const adminSource = source('admin.js');
  const adminHtml = source('admin.html');

  assert.match(adminSource, /const runtimeStatusPollMs = 5000;/);
  assert.match(adminSource, /const runtimeStatusRequestTimeoutMs = 5000;/);
  assert.match(adminSource, /const statusRequestTimeoutMs = 15000;/);
  assert.match(adminSource, /function renderRuntimeStatus\(data\)/);
  assert.match(adminSource, /'\/api\/admin\/runtime\/status'/);
  assert.match(adminSource, /fields\.startWorkerQueue\.disabled = queueWorkerActive \|\| queueStartPending;/);
  assert.match(adminSource, /fields\.startWorkerQueue\.addEventListener\('click', startQueueNow\)/);
  assert.match(adminSource, /AdminTransport\.postJson\('\/api\/admin\/queue\/resume'\)/);
  assert.match(adminSource, /fields\.stopWorkerQueue\.disabled = !queueWorkerRunning \|\| queueWorkerStopping;/);
  assert.match(adminSource, /function renderServiceUnavailable\(error\)/);
  assert.match(adminSource, /fields\.serviceStatus\.textContent = 'Unavailable';/);
  assert.match(adminSource, /document\.addEventListener\('visibilitychange'/);
  assert.match(adminSource, /function suspendAdminPage\(\)/);
  assert.match(adminSource, /function resumeAdminPage\(\)/);
  assert.match(adminSource, /disconnectAdminEventStreams\(\);/);
  assert.match(adminSource, /state\.controller\?\.abort\(\);/);
  assert.match(adminSource, /window\.addEventListener\('pagehide', suspendAdminPage\)/);
  assert.match(adminSource, /window\.addEventListener\('pageshow', resumeAdminPage\)/);
  assert.match(adminSource, /document\.addEventListener\('freeze', suspendAdminPage\)/);
  assert.match(adminSource, /document\.addEventListener\('resume', resumeAdminPage\)/);
  assert.match(adminHtml, /id="startWorkerQueue" type="button" disabled/);
  assert.match(adminHtml, /id="stopWorkerQueue" type="button" disabled/);
});

test('admin bounds unattended live logs and rebuilds streams after wake', () => {
  const adminSource = source('admin.js');

  assert.match(adminSource, /const maxLiveLogRows = 500;/);
  assert.match(adminSource, /function trimLiveLogRows\(\)/);
  assert.match(adminSource, /logState\.rows\.splice\(maxLiveLogRows\)/);
  assert.match(adminSource, /queueEventStream\?\.close\(\);/);
  assert.match(adminSource, /logEventStream\?\.close\(\);/);
  assert.match(adminSource, /if \(queueEventStream \|\| !adminPageIsActive\(\)\) return;/);
  assert.match(adminSource, /if \(logEventStream \|\| !adminPageIsActive\(\)\) return;/);
  assert.match(adminSource, /if \(!adminPageIsActive\(\)\) return;/);
});

test('admin status polling renders the Archivarix UTC reset countdown', () => {
  const adminSource = source('admin.js');
  const adminHtml = source('admin.html');

  assert.match(adminHtml, /id="archivarixRequestsUtcRemaining"/);
  assert.match(adminSource, /function fmtUtcWindowRemaining\(windowEndsAt, nowMs = Date\.now\(\)\)/);
  assert.match(adminSource, /Math\.ceil\(\(windowEndMs - nowMs\) \/ 60000\)/);
  assert.match(adminSource, /`\(\$\{archivarixRemaining\} remaining\)`/);
});

test('admin status polling renders the latest manual or scheduled update result', () => {
  const adminSource = source('admin.js');

  assert.match(adminSource, /function formatUpdateResult\(result\)/);
  assert.match(adminSource, /result\?\.queuedAt \? `\$\{fmtTime\(result\.queuedAt\)\}: ` : ''/);
  assert.match(adminSource, /result\?\.source === 'scheduled' \? 'Scheduled: queued' : 'Queued'/);
  assert.match(adminSource, /updateSchedule\.lastResult\?\.queuedAt/);
  assert.match(adminSource, /fields\.updateStatus\.textContent = updateSchedule\.lastResult\?\.queuedAt/);
  assert.match(adminSource, /if \(!updateRequestPending\)/);
  assert.match(adminSource, /formatUpdateResult\(result\.queue \|\| \{\}\)/);
});

test('admin shows durable remote cookie status separately from update results', () => {
  const adminSource = source('admin.js');
  const adminHtml = source('admin.html');

  assert.match(adminHtml, /id="updateCookieStatus"/);
  assert.match(adminSource, /function effectiveCookieStatus\(kind, authStatus\)/);
  assert.match(adminSource, /function renderUpdateCookieStatuses\(statuses = \{\}\)/);
  assert.match(adminSource, /\['youtube', 'YouTube'\]/);
  assert.match(adminSource, /\['google', 'My Activity'\]/);
  assert.match(adminSource, /\['archivarix', 'Archivarix'\]/);
  assert.doesNotMatch(namedFunctionSource(adminSource, 'effectiveCookieStatus'), /modifiedAt|cookieFileStatuses/);
  assert.match(adminSource, /renderUpdateCookieStatuses\(data\.cookieAuthStatuses \|\| \{\}\)/);
});

test('cookie tracker retains the last remote result through file changes until another check', () => {
  const context = { cookieFileStatuses: {} };
  vm.runInNewContext(namedFunctionSource(source('admin.js'), 'effectiveCookieStatus'), context);
  for (const kind of ['youtube', 'google', 'archivarix']) {
    for (const fileStatus of [
      {exists: true, valid: true, modifiedAt: '2026-11-23T19:32:27Z', unexpiredMatchingCookieCount: 3},
      {exists: true, valid: true, unexpiredMatchingCookieCount: 0},
      {exists: false}, {exists: true, valid: false},
    ]) {
      context.cookieFileStatuses[kind] = fileStatus;
      for (const status of ['valid', 'expired', 'rejected', 'error']) {
        const result = context.effectiveCookieStatus(kind, {
          status, checked_at: '2026-11-23T19:31:53Z', message: 'Observed response',
        });
        assert.equal(result.label, status);
        assert.equal(result.checkedAt, '2026-11-23T19:31:53Z');
        assert.equal(result.tone, status === 'valid' ? 'valid' : 'warn');
        assert.match(result.message, /Last authentication check/);
      }
      const next = context.effectiveCookieStatus(kind, {status: 'expired', checked_at: '2026-11-24T12:00:00Z'});
      assert.equal(next.label, 'expired');
      assert.equal(next.checkedAt, '2026-11-24T12:00:00Z');
    }
    assert.equal(context.effectiveCookieStatus(kind, {}).label, 'not checked');
    assert.equal(context.effectiveCookieStatus(kind, {}).checkedAt, '');
  }
});

test('OAuth status follows the checkbox without altering cookie statuses or enabling API', () => {
  const adminSource = source('admin.js');
  const context = {
    currentCookieAuthStatuses: {}, currentYoutubeOAuthStatus: {},
    fields: {
      youtubeDataApiEnabled: { checked: false },
      updateCookieStatus: { replaceChildren(...children) { this.children = children; } },
    },
    document: { createTextNode: text => ({ textContent: text }), createElement: () => ({ replaceChildren(...children) { this.children = children; } }) },
    fmtTime: value => `formatted:${value}`,
  };
  // Stop before the subsequent async loader rather than evaluating the whole page.
  const start = adminSource.indexOf('function renderUpdateCookieStatuses(');
  const end = adminSource.indexOf('async function loadCookieStatuses(', start);
  vm.runInNewContext(namedFunctionSource(adminSource, 'effectiveCookieStatus'), context);
  vm.runInNewContext(adminSource.slice(start, end), context);
  const render = () => context.renderUpdateCookieStatuses({ youtube: { status: 'valid' } });
  const tail = () => context.fields.updateCookieStatus.children.find(item => item.className === 'cookie-oauth-tail');
  const oauth = () => tail()?.children.find(item => item.id === 'youtubeOAuthStatus');
  const cookieTexts = () => context.fields.updateCookieStatus.children.flatMap(item => item === tail() ? item.children.slice(0, 1) : [item]).map(item => item.textContent);
  render();
  assert.equal(oauth(), undefined);
  const cookies = cookieTexts();
  context.fields.youtubeDataApiEnabled.checked = true;
  context.currentYoutubeOAuthStatus = { enabled: false, expiresAt: '2099-01-01T00:00:00Z' };
  render();
  assert.equal(oauth().textContent, 'OAuth: save to enable');
  for (const [label, tone] of [['ready', 'valid'], ['sign-in required', 'warn'], ['refresh on next use', '']]) {
    context.currentYoutubeOAuthStatus = { enabled: true, label, tone, message: 'Local check', expiresAt: '2099-01-01T00:00:00Z' };
    render();
    assert.equal(oauth().textContent, `OAuth: ${label} (expires: formatted:2099-01-01T00:00:00Z)`);
    assert.match(oauth().title, /Local check.*2099/);
    assert.equal(context.fields.updateCookieStatus.children.at(-1), tail());
    assert.equal(tail().children.at(-1), oauth());
    assert.deepEqual(cookieTexts(), cookies);
    context.fields.youtubeDataApiEnabled.checked = false;
    render();
    assert.equal(oauth(), undefined);
    context.fields.youtubeDataApiEnabled.checked = true;
  }
  context.currentYoutubeOAuthStatus = { enabled: true, label: 'not configured' };
  render();
  assert.equal(oauth().textContent, 'OAuth: not configured');
  const checked = '2099-01-02T00:00:00Z';
  const prior = '2099-01-01T00:00:00Z';
  context.renderUpdateCookieStatuses({
    youtube: { status: 'valid', checked_at: checked, last_valid_at: checked },
    google: { status: 'expired', checked_at: checked, last_valid_at: prior },
    archivarix: { status: 'error', checked_at: checked, last_valid_at: '' },
  });
  assert.deepEqual(cookieTexts().slice(1), [
    `YouTube: valid (checked: formatted:${checked}, last valid: formatted:${checked});`,
    `My Activity: expired (checked: formatted:${checked}, last valid: formatted:${prior});`,
    `Archivarix: error (checked: formatted:${checked}, last valid: not recorded)`,
  ]);
  assert.match(adminSource, /youtubeDataApiEnabled\.addEventListener\('change',[\s\S]{0,100}renderUpdateCookieStatuses/);
  assert.match(adminSource, /saveAdminSetting\('youtube_data_api_enabled', \{ youtube_data_api_enabled:/);
  assert.match(source('admin.html'), /\.cookie-oauth-tail \{ display: inline-flex; flex-wrap: wrap; gap: 4px 16px; \}/);
  assert.doesNotMatch(source('admin.html'), /cookie-auth-group/);
});

test('proxy edits debounce, survive polling, and discard superseded validation errors', async () => {
  const script = source('admin.js');
  const initial = {useProxy: true, proxy: 'socks5h://localhost:1080', displayTimezone: 'UTC'};
  const fields = Object.fromEntries(['useProxy', 'proxyUrl', 'proxyAddress', 'proxyUrlError', 'settingsStatus',
    'displayTimezone', 'weekStartMonday', 'weekStartSunday', 'hideEmptyFilters', 'youtubeDataApiEnabled']
    .map(key => [key, {setAttribute() {}}]));
  const timers = new Map();
  const requests = [];
  const context = {
    fields, URL, proxyRevision: 0, proxyDraft: false, timezoneDraft: false, proxySaveTimer: null,
    settingsSaving: false, pendingAdminSettings: new Map(), savedAdminSettings: initial,
    window: {
      setTimeout(fn, delay) { assert.equal(delay, 5000); timers.set(fn, fn); return fn; },
      clearTimeout(id) { timers.delete(id); },
    },
    AdminTransport: {postJson(path, params) {
      return new Promise((resolve, reject) => requests.push({params, resolve, reject}));
    }},
    currentCookieAuthStatuses: {}, renderUpdateCookieStatuses() {}, loadStatus: async () => {},
  };
  vm.runInNewContext(script.slice(script.indexOf('function renderAdminSettings('),
    script.indexOf('async function saveArchivarixAutoRetry(')), context);
  const type = value => { fields.proxyUrl.value = value; context.saveProxyAddressAfterTyping(); };
  const fire = () => { assert.equal(timers.size, 1); [...timers.values()][0](); timers.clear(); };
  context.renderAdminSettings(initial);
  type('socks');
  type('bad');
  assert.equal(requests.length, 0);
  context.renderAdminSettings(initial);
  assert.equal(fields.proxyUrl.value, 'bad');
  fire();
  assert.equal(requests.length, 0);
  assert.match(fields.proxyUrlError.textContent, /valid SOCKS5 proxy URL/);
  type('socks5://localhost:1081');
  fire();
  type('socks5://localhost:1082');
  requests[0].reject(new Error('stale'));
  await new Promise(setImmediate);
  assert.equal(fields.proxyUrlError.hidden, true);
  fire();
  requests[1].reject(new Error('Invalid proxy address'));
  await new Promise(setImmediate);
  assert.equal(fields.proxyUrlError.textContent, 'Invalid proxy address');
  assert.equal(fields.proxyUrl.value, 'socks5://localhost:1082');
  type('another draft');
  fields.useProxy.checked = false;
  context.changeProxyEnabled();
  assert.equal(fields.proxyAddress.hidden, true);
  assert.equal(timers.size, 0);
  assert.deepEqual({...requests[2].params}, {use_proxy: '0'});
  requests[2].resolve({settings: {...initial, useProxy: false}});
  await new Promise(setImmediate);
  assert.equal(fields.proxyUrl.value, initial.proxy);
});

test('admin log messages identify completed Archivarix requests', () => {
  const adminSource = source('admin.js');

  assert.match(adminSource, /\['found', 'not found', 'thumbnail'\]\.includes/);
  assert.match(adminSource, /return `Archivarix request: \$\{message\}`/);
});

test('admin log level selector uses cumulative verbosity with error as the default', () => {
  const adminSource = source('admin.js');
  const adminHtml = source('admin.html');

  assert.doesNotMatch(adminHtml, /All levels/);
  assert.match(adminHtml, /<option value="error" selected>Error<\/option>/);
  assert.match(adminSource, /logSeverityRanks = Object\.freeze\(\{ info: 0, warn: 1, error: 2, debug: 3 \}\)/);
  assert.match(adminSource, /return logRank <= selectedRank;/);
  assert.match(adminSource, /fields\.logLevelFilter\.value \|\| 'error'/);
});

test('admin renders generic placed plugin process inputs', () => {
  const adminSource = source('admin.js');
  const adminHtml = source('admin.html');

  assert.match(adminHtml, /id="videoPluginProcesses"/);
  assert.match(adminSource, /process\.adminActions \|\| \[\]/);
  assert.match(adminSource, /action\.placement === 'videos'/);
  assert.match(adminSource, /data-plugin-param=/);
  assert.match(adminSource, /params\[input\.dataset\.pluginParam\] = value/);
  assert.match(adminSource, /videoPluginProcesses\.addEventListener\('submit', enqueuePluginProcess\)/);
});

test('advanced admin renders a generic persisted plugin enabled slider', () => {
  const adminSource = source('admin.js');
  const adminHtml = source('admin.html');

  assert.match(adminHtml, /\.plugin-enabled-control/);
  assert.match(adminHtml, /<section id="pluginPanel" class="panel plugins-panel advanced-only">/);
  assert.match(adminHtml, /<div class="queue-title"><h2>Plugins<\/h2><\/div>/);
  assert.match(adminSource, /function pluginEnabledControlHtml\(plugin\)/);
  assert.match(adminSource, /<span>Enabled<\/span>/);
  assert.match(adminSource, /class="plugin-enabled-toggle" type="checkbox"/);
  assert.match(adminSource, /\$\{plugin\.enabled \? 'checked' : ''\}/);
  assert.match(adminSource, /\/api\/admin\/plugins\/\$\{encodeURIComponent\(pluginId\)\}\/enabled/);
  assert.match(adminSource, /pluginWorkstreams\.addEventListener\('change', savePluginEnabled\)/);
  assert.match(adminSource, /<div class="plugin-workstream-header">/);
  assert.match(adminSource, /fields\.pluginPanel\.classList\.toggle\('advanced-only', !hasBasicPlugin\)/);
});

test('advanced admin renders generic plugin metrics', () => {
  const adminSource = source('admin.js');
  const adminHtml = source('admin.html');

  assert.match(adminHtml, /\.plugin-metrics/);
  assert.match(adminSource, /function formatByteCount\(value\)/);
  assert.match(adminSource, /function pluginAdminMetricsHtml\(plugin\)/);
  assert.match(adminSource, /plugin\.adminMetrics \|\| \[\]/);
  assert.match(adminSource, /data-plugin-metric=/);
  assert.match(adminSource, /\$\{pluginAdminMetricsHtml\(plugin\)\}/);
});

test('history views render shared day dividers', () => {
  const indexSource = source('index.js');
  const indexHtml = source('index.html');

  assert.match(indexSource, /function historyDayLabel\(video\)/);
  assert.match(indexSource, /const options = \{ weekday: 'short' \}/);
  assert.match(indexSource, /return `\$\{weekday\}, \$\{dateLabel\}`/);
  assert.match(indexSource, /function historyRowsWithDayDividers\(rows, options = \{\}\)/);
  assert.equal((indexSource.match(/historyRowsWithDayDividers\(rows/g) || []).length, 2);
  assert.match(indexSource, /async function renderHistoryResults\(options\)[\s\S]{0,1600}historyRowsWithDayDividers\(rows/);
  assert.match(indexSource, /async function renderHistoryView\(generation\)[\s\S]{0,500}renderHistoryResults\(\{/);
  assert.match(indexSource, /const layoutContext = 'channel-history'[\s\S]{0,500}renderHistoryResults\(\{/);
  assert.match(indexSource, /divider\.dataset\.historyDate = date/);
  assert.match(indexSource, /for \(const value of \[row\?\.watched_at, row\?\.watch_date\]\)/);
  assert.match(indexSource, /const watchDate = historyRowDateKey\(video\)/);
  assert.match(indexSource, /const target = divider instanceof HTMLElement \? divider : row/);
  assert.match(indexHtml, /\.history-day-divider/);
});

test('history day keys use the configured display timezone', () => {
  const time = timezoneHelpers('America/Los_Angeles');

  assert.equal(time.dateKey('2026-08-01T06:59:45.594617Z'), '2026-07-31');
  assert.equal(time.dateKey('2026-08-01'), '2026-08-01');
});

test('history heatmaps honor the configured week start and label the top row', () => {
  const indexSource = source('index.js');
  const indexHtml = source('index.html');
  const adminSource = source('admin.js');
  const adminHtml = source('admin.html');

  assert.match(indexSource, /const historyWeekStart = pageConfig\.weekStart === 'monday' \? 'monday' : 'sunday'/);
  assert.match(indexSource, /const daysSinceWeekStart = \(start\.getDay\(\) - historyWeekStartDay \+ 7\) % 7/);
  assert.match(indexSource, /weekStartLabel\.textContent = historyWeekStart === 'monday' \? 'Mon' : 'Sun'/);
  assert.match(indexHtml, /\.history-heatmap-week-start/);
  assert.match(adminHtml, /<legend>Week start<\/legend>/);
  assert.match(adminHtml, /name="weekStart" value="sunday" checked/);
  assert.match(adminHtml, /name="weekStart" value="monday"/);
  assert.match(adminSource, /saveAdminSetting\('week_start', \{ week_start: radio\.value \}\)/);
});

test('zero-count filters use the config-backed shared visibility path', () => {
  const indexSource = source('index.js');
  const adminSource = source('admin.js');
  const adminHtml = source('admin.html');

  assert.match(indexSource, /const hideEmptyFilters = pageConfig\.hideEmptyFilters !== false/);
  assert.match(indexSource, /function visibleMetaFilterDefinitions\(visibility, counts, definitions\)/);
  assert.match(indexSource, /!hideEmptyFilters \|\| counts == null \|\| metaFilterCount\(counts, key\) !== 0/);
  assert.match(adminHtml, /id="hideEmptyFilters" type="checkbox" checked>Hide empty filters/);
  assert.match(
    adminSource,
    /fields\.hideEmptyFilters\.addEventListener\('change',[\s\S]{0,180}saveAdminSetting\('hide_empty_filters', \{ hide_empty_filters:/,
  );
});

test('Archivarix automatic retry is an immediate config-backed advanced switch', () => {
  const adminSource = source('admin.js');
  const adminHtml = source('admin.html');

  assert.match(adminHtml, /id="archivarixAutoRetry"[^>]*checked/);
  assert.match(adminHtml, /Auto Retry Archivarix/);
  assert.match(adminSource, /AdminTransport\.postJson\('\/api\/admin\/archivarix-auto-retry'/);
  assert.match(
    adminSource,
    /fields\.archivarixAutoRetry\.addEventListener\('change',[\s\S]{0,200}saveArchivarixAutoRetry\(\)/,
  );
});

test('queue maintenance controls keep rebuild advanced and rely on automatic status polling', () => {
  const adminSource = source('admin.js');
  const adminHtml = source('admin.html');

  assert.match(
    adminHtml,
    /id="startWorkerQueue"[\s\S]{0,160}id="stopWorkerQueue"[\s\S]{0,160}id="rebuildWorkerQueue"/,
  );
  assert.match(
    adminHtml,
    /id="rebuildWorkerQueue" class="advanced-only"[^>]*>Rebuild automatic queue<\/button>/,
  );
  assert.doesNotMatch(adminHtml, /id="refresh"/);
  assert.doesNotMatch(adminSource, /getElementById\('refresh'\)/);
  assert.match(adminSource, /setInterval\(\(\) => \{[\s\S]{0,100}loadStatus\(\)/);
  assert.match(adminSource, /preserving manual requests/);
});

test('search filter bootstrap defers leaves until facet counts arrive', () => {
  const indexSource = source('index.js');

  assert.match(indexSource, /const countsReady = !countsAreExact \|\| counts != null/);
  assert.match(indexSource, /\$\{childDefinitions\.length \? metaFilterChildrenHtml\(\{/);
  assert.match(indexSource, /\$\{expanded && \(childDefinitions\.length \|\| optionsHtml\) \? '' : 'hidden'\}/);
  assert.match(indexSource, /const countsPending = metaCounts === null \|\| metaCounts === undefined/);
  assert.match(indexSource, /syncMetaFilterGroup\(`search-\$\{key\}`, countsPending\)/);
  assert.match(indexSource, /syncSearchKindFilter\(kind, true, countsPending\)/);
  assert.match(indexSource, /'search-clipOwnership': searchMetaVisibility\.clipOwnership/);
});

test('admin parameter posts use the shared transport with caller-owned effects', () => {
  const adminSource = source('admin.js');

  assert.match(adminSource, /const AdminTransport = window\.YTLibraryAdminTransport;/);
  assert.doesNotMatch(adminSource, /async function requestJson\(/);
  assert.match(
    adminSource,
    /async function post\(path, params = \{\}\)[\s\S]{0,420}AdminTransport\.postJson\(path, params\)[\s\S]{0,100}scheduleActionPolls\(\)[\s\S]{0,160}loadRuntimeStatus\(\{ force: true \}\)/,
  );
  assert.match(
    adminSource,
    /async function stopWorkersNow\(\)[\s\S]{0,400}AdminTransport\.postJson\('\/api\/admin\/queue\/stop'\)[\s\S]{0,100}scheduleActionPolls\(\)/,
  );
  assert.match(adminSource, /AdminTransport\.postJson\('\/api\/admin\/service\/restart'\)/);
  assert.equal((adminSource.match(/method: 'POST'/g) || []).length, 1);
});

test('service controller preserves restart intent and reports contention', () => {
  const serviceSource = fs.readFileSync(
    path.join(process.cwd(), 'scripts', 'service.ps1'),
    'utf8',
  );

  assert.match(serviceSource, /\/api\/admin\/runtime\/status/);
  assert.match(serviceSource, /if \(\$statusCode -ne 404\)/);
  assert.match(serviceSource, /one older service that predates the runtime endpoint/);
  assert.match(serviceSource, /\[int\]\$TimeoutSeconds = 90/);
  assert.match(serviceSource, /service-recovery\.json/);
  assert.match(serviceSource, /function New-RestartRecoveryState/);
  assert.match(serviceSource, /function Complete-Recovery/);
  assert.match(serviceSource, /"start"[\s\S]{0,1000}Complete-Recovery \$recoveryState/);
  assert.match(serviceSource, /function Get-PersistentQueueCount/);
  assert.match(serviceSource, /QueueResumePending = \$recoveryExpectedQueue/);
  assert.match(serviceSource, /Service-operation contention:/);
  assert.match(serviceSource, /ContendedOperationStage/);
  assert.match(serviceSource, /ContendedControllerPid/);
  assert.match(serviceSource, /Global\\YTLibraryServiceControl-/);
  assert.match(serviceSource, /function Get-WindowsServiceRecord/);
  assert.match(serviceSource, /function Get-ProcessChildOfAncestor/);
  assert.match(serviceSource, /function Restart-WindowsServiceChild/);
  assert.match(serviceSource, /\/api\/admin\/service\/restart/);
  assert.match(serviceSource, /\$activeServiceMode -eq "windows-service"[\s\S]{0,500}Restart-WindowsServiceChild/);
  assert.match(serviceSource, /WindowsServiceInstalled/);
  assert.match(serviceSource, /service-queue-intent\.json/);
  assert.match(serviceSource, /Prepare-ServiceRunLogs/);

  const installerSource = fs.readFileSync(
    path.join(process.cwd(), 'scripts', 'windows-service.ps1'),
    'utf8',
  );
  assert.match(installerSource, /Get-Credential/);
  assert.match(installerSource, /SeServiceLogonRight/);
  assert.match(installerSource, /-StartupType AutomaticDelayedStart/);
  assert.match(installerSource, /Configure-ServiceRecovery/);
  assert.doesNotMatch(installerSource, /password=/i);
});

test('history heatmaps track the first fully visible card', () => {
  const indexSource = source('index.js');
  const indexHtml = source('index.html');

  assert.match(indexSource, /function firstVisibleHistoryCardDate\(\)[\s\S]*?const wholeCardTolerance = 1[\s\S]*?bounds\.top >= viewport\.top - wholeCardTolerance[\s\S]*?bounds\.bottom <= viewport\.bottom \+ wholeCardTolerance/);
  assert.match(indexSource, /function setHistoryHeatmapCurrentDate\(heatmap, date\)[\s\S]*?cell\.setAttribute\('aria-current', 'date'\)/);
  assert.match(indexSource, /function updateHistoryHeatmapCurrentDay\(\)[\s\S]*?syncHistoryHeatmapToVisibleDate\(heatmap, date, targetOffset\)/);
  assert.match(indexSource, /function syncHistoryHeatmapToVisibleDate\(heatmap, date, targetOffset\)[\s\S]*?fetchHistoryActivity\(channelId, targetOffset\)[\s\S]*?heatmap\.replaceWith\(replacement\)/);
  assert.match(indexSource, /grid\.replaceChildren\(\.\.\.historyBatch\.elements\);\s*scheduleHistoryHeatmapCurrentDay\(\)/);
  assert.match(indexSource, /resultsScroll\?\.addEventListener\('scroll', scheduleHistoryHeatmapCurrentDay/);
  assert.match(indexSource, /window\.addEventListener\('scroll', scheduleHistoryHeatmapCurrentDay/);
  assert.match(indexHtml, /button\.history-heatmap-day\[aria-current="date"\]/);
});

test('adjacent history month labels keep enough horizontal separation', () => {
  const indexSource = source('index.js');
  const helperSource = namedFunctionSource(indexSource, 'historyMonthLabelColumn');
  const context = { positions: [] };

  vm.runInNewContext(
    `${helperSource}\npositions = [\n`
      + '  historyMonthLabelColumn(1, 0),\n'
      + '  historyMonthLabelColumn(2, 1),\n'
      + '  historyMonthLabelColumn(6, 3),\n'
      + '];',
    context,
    { filename: 'history-month-label-column.js' },
  );

  assert.deepEqual([...context.positions], [1, 3, 6]);
});

test('history year navigation keeps the selected month and day', () => {
  const indexSource = source('index.js');

  assert.match(
    indexSource,
    /function displayedHistoryAnchorDate\(\)[\s\S]{0,420}history-heatmap-day\[aria-current="date"\]\[data-history-date\][\s\S]{0,220}selectedDay\.dataset\.historyDate/,
  );
  assert.match(
    indexSource,
    /function displayedHistoryAnchorDate\(\)[\s\S]{0,650}firstVisibleHistoryCardDate\(\)[\s\S]{0,180}historyNavigationDate/,
  );
  assert.match(
    indexSource,
    /async function shiftHistoryActivityYear\(delta\)[\s\S]{0,700}const currentAnchorDate = displayedHistoryAnchorDate\(\)[\s\S]{0,800}shiftedHistoryDateKey\(currentAnchorDate, delta\)/,
  );
});

test('history heatmap data changes share one rollback-safe transition path', () => {
  const indexSource = source('index.js');
  const workflowSource = source('history-workflow.js');

  assert.equal(
    (indexSource.match(/runHistoryHeatmapTransition\(/g) || []).length,
    4,
  );
  assert.match(
    indexSource,
    /function historyTransitionState\(\)[\s\S]{0,400}navigationDate: historyNavigationDate/,
  );
  assert.match(
    indexSource,
    /function restoreHistoryTransitionState\(snapshot\)[\s\S]{0,300}historyNavigationDate = snapshot\.navigationDate/,
  );
  assert.match(workflowSource, /if \(!isCurrent\(\) \|\| !heatmap\.isConnected\) \{\s*restore\(\)/);
  assert.match(workflowSource, /catch \(error\) \{\s*restore\(\)/);
  assert.doesNotMatch(indexSource, /heatmap\.setAttribute\('aria-busy', 'true'\)/);
});

test('histogram navigation uses a restorable date URL', () => {
  const indexSource = source('index.js');

  assert.match(indexSource, /params\.set\('date', historyNavigationDate\)/);
  assert.match(indexSource, /async function fetchHistoryLocation\(channelId = ''\)/);
  assert.match(indexSource, /day => day\.watch_date === historyNavigationDate/);
  assert.match(indexSource, /const direction = target\.dataset\.page[\s\S]{0,200}historyNavigationDate = '';/);
});

test('numbered browser pages navigate across scroll boundaries', () => {
  const indexSource = source('index.js');

  assert.match(indexSource, /let renderedPageInfo = \{ page: 1, pageCount: 1, total: 0 \}/);
  assert.match(indexSource, /function navigateAcrossPageBoundary\(direction\)/);
  assert.match(indexSource, /pendingPageBoundaryLanding = direction > 0 \? 'top' : 'bottom'/);
  assert.match(indexSource, /window\.addEventListener\('wheel', handlePageBoundaryWheel, \{ passive: false \}\)/);
  assert.match(indexSource, /window\.addEventListener\('touchend', handlePageBoundaryTouchEnd, \{ passive: true \}\)/);
});

test('numbered browser pages cache and prefetch adjacent payloads', () => {
  const indexSource = source('index.js');

  assert.match(indexSource, /function cachedRequest\(cache, key, load, maxEntries\)/);
  assert.match(indexSource, /function scheduleAdjacentPagePrefetch\(pageInfo, fetchPage, additionalRequests = \[\]\)/);
  assert.match(indexSource, /const pages = \[page \+ 1, page - 1\]/);
  assert.match(indexSource, /Promise\.all\(\[[\s\S]*runRequests\(additionalRequests\)[\s\S]*runRequests\(pageRequests\)/);
  assert.match(indexSource, /window\.setTimeout\(\(\) => void run\(\), 150\)/);
  assert.match(indexSource, /async function fetchHistoryPage\(channelId = '', page = currentPage\)/);
  assert.match(indexSource, /function historyYearPagePrefetches\(channelId, rows\)/);
  assert.match(indexSource, /const shifts = historyActivityYearOffset > 0 \? \[1, -1\] : \[1\]/);
  assert.match(indexSource, /async function fetchOmniSearch\(query, page = currentPage\)/);
  assert.match(indexSource, /fetchVideoCollection\(\{[\s\S]*page = currentPage,/);
});

test('search filters share deferred category dimming until refreshed results render', () => {
  const indexSource = source('index.js');
  const syncStart = indexSource.indexOf('function syncSearchUrlAndRender(');
  const syncEnd = indexSource.indexOf('\nfunction selectionFromLocation(', syncStart);
  const syncSource = indexSource.slice(syncStart, syncEnd);

  assert.match(indexSource, /function setSearchKindFilter\(kind, checked\)/);
  assert.match(indexSource, /function renderedSearchKindSelectionState\(kind\)/);
  assert.match(indexSource, /function syncSearchKindFilter\(kind, applyDisabledStyles = true, assumeAllChecked = false\)/);
  assert.match(indexSource, /if \(applyDisabledStyles\) \{[\s\S]{0,300}row\.classList\.toggle\('dimmed'/);
  assert.match(indexSource, /function refreshSearchAfterFilterChange\(groupName, activatedFromSelection\)/);
  assert.match(indexSource, /refreshSearchAfterFilterChange[\s\S]{0,200}syncSearchKindFilter\(searchKindForFacet\(groupName\), false\)/);
  assert.match(indexSource, /const selectSearchKind = searchKindSelectionState[\s\S]{0,100}!searchKindSelectionState\.allSelected[\s\S]{0,100}setSearchKindFilter\(searchKindFilter, selectSearchKind\)/);
  assert.match(indexSource, /setSearchKindFilter\(searchKindFilter, selectSearchKind\)[\s\S]{0,800}refreshSearchAfterFilterChange\(searchKindFilter, activatedFromSelection\)/);
  assert.match(indexSource, /setMetaFilterBranch\(treeGroupName, filterName, target\.checked\)[\s\S]{0,400}syncMetaFilterGroup\(treeGroupName\);[\s\S]{0,180}refreshSearchAfterFilterChange\(groupName, activatedFromSelection\)/);
  assert.match(indexSource, /function renderSearchMetaFilters[\s\S]*?for \(const kind of \[[\s\S]*?syncSearchKindFilter\(kind, true, countsPending\)/);
  assert.match(syncSource, /syncSidebarSelection\(\)/);
  assert.doesNotMatch(syncSource, /renderGroups\(\)/);
});

test('single-facet result kinds use the same parent state calculation', () => {
  const indexSource = source('index.js');
  const start = indexSource.indexOf('function syncSearchKindFilter(');
  const end = indexSource.indexOf('\nfunction searchKindForFacet(', start);
  const functionSource = indexSource.slice(start, end);

  assert.match(indexSource, /function renderedSearchKindSelectionState\(kind\)[\s\S]*?const facetSelections = facetKeys\.map/);
  assert.match(indexSource, /function renderedSearchKindSelectionState\(kind\)[\s\S]*?inputs\.every\(input => input\.closest\('\.meta-filter-nested-content'\)\)/);
  assert.match(functionSource, /parent\.checked = selectionState\.enabled/);
  assert.match(functionSource, /parent\.indeterminate = selectionState\.enabled && !selectionState\.allSelected/);
  assert.doesNotMatch(functionSource, /facetKeys\.length > 1/);
  assert.doesNotMatch(functionSource, /key !== 'broadcastStatus'/);
  assert.doesNotMatch(functionSource, /data-meta-child-filter="search-\$\{kind\}"/);
  assert.match(
    indexSource,
    /for \(const kind of \[[\s\S]{0,100}'videos',[\s\S]{0,40}'clips',[\s\S]{0,40}'playlists',[\s\S]{0,40}'channels'/,
  );
});

test('video and clip categories restore plugin-provided facets', () => {
  const indexSource = source('index.js');

  assert.match(indexSource, /function enableDefaultSearchKind\(kind\)[\s\S]*kind === 'videos'[\s\S]*browserVideoFilterPlugins\(\)[\s\S]*kind === 'clips'[\s\S]*browserClipFilterPlugins\(\)/);
  assert.match(indexSource, /const state = kind === 'videos'[\s\S]*browserVideoFacetState\(filterPlugin\)[\s\S]*browserClipFacetState\(filterPlugin\)/);
  assert.match(indexSource, /const defaults = kind === 'videos'[\s\S]*defaultBrowserVideoFacetVisibility\(filterPlugin\)[\s\S]*defaultBrowserClipFacetVisibility\(filterPlugin\)/);
});

test('search URLs omit state already implied by their scoped route', () => {
  const indexSource = source('index.js');

  assert.match(indexSource, /function searchMetaPresetBaseline\(groupName, preset = activeSearchPreset\)/);
  assert.match(indexSource, /function metaFilterSelectionMatches\(visibility, baseline, excludedKeys = \[\]\)/);
  assert.match(indexSource, /const baseline = searchMetaPresetBaseline\(groupName\);[\s\S]{0,120}metaFilterSelectionMatches\(visibility, baseline, optInKeys\)/);
  assert.match(indexSource, /function browserVideoFacetPresetBaseline\(plugin, preset = activeSearchPreset\)/);
  assert.match(indexSource, /state\.present !== baseline\.present/);
  assert.match(indexSource, /state\.absent !== baseline\.absent/);
  assert.match(indexSource, /const enableDetectedCategories = \([\s\S]{0,180}Object\.values\(searchMetaVisibility\.uploaderCategory\)\.some\(Boolean\)/);
  assert.match(indexSource, /searchMetaVisibility\.uploaderCategory\[key\] = enableDetectedCategories/);
});

test('channel group navigation is recursive and uses the generic search contract', () => {
  const indexSource = source('index.js');
  const indexHtml = source('index.html');

  assert.match(indexSource, /let channelMemberships = new Map\(\);/);
  assert.match(indexSource, /for \(const item of data\.channelMemberships \|\| \[\]\)/);
  assert.match(indexSource, /'channel-group': \{ kind: 'channels', sort: 'title' \}/);
  assert.match(indexSource, /channel_group_key: searchChannelGroupKey/);
  assert.match(indexSource, /function appendGroupTree\([\s\S]*appendGroupTree\(/);
  assert.match(indexSource, /appendGroupTree\([\s\S]*'channel-group'[\s\S]*channelMemberships[\s\S]*channelChildren/);
  assert.match(indexSource, /while \(pending\.length\)[\s\S]*identifiers\.add\(identifier\)/);
  assert.match(indexHtml, /--group-depth/);
});

test('navigation group branches collapse with persisted disclosure state', () => {
  const indexSource = source('index.js');
  const indexHtml = source('index.html');

  assert.match(indexSource, /const navigationGroupTreeCollapsed = new Set\(/);
  assert.match(indexSource, /toggle\.dataset\.groupTreeToggle = nodeId/);
  assert.match(indexSource, /aria-controls/);
  assert.match(indexSource, /childContainer\.hidden = !expanded/);
  assert.match(indexSource, /for \(const control of associatedControls\)[\s\S]{0,120}control\.setAttribute\('aria-expanded'/);
  assert.match(indexSource, /function toggleNavigationGroupTreeNode\(/);
  assert.match(indexSource, /\/api\/settings\/navigation-group-tree/);
  assert.match(indexSource, /navigationGroupTreeSaveChain\.catch\(\(\) => \{\}\)\.then\(save\)/);
  assert.match(indexHtml, /\.group-tree-children\[hidden\] \{ display: none; \}/);
  assert.match(indexHtml, /\.search-tree-toggle\[aria-expanded="true"\] svg/);
});

test('plugin navigation groups render beneath count-free persisted parents', () => {
  const indexSource = source('index.js');
  const indexHtml = source('index.html');

  assert.match(indexSource, /function appendNavigationGroupTrees\(/);
  assert.match(indexSource, /String\(group\.source_plugin_id \|\| ''\)\.trim\(\)/);
  assert.match(indexSource, /function appendPluginGroupTree\(/);
  assert.match(indexSource, /`plugin-root:\$\{pluginId\}`/);
  assert.match(indexSource, /replace\(\/\^YT\\s\+\/i, ''\)/);
  assert.match(indexSource, /const labelNode = document\.createElement\('button'\)/);
  assert.match(indexSource, /labelNode\.className = 'group group-tree-label'/);
  assert.match(indexSource, /labelNode\.dataset\.groupTreeLabel = nodeId/);
  assert.match(indexSource, /labelNode\.textContent = label/);
  assert.match(indexSource, /labelNode\.setAttribute\('aria-controls', childContainer\.id\)/);
  assert.match(indexSource, /labelNode\.addEventListener\('click',[\s\S]{0,180}toggleNavigationGroupTreeNode\(/);
  assert.match(indexSource, /appendNavigationGroupTrees\([\s\S]*'playlist-group'/);
  assert.match(indexSource, /appendNavigationGroupTrees\([\s\S]*'channel-group'/);
  assert.match(indexHtml, /\.group-tree-label \{ cursor: pointer; font-weight: 600; \}/);
});

test('search filter tree folds facets and persists disclosure state', () => {
  const indexHtml = source('index.html');
  const indexSource = source('index.js');

  assert.match(indexHtml, /grid-template-columns: fit-content\(var\(--sidebar-max-width\)\) minmax\(0, 1fr\)/);
  assert.match(indexHtml, /\.search-for-filters \{ --search-tree-row-gap: 0;/);
  assert.match(indexHtml, /\.search-filter-slot \{ display: grid; gap: var\(--search-tree-row-gap\);/);
  assert.match(indexHtml, /\.search-meta-kind, \.search-meta-facet \{[\s\S]*?row-gap: var\(--search-tree-row-gap\);/);
  assert.match(indexHtml, /\.search-meta-kind-children, \.search-meta-facet-children \{[\s\S]*?gap: var\(--search-tree-row-gap\);/);
  assert.match(indexHtml, /\.search-meta-controls \{ display: grid; gap: var\(--search-tree-row-gap\); \}/);
  assert.match(indexHtml, /\.meta-filter-nested-option \{[^}]*gap: var\(--search-tree-row-gap\);/);
  assert.match(indexHtml, /\.search-tree-toggle[\s\S]*transition: transform 160ms ease/);
  assert.match(indexHtml, /\.search-tree-toggle\[aria-expanded="true"\][\s\S]*rotate\(90deg\)/);
  assert.match(indexHtml, /\.meta-filter input \{ accent-color: var\(--accent\); margin: 0; \}/);
  assert.match(indexHtml, /\.search-meta-facet-children \{[\s\S]*grid-template-columns: 14px minmax\(0, 1fr\)/);
  assert.match(indexHtml, /\.search-meta-facet > \.meta-filter \{ margin-left: 0; \}/);
  assert.match(indexHtml, /\.filter-parent-checkbox > input:indeterminate \+ \.filter-parent-checkbox-indicator \{ display: inline-flex; \}/);
  assert.match(indexHtml, /\.filter-parent-checkbox-indicator svg \{[^}]*stroke-width: 2\.5;/);
  assert.match(indexSource, /function parentFilterCheckboxHtml[\s\S]*M2\.75 6\.5h7\.5M6\.5 2\.75v7\.5/);
  assert.match(indexSource, /defaultSearchFilterTreeExpanded = \[[\s\S]*'kind:videos'[\s\S]*'kind:playlists'[\s\S]*'kind:channels'/);
  assert.match(indexSource, /data-search-tree-toggle="\$\{escapeHtml\(nodeId\)\}"/);
  assert.match(indexSource, /class="search-meta-facet-children"[\s\S]*\$\{expanded && \(childDefinitions\.length \|\| optionsHtml\) \? '' : 'hidden'\}[\s\S]*class="search-tree-toggle-spacer"[\s\S]*class="search-meta-controls"/);
  assert.match(indexSource, /\/api\/settings\/search-filter-tree/);
});

test('uploader category facet requires detected categories', () => {
  const indexSource = source('index.js');

  assert.match(indexSource, /function uploaderCategoryMetaFilterDefinitions\(counts\)[\s\S]*?if \(!categories\.length\) return \[\]/);
  assert.match(indexSource, /\.\.\.\(uploaderCategoryDefinitions\.length \? \[[\s\S]*?allLabel: 'Uploader category'/);
});

test('video type facet precedes availability in search and playlist requests', () => {
  const indexSource = source('index.js');
  const typeFacet = indexSource.indexOf("key: 'videoType'");
  const availabilityFacet = indexSource.indexOf("key: 'videos'", typeFacet);

  assert.ok(typeFacet >= 0);
  assert.ok(availabilityFacet > typeFacet);
  assert.match(indexSource, /videoType: \{ video: true, short: true, livestream: true, movie: true, unknown: true \}/);
  assert.match(indexSource, /broadcastStatus: \{ live: true, ended: true, upcoming: true, unknown: true \}/);
  assert.match(indexSource, /video_type: metaFilterParamValue\(searchMetaVisibility\.videoType\)/);
  assert.match(indexSource, /video_broadcast_status: metaFilterParamValue\(searchMetaVisibility\.broadcastStatus\)/);
  assert.match(indexSource, /params\.set\('video_type', metaFilterParamValue\(videoTypes\)\)/);
  assert.match(indexSource, /params\.set\('broadcast_status', metaFilterParamValue\(broadcastStatuses\)\)/);
});

test('filter tree recursively renders broadcast status under livestreams', () => {
  const indexSource = source('index.js');
  const indexHtml = source('index.html');

  assert.match(indexSource, /key: 'livestream',[\s\S]{0,180}childFacetKey: 'broadcastStatus'/);
  assert.match(indexSource, /function metaFilterChildrenHtml\(\{[\s\S]{0,240}childFacets = \{\}[\s\S]{0,120}treePath = \[\]/);
  assert.match(indexSource, /const childFacet = childFacets\[childFacetKey\]/);
  assert.match(indexSource, /const childHtml = metaFilterChildrenHtml\(\{[\s\S]{0,180}childFacets,[\s\S]{0,120}treePath: \[\.\.\.branchPath, key\]/);
  assert.match(indexSource, /const nodeId = searchFilterTreeNodeId\('facet', \.\.\.branchPath, key\)/);
  assert.match(indexSource, /const childDimmed = dimmed \|\| !visibility\[key\]/);
  assert.doesNotMatch(indexSource, /inheritSelection/);
  assert.match(indexSource, /disabled,[\s\S]{0,60}dimmed: childDimmed/);
  assert.match(indexSource, /data-meta-tree-group="\$\{escapeHtml\(groupName\)\}" data-meta-tree-key="\$\{escapeHtml\(key\)\}"/);
  assert.match(indexSource, /const videoTypeChildFacets = \{[\s\S]*?broadcastStatus: \{[\s\S]*?groupName: 'search-broadcastStatus'[\s\S]*?counts: broadcastStatusCounts/);
  assert.doesNotMatch(indexSource, /enabled: Boolean\(searchMetaVisibility\.videoType\.livestream\)/);
  assert.match(indexSource, /facetHtml\(\{ key: 'videoType',[\s\S]{0,300}childFacets: videoTypeChildFacets/);
  assert.doesNotMatch(indexSource, /allLabel: 'Broadcast status'/);
  assert.doesNotMatch(indexSource, /nestedHtml/);
  assert.doesNotMatch(indexSource, /nestedNodeId/);
  assert.doesNotMatch(indexSource, /syncNestedBroadcastStatusFacet/);
  assert.match(indexSource, /searchFilterTreeToggleHtml\(nodeId, label\)/);
  assert.match(indexSource, /nestedExpanded \? '' : 'hidden'/);
  assert.match(indexSource, /function registerMetaFilterTreeGroup\(\{[\s\S]*?childGroups\.set\(definition\.key, childFacet\.groupName\)[\s\S]*?registerMetaFilterTreeGroup\(childFacet, nextAncestors, \{/);
  assert.match(indexSource, /function setMetaFilterGroupState\(groupName, checked, visited = new Set\(\)\)[\s\S]*?setMetaFilterGroupState\(childGroupName, checked, visited\)/);
  assert.match(indexSource, /function enableMetaFilterAncestors\(groupName, visited = new Set\(\)\)[\s\S]*?parentGroup\[parent\.filterName\] = true[\s\S]*?enableMetaFilterAncestors\(parent\.groupName, visited\)/);
  assert.match(indexSource, /function setMetaFilterBranch\(groupName, filterName, checked\)[\s\S]*?setMetaFilterGroup\(childGroupName, checked\)/);
  assert.match(indexSource, /setMetaFilterBranch\(treeGroupName, filterName, target\.checked\)/);
  assert.match(indexHtml, /\.meta-filter-nested-option > \.search-tree-toggle \{[^}]*left: -18px;/);
  assert.match(indexHtml, /\.meta-filter-nested-content \{ display: grid; gap: var\(--search-tree-row-gap\); margin-left: 18px; \}/);
  assert.match(indexHtml, /\.meta-filter-nested-content\[hidden\] \{ display: none; \}/);
});

test('desktop sidebar grows with filter content within responsive bounds', () => {
  const indexHtml = source('index.html');

  assert.match(indexHtml, /--sidebar-min-width: 340px/);
  assert.match(indexHtml, /--sidebar-max-width: min\(440px, 42vw\)/);
  assert.match(indexHtml, /grid-template-columns: fit-content\(var\(--sidebar-max-width\)\) minmax\(0, 1fr\)/);
  assert.match(indexHtml, /aside \{[\s\S]{0,180}width: max-content;[\s\S]{0,120}min-width: var\(--sidebar-min-width\);[\s\S]{0,120}max-width: var\(--sidebar-max-width\)/);
  assert.match(indexHtml, /@media \(max-width: 760px\)[\s\S]*?aside \{ width: auto; min-width: 0; max-width: none;/);
});

test('video cards decorate Shorts, Live, and Movies while filters also decorate Videos', () => {
  const indexSource = source('index.js');
  const videoCardSource = source('video-card.js');
  const indexHtml = source('index.html');
  const typeDecoratorSource = namedFunctionSource(indexSource, 'videoTypeDecoratorHtml');

  assert.match(typeDecoratorSource, /videoType === 'video'/);
  assert.match(typeDecoratorSource, /if \(isVideoRecord\) return '';/);
  assert.match(typeDecoratorSource, /class="video-type-icon youtube-video-icon"/);
  assert.match(typeDecoratorSource, /fill="#FF0000"/);
  assert.match(typeDecoratorSource, /videoType === 'short'/);
  assert.match(typeDecoratorSource, /class="video-type-icon shorts-icon"/);
  assert.match(typeDecoratorSource, /fill="#f03"/);
  assert.match(typeDecoratorSource, /videoType === 'livestream'/);
  assert.match(typeDecoratorSource, /!isVideoRecord \|\| broadcastStatus === 'live' \? liveNowBroadcastIconHtml\(\) : liveBroadcastIconHtml\(\)/);
  assert.match(
    namedFunctionSource(indexSource, 'liveBroadcastIconHtml'),
    /class="video-type-icon live-icon"/,
  );
  assert.match(
    namedFunctionSource(indexSource, 'liveNowBroadcastIconHtml'),
    /class="video-type-icon live-now-icon"[\s\S]*?viewBox="0 0 12 12"[\s\S]*?M2\.111 2\.111/,
  );
  assert.match(indexHtml, /\.live-now-icon \{[\s\S]*?padding: 2px;[\s\S]*?background: #f03;[\s\S]*?fill: #fff;/);
  assert.match(typeDecoratorSource, /broadcastStatusLabel\(video\)/);
  assert.match(namedFunctionSource(indexSource, 'broadcastStatusLabel'), /status === 'live'\) return 'Live now'/);
  assert.match(namedFunctionSource(indexSource, 'broadcastStatusLabel'), /status === 'ended'\) return 'Streamed live'/);
  assert.match(namedFunctionSource(indexSource, 'broadcastStatusLabel'), /status === 'upcoming'\) return 'Upcoming live'/);
  assert.match(typeDecoratorSource, /videoType === 'movie'/);
  assert.match(typeDecoratorSource, /class="video-type-icon movie-icon"/);
  assert.match(typeDecoratorSource, /isVideoRecord \? '<span class="video-type-label">Movie<\/span>' : ''/);
  assert.match(typeDecoratorSource, /return '';/);
  assert.match(
    videoCardSource,
    /function availabilityRowHtml[\s\S]{0,180}options\.typeDecoratorHtml/,
  );
  assert.match(
    namedFunctionSource(indexSource, 'videoDetailCardFor'),
    /\.\.\.videoDecoratorOptions\(video\)/,
  );
  assert.match(
    namedFunctionSource(indexSource, 'videoDecoratorOptions'),
    /typeDecoratorHtml: videoTypeDecoratorHtml\(video\)/,
  );
  assert.match(
    namedFunctionSource(indexSource, 'playlistVideoCardFor'),
    /movieMetadataHtml: movieMetadataHtml\(video\)/,
  );
  assert.match(videoCardSource, /\$\{options\.movieMetadataHtml \|\| ''\}/);
  assert.match(indexHtml, /\.video-type-decorator, \.ai-disclosure-decorator, \.auto-dubbed-decorator \{[\s\S]{0,220}font-size: 13px;[\s\S]{0,100}font-weight: 400;/);
  assert.match(indexHtml, /\.video-type-icon \{[\s\S]{0,180}width: 16px;[\s\S]{0,100}fill: currentColor;/);
  assert.match(indexHtml, /\.youtube-video-icon \{[\s\S]{0,100}width: 19px;[\s\S]{0,80}height: 13px;[\s\S]{0,80}flex-basis: 19px;/);
});

test('browser plugin host exposes feature-gated JSON mutations', () => {
  const indexSource = source('index.js');
  const registrationStart = indexSource.indexOf('window.YTLibraryBrowserPlugins');
  const registrationEnd = indexSource.indexOf('function browserPluginStatus');
  const registration = indexSource.slice(registrationStart, registrationEnd);
  const hostSource = namedFunctionSource(indexSource, 'browserPluginHost');

  assert.match(registration, /pluginJsonMutations: 1/);
  assert.match(hostSource, /postJson: async \(path, body = \{\}, params = \{\}\)/);
  assert.match(hostSource, /method: 'POST'/);
  assert.match(hostSource, /'Content-Type': 'application\/json'/);
  assert.match(hostSource, /body: JSON\.stringify\(body\)/);
});

test('video cards render observed feature metadata outside compact layouts', () => {
  const indexSource = source('index.js');
  const videoCardSource = source('video-card.js');
  const indexHtml = source('index.html');
  const featureSource = namedFunctionSource(indexSource, 'videoFeatureMetadataHtml');

  assert.match(featureSource, /height >= 4320/);
  assert.match(featureSource, /height >= 2160/);
  assert.match(featureSource, /height >= 720/);
  assert.match(featureSource, /spatialFormat === '360'/);
  assert.match(featureSource, /spatialFormat === 'vr180'/);
  assert.match(featureSource, /stereoLayout === 'left_right'/);
  assert.match(featureSource, /dynamicRange === 'hdr'/);
  assert.match(featureSource, /includes\('creative commons'\)/);
  assert.match(featureSource, /Location:/);
  assert.match(videoCardSource, /decoratorClass: 'video-availability-row',[\s\S]{0,150}primaryTailHtml: options\.featureMetadataHtml/);
  assert.match(indexHtml, /\.search-grid\.layout-compact \.video-feature-metadata,/);
  assert.match(
    indexHtml,
    /\.video-feature-metadata \.badge,[\s\S]{0,100}\.video-feature-metadata \.video-location \{ color: var\(--accent\); \}/,
  );
});

test('video type filters reuse the card decorators', () => {
  const indexSource = source('index.js');
  const definitionsStart = indexSource.indexOf('const videoTypeMetaFilterDefinitions');
  const definitionsEnd = indexSource.indexOf('function visibleVideoMetaFilterDefinitions');
  assert.notEqual(definitionsStart, -1);
  assert.notEqual(definitionsEnd, -1);
  const definitions = indexSource.slice(definitionsStart, definitionsEnd);
  const typeDecoratorSource = namedFunctionSource(indexSource, 'videoTypeDecoratorHtml');

  assert.match(definitions, /key: 'video'[\s\S]{0,100}decoratorHtml: videoTypeDecoratorHtml\('video'\)/);
  assert.match(definitions, /key: 'short'[\s\S]{0,100}decoratorHtml: videoTypeDecoratorHtml\('short'\)/);
  assert.match(definitions, /key: 'livestream'[\s\S]{0,100}decoratorHtml: videoTypeDecoratorHtml\('livestream'\)/);
  assert.match(definitions, /key: 'live'[\s\S]{0,100}decoratorHtml: liveNowBroadcastIconHtml\(\)/);
  assert.match(definitions, /key: 'ended'[\s\S]{0,100}decoratorHtml: liveBroadcastIconHtml\(\)/);
  assert.match(definitions, /key: 'movie'[\s\S]{0,100}decoratorHtml: videoTypeDecoratorHtml\('movie'\)/);
  assert.match(typeDecoratorSource, /const isVideoRecord = typeof video !== 'string'/);
  assert.match(typeDecoratorSource, /!isVideoRecord \|\| broadcastStatus === 'live'/);
});

test('AI disclosure is a core video decorator and recursive search facet', () => {
  const indexSource = source('index.js');
  const videoCardSource = source('video-card.js');
  const indexHtml = source('index.html');
  const decoratorSource = namedFunctionSource(indexSource, 'aiDisclosureDecoratorHtml');

  assert.match(indexSource, /aiDisclosure: \{ made_with_ai: true, no_disclosure: true, unknown: true \}/);
  assert.match(indexSource, /key: 'aiDisclosure'[\s\S]{0,220}allLabel: 'AI disclosure'/);
  assert.match(indexSource, /video_ai_disclosure: metaFilterParamValue\(searchMetaVisibility\.aiDisclosure\)/);
  assert.match(indexSource, /params\.set\('ai_disclosure', metaFilterParamValue\(aiDisclosures\)\)/);
  assert.match(decoratorSource, /Number\(video\?\.ai_disclosure\) !== 1/);
  assert.match(decoratorSource, /Made with AI/);
  assert.match(indexHtml, /\.video-type-decorator, \.ai-disclosure-decorator, \.auto-dubbed-decorator \{[\s\S]{0,260}font-size: 13px;[\s\S]{0,100}font-weight: 400;/);
  assert.match(indexHtml, /\.ai-disclosure-decorator, \.auto-dubbed-decorator \{ color: var\(--muted\); \}/);
  assert.match(videoCardSource, /options\.typeDecoratorHtml[\s\S]{0,100}options\.aiDisclosureDecoratorHtml/);
  assert.match(
    namedFunctionSource(indexSource, 'videoDecoratorOptions'),
    /typeDecoratorHtml: videoTypeDecoratorHtml\(video\)[\s\S]{0,100}aiDisclosureDecoratorHtml\(video\)/,
  );
});

test('auto-dubbed decorator requires an observed positive', () => {
  const context = {};
  vm.runInNewContext(namedFunctionSource(source('index.js'), 'autoDubbedDecoratorHtml'), context);
  for (const auto_dubbed of [undefined, null, 0, false]) {
    assert.equal(context.autoDubbedDecoratorHtml({ auto_dubbed }), '');
  }
  assert.match(context.autoDubbedDecoratorHtml({ auto_dubbed: 1 }), /Auto-dubbed/);
  assert.match(context.autoDubbedDecoratorHtml({ auto_dubbed: true }), /Auto-dubbed/);
});

test('sidebar mounts omni and scoped facets under their category navigation', () => {
  const indexSource = source('index.js');
  const indexHtml = source('index.html');

  assert.match(indexHtml, /id="search-for-filters" class="search-for-filters"/);
  assert.match(indexSource, /const searchFilterTree = document\.getElementById\('search-for-filters'\)/);
  assert.match(indexSource, /const searchFilterRegion = groupsEl\.parentElement/);
  assert.match(indexSource, /function appendSearchFilterCategory[\s\S]*if \(contextKind === kind\) \{[\s\S]*container\.appendChild\(searchFilterSlot\(kind\)\)/);
  assert.doesNotMatch(indexSource, /function searchFilterMount/);
  assert.match(indexSource, /section\.appendChild\(presetLink\(kind, label, count\)\)/);
  assert.match(indexSource, /appendSearchFilterCategory\(section, kind, label, count\)/);
  assert.match(indexSource, /appendPluginSearchFilters\(sectionForPlugin\)/);
  assert.doesNotMatch(indexSource, /appendPluginSearchFilters\(searchFilterTree\)/);
  assert.match(indexSource, /data-search-filter-slot/);
  assert.doesNotMatch(indexHtml, />Search for</);
  assert.doesNotMatch(indexSource, /presetLink\('(playlisted|liked|subscribed|terminated)'/);
  assert.doesNotMatch(indexSource, /activeSearchPreset === '(playlisted|liked|subscribed|terminated)'/);
  assert.doesNotMatch(indexSource, /browserSearchPresets/);
  assert.doesNotMatch(indexSource, /all-playlists/);
  assert.match(indexSource, /const invalidPreset = Boolean\([\s\S]{0,220}!requestedDefinition/);
  assert.match(indexSource, /if \(pathname === '\/' \|\| invalidPreset\) updateSearchUrl\(true\)/);
});

test('home plugin search forwards independent filters and returns stable facet counts', async () => {
  const indexSource = source('index.js');
  const start = indexSource.indexOf('async function fetchBrowserPluginSearches(');
  const end = indexSource.indexOf('async function prepareBrowserSearchResultPresentations(', start);
  const filters = {reaction_liked: false};
  const requests = [];
  const music = {id: 'music', search: {fetchEmptyQuery: true, fetch: async options => {
    requests.push(options);
    return {total: 2, results: [{id: 'listen'}], filterCounts: {reaction_liked: 3, reaction_none: 2}};
  }}};
  const context = {browserResultSearchPlugins: () => [music], searchKindEnabled: () => true,
    browserVideoFacetResultPlugins: () => [], browserSearchFieldDefinition: () => null,
    browserPluginHost: () => ({}), browserPluginSearchFilters: () => filters,
    searchResultsSort: 'oldest'};
  vm.runInNewContext(indexSource.slice(start, end), context);
  const payload = await context.fetchBrowserPluginSearches('', 5, 1);
  assert.deepEqual({...requests[0].filters}, filters);
  assert.notEqual(requests[0].filters, filters);
  assert.equal(requests[0].sort, 'oldest');
  assert.equal(requests[0].offset, 1);
  assert.equal(payload.filterCounts.music.reaction_liked, 3);
  assert.equal(payload.counts.music, 2);
  assert.equal(payload.results[0].pluginId, 'music');
  context.searchKindEnabled = () => false;
  assert.equal((await context.fetchBrowserPluginSearches('', 5, 0)).total, 0);
  assert.equal(requests.length, 1);
  assert.match(indexSource, /browserSearchFilterOptionsHtml\(plugin, pluginFilterCounts\[plugin.id\]\)/);
});

test('search and playlist video sorts include both title directions', () => {
  const indexSource = source('index.js');

  assert.match(indexSource, /const searchSortOptions = new Set\(\[[\s\S]{0,180}'title_desc'/);
  assert.match(indexSource, /function searchResultsSortHtml\([^)]*\)[\s\S]{0,320}\['title', 'Title A-Z'\][\s\S]{0,80}\['title_desc', 'Title Z-A'\]/);
  assert.match(indexSource, /function videoSortHtml\(value, scope\)[\s\S]{0,260}\['title', 'Title A-Z'\][\s\S]{0,80}\['title_desc', 'Title Z-A'\]/);
  assert.doesNotMatch(indexSource, /browserPluginForcesRelevance|forceRelevance \?/);
});

test('history heatmap always returns to the canonical current-day view', () => {
  const indexSource = source('index.js');

  assert.match(indexSource, /current\.dataset\.historyCurrent = ''/);
  assert.match(indexSource, /current\.title = 'Today'/);
  assert.match(indexSource, /current\.setAttribute\('aria-label', 'Today'\)/);
  assert.match(indexSource, /current\.innerHTML = historyHeatmapNavigationIcon/);
  assert.match(indexSource, /async function jumpToCurrentHistoryActivity\(\)/);
  assert.match(
    indexSource,
    /async function jumpToCurrentHistoryActivity\(\)[\s\S]{0,220}const alreadyOnFirstPage = currentPage === 1;[\s\S]{0,180}historyActivityYearOffset = 0;[\s\S]{0,120}currentPage = 1;[\s\S]{0,120}pendingHistoryDate = '';[\s\S]{0,120}historyNavigationDate = '';/,
  );
  assert.match(
    indexSource,
    /const commitFirstPageLocation = \(\) => \{[\s\S]{0,120}updateCurrentUrl\(true\);[\s\S]{0,120}updateDocumentTitle\(\{ page: 1 \}\);[\s\S]{0,120}scrollResultsToTop\(\);/,
  );
  assert.match(indexSource, /if \(alreadyOnFirstPage\)[\s\S]{0,100}commitFirstPageLocation\(\);[\s\S]{0,160}return;[\s\S]{0,120}updateCurrentUrl\(false\)/);
  assert.match(indexSource, /alreadyOnFirstPage && historyActivityYearOffset > 0[\s\S]{0,520}fetchHistoryActivity\(channelId, 0\)/);
  assert.doesNotMatch(indexSource, /current\.disabled = historyActivityYearOffset === 0 && currentPage === 1/);
  assert.doesNotMatch(indexSource, /button\.dataset\.historyCurrent !== undefined/);
  assert.match(indexSource, /function restoreHistoryNavigationButtons\(container\)/);
});

test('channel URLs default to History and preserve explicit tabs, dates, and pages', () => {
  const indexSource = source('index.js');
  const context = {
    URL, URLSearchParams, window: { location: { origin: 'http://localhost' } },
    selected: '__channel__:example', currentPage: 1, historyNavigationDate: '',
    activeBrowserCollection: () => null,
    browserChannelVideoTab: key => key === 'plugin-example',
    searchUrl: () => '/search?q=example&view=videos',
  };
  const state = indexSource.slice(indexSource.indexOf('const defaultChannelDetailTab'), indexSource.indexOf('let channelDetailSearchActive'));
  vm.runInNewContext(state + '\nlet channelDetailSearchActive = false;', context);
  for (const name of ['historyDateParam', 'historyDateNavigationIsActive', 'paginationParams', 'channelDetailTabFromParams', 'channelDetailParams', 'activeCardLayoutContext']) {
    vm.runInNewContext(namedFunctionSource(indexSource, name), context);
  }
  const select = query => {
    context.params = new URLSearchParams(query);
    return vm.runInNewContext('channelDetailTab = channelDetailTabFromParams(params)', context);
  };
  assert.equal(vm.runInNewContext('channelDetailTab', context), 'history');
  for (const query of ['', 'tab=history', 'tab=unknown']) assert.equal(select(query), 'history');
  assert.equal(context.channelDetailParams().toString(), '');
  context.currentPage = 2;
  assert.equal(context.channelDetailParams().toString(), 'page=2');
  context.historyNavigationDate = '2026-11-01';
  assert.equal(select('date=2026-11-01'), 'history');
  assert.equal(context.channelDetailParams().toString(), 'date=2026-11-01');
  context.historyNavigationDate = '';
  context.currentPage = 1;
  for (const tab of ['playlisted-videos', 'playlists', 'plugin-example']) {
    assert.equal(select('tab=' + tab), tab);
    assert.equal(context.channelDetailParams().toString(), 'tab=' + tab);
  }
  vm.runInNewContext('channelDetailSearchActive = true', context);
  select('tab=playlists');
  assert.equal(context.channelDetailParams().toString(), 'q=example&tab=playlists');
  select('');
  assert.equal(context.channelDetailParams().toString(), 'q=example');
  assert.equal(context.activeCardLayoutContext(), 'channel-playlisted-videos');
  assert.equal(context.historyDateNavigationIsActive(), false);
});

test('channel tabs use independent persisted card layouts', () => {
  const indexSource = source('index.js');

  assert.match(
    indexSource,
    /'channel-playlisted-videos': cardLayouts\.has\(pageConfig\.channelPlaylistedVideoCardLayout\)[\s\S]{0,120}: 'grid'/,
  );
  assert.match(
    indexSource,
    /'channel-playlists': cardLayouts\.has\(pageConfig\.channelPlaylistCardLayout\)[\s\S]{0,120}: 'grid'/,
  );
  assert.match(
    indexSource,
    /'channel-history': cardLayouts\.has\(pageConfig\.channelHistoryCardLayout\)[\s\S]{0,120}: 'detailed'/,
  );
  assert.match(
    indexSource,
    /const layoutContext = 'channel-history'[\s\S]{0,500}renderHistoryResults\(\{[\s\S]{0,700}cardLayoutHtml\(cardLayoutFor\(layoutContext\), layoutContext\)[\s\S]{0,300}layoutContext/,
  );
  assert.match(
    indexSource,
    /const layoutContext = 'channel-playlists'[\s\S]{0,500}cardLayoutHtml\(cardLayoutFor\(layoutContext\), layoutContext\)[\s\S]{0,500}rows\.map\(playlist => cardFor\(playlist/,
  );
  assert.match(
    indexSource,
    /const layoutContext = 'channel-playlisted-videos'[\s\S]{0,500}cardLayoutHtml\(cardLayoutFor\(layoutContext\), layoutContext\)[\s\S]{0,500}rows\.map\(playlistVideoCardFor\)/,
  );
  assert.doesNotMatch(
    indexSource,
    /grid\.className = channelDetailTab === 'history'/,
  );
});

test('channel tabs distinguish playlisted videos from owned playlists', () => {
  const indexSource = source('index.js');

  assert.match(namedFunctionSource(indexSource, 'channelTabsFor'), /\['history', 'History', historyCount\],\s*\['playlisted-videos', 'Playlisted videos', playlistedVideoCount\],\s*\['playlists', 'Playlists', playlistCount\],\s*\.\.\.pluginTabs/);
  assert.match(indexSource, /fetchChannelPlaylists\(channelReference\)/);
  assert.match(indexSource, /No playlists match this channel\./);
});

test('channel detail paints before inactive tab counts are hydrated', () => {
  const indexSource = source('index.js');
  const renderStart = indexSource.indexOf('async function renderCurrentView()');
  const channelStart = indexSource.indexOf(
    "if (selected.startsWith('__channel__:')) {",
    renderStart,
  );
  const searchStart = indexSource.indexOf("if (selected === '__search__')", channelStart);
  const channelSource = indexSource.slice(channelStart, searchStart);
  const initialChrome = channelSource.indexOf('viewContext.replaceChildren(...channelChrome)');
  const activeHistory = channelSource.indexOf("if (channelDetailTab === 'history')");
  const lazyCounts = channelSource.lastIndexOf('hydrateChannelTabCounts({');

  assert.match(
    channelSource,
    /channel = await fetchViewData\([\s\S]{0,100}`\/api\/channels\/\$\{encodeChannelReference\(channelReference\)\}`/,
  );
  assert.doesNotMatch(
    channelSource.slice(0, channelSource.indexOf('const channelId =')),
    /\/videos\?limit=1|\/playlists\?limit=1|browserChannelVideoTabCounts/,
  );
  assert.ok(initialChrome >= 0 && initialChrome < activeHistory);
  assert.ok(lazyCounts > activeHistory);
  assert.match(channelSource, /storeChannelTabCount\(channelId, 'history', total\)/);
  assert.match(channelSource, /storeChannelTabCount\(channelId, 'playlists', payload\.total\)/);
  assert.match(channelSource, /'playlisted-videos',[\s\S]{0,80}payload\.total/);
});

test('channel tab transitions preserve only the current channel chrome', () => {
  const indexSource = source('index.js');

  assert.match(
    indexSource,
    /const selectedChannelReference = selected\.startsWith\('__channel__:'\)[\s\S]{0,320}renderedChannelCard\?\.dataset\.channelReference === selectedChannelReference/,
  );
  assert.match(
    indexSource,
    /if \(!preserveHistoryChrome && !preserveChannelChrome\) \{[\s\S]{0,120}viewContext\.replaceChildren\(\)/,
  );
  assert.match(
    indexSource,
    /const channelCard = channelDetailCardFor\(channel\);\s+channelCard\.dataset\.channelReference = channelReference/,
  );
});

test('card layout controls place compact beside grid', () => {
  const indexSource = source('index.js');
  const grid = indexSource.indexOf("['grid', 'Grid']");
  const compact = indexSource.indexOf("['compact', 'Compact list']");
  const detailed = indexSource.indexOf("['detailed', 'Detailed list']");

  assert.ok(grid >= 0);
  assert.ok(compact > grid);
  assert.ok(detailed > compact);
});

test('theme selection normalizes, persists, and publishes changes', () => {
  const stored = new Map([['yt-library-theme', 'light']]);
  const events = [];
  const context = {
    CustomEvent: class CustomEvent {
      constructor(type, options) {
        this.type = type;
        this.detail = options.detail;
      }
    },
    document: { documentElement: { dataset: {} } },
    window: {
      dispatchEvent: event => events.push(event),
      localStorage: {
        getItem: key => stored.get(key) || '',
        setItem: (key, value) => stored.set(key, value),
      },
    },
  };

  vm.runInNewContext(source('theme.js'), context, { filename: 'theme.js' });

  assert.equal(context.document.documentElement.dataset.theme, 'light');
  assert.equal(context.window.YTLibraryTheme.set('unsupported'), 'dark');
  assert.equal(stored.get('yt-library-theme'), 'dark');
  assert.equal(events.at(-1).type, 'ytlibrarythemechange');
  assert.equal(events.at(-1).detail.theme, 'dark');
});

test('video-card helpers escape markup and clamp watch progress', () => {
  const context = { document: {}, window: {} };
  vm.runInNewContext(source('video-card.js'), context, {
    filename: 'video-card.js',
  });
  const helpers = context.window.YTLibraryVideoCard;

  assert.equal(helpers.escapeHtml('<a href="x">&</a>'), '&lt;a href=&quot;x&quot;&gt;&amp;&lt;/a&gt;');
  assert.equal(
    helpers.searchHighlight.textHtml('Reflecting & reflecting <b>', 'reflecting'),
    '<mark class="search-highlight">Reflecting</mark> &amp; <mark class="search-highlight">reflecting</mark> &lt;b&gt;',
  );
  assert.equal(
    helpers.searchHighlight.snippetHtml('before <mark>hit & <b></mark> <script>'),
    'before <mark class="search-highlight">hit &amp; &lt;b&gt;</mark> &lt;script&gt;',
  );
  assert.equal(
    helpers.searchHighlight.excerptHtml(
      'Discard these opening words because the reflecting match is later than the card can show safely.',
      'reflecting',
      { before: 12, after: 20 },
    ),
    '…the <mark class="search-highlight">reflecting</mark> match is later…',
  );
  assert.equal(
    helpers.searchHighlight.excerptHtml('No match & <b>', 'reflecting'),
    'No match &amp; &lt;b&gt;',
  );
  assert.equal(helpers.watchProgressPercent({ watch_progress_percent: 0.4 }), 1);
  assert.equal(helpers.watchProgressPercent({ watch_progress_percent: 104 }), 100);
  assert.equal(helpers.watchProgressPercent({ watch_progress_percent: 'bad' }), 0);
  assert.match(helpers.watchedLineHtml({ watch_count: 1 }, {action: 'Played', noun: 'play', plural: 'plays'}), /Played.*1 play/);
  assert.equal(
    helpers.watchedLineHtml({ watch_progress_percent: 25, watch_count: 2 }),
    '<div class="watched-line has-progress"><span class="watched-progress">Watched 25%</span><span class="watched-count"> · 2 watches</span></div>',
  );
  assert.equal(
    helpers.watchedLineHtml({ watch_count: 1 }),
    '<div class="watched-line"><span class="watched-count">Watched · 1 watch</span></div>',
  );
  assert.equal(
    helpers.watchedLineHtml({watch_progress_percent: 25, watch_count: 2}, {}, 'Last watched Nov 22'),
    '<div class="watched-line has-progress"><span class="watched-date">Last watched Nov 22</span><span class="watched-progress"> · 25%</span><span class="watched-count"> · 2 watches</span></div>',
  );
  assert.equal(
    helpers.watchedLineHtml({watch_count: 1}, {noun: 'play'}, 'Last listened Nov 22'),
    '<div class="watched-line"><span class="watched-date">Last listened Nov 22</span><span class="watched-count"> · 1 play</span></div>',
  );
  assert.equal(helpers.watchedLineHtml({}, {}, 'Watched Nov 22'), '<div class="watched-line"><span class="watched-date">Watched Nov 22</span></div>');
  assert.match(
    source('video-card.js'),
    /detailRowHtml\(options.durationDetails, 'details video-duration-details'\)/,
  );
  assert.doesNotMatch(
    source('index.html'),
    /\.layout-compact \.video-duration-details/,
  );
});


test('Search cards show Music for any listen and retain provider and explicit labels', () => {
  const context = {playlistVideoCardFor: (video, options) => options};
  vm.createContext(context);
  vm.runInContext(namedFunctionSource(source('index.js'), 'searchVideoCardFor'), context);
  assert.equal(context.searchVideoCardFor({history_provider: {label: 'Music'}}).resultKind, 'Music');
  assert.equal(context.searchVideoCardFor({}).resultKind, 'Video');
  assert.equal(context.searchVideoCardFor({history_provider: {label: 'Music'}}, {resultKind: 'Custom'}).resultKind, 'Custom');
  const track_activity = [{count: 0}, {count: 1}];
  for (const watch_count of [0, 1, 2, 136]) {
    assert.equal(context.searchVideoCardFor({watch_count, track_activity}).resultKind, 'Music');
  }
  assert.equal(context.searchVideoCardFor({watch_count: 2, track_activity: [{count: 0}]}).resultKind, 'Video');
  assert.equal(context.searchVideoCardFor({watch_count: 2, uploader_category: 'Music'}).resultKind, 'Video');
  assert.equal(context.searchVideoCardFor({history_provider: {label: 'Custom'}, track_activity}).resultKind, 'Custom');
  assert.equal(context.searchVideoCardFor({watch_count: 1, track_activity}, {resultKind: 'Comments'}).resultKind, 'Comments');
});

test('video metadata shows the published calendar date before the duration', () => {
  const cards = videoCardHelpers();
  const clock = timezoneHelpers('America/Los_Angeles');
  const context = {window: {YTLibraryTime: clock}, escapeHtml: cards.escapeHtml};
  for (const name of ['displayVideoDuration', 'videoDurationDetails', 'videoDurationHtml']) {
    vm.runInNewContext(namedFunctionSource(source('index.js'), name), context);
  }
  const duration = '<span class="video-duration">Duration 1:27:02</span>';
  const published = `<span class="video-published">Published ${clock.formatDate('2025-11-11')}</span>`;
  for (const metadata_upload_date of ['2025-11-11', '2025-11-12T00:30:00Z']) {
    assert.deepEqual(Array.from(context.videoDurationDetails({metadata_upload_date, metadata_duration: '1:27:02'})), [published, duration]);
  }
  assert.deepEqual(Array.from(context.videoDurationDetails({metadata_duration: '1:27:02'})), ['', duration]);
  for (const zero of ['0:00', '00:00', '0:00:00']) {
    assert.equal(context.displayVideoDuration({broadcast_status: 'live', duration_text: zero}), '');
  }
  assert.deepEqual(Array.from(context.videoDurationDetails({
    metadata_upload_date: '2025-11-11', metadata_duration: '0:00', broadcast_status: 'live',
  })), [published, '']);
  assert.equal(context.displayVideoDuration({broadcast_status: 'live', metadata_duration: '2:15'}), '2:15');
  assert.equal(context.displayVideoDuration({broadcast_status: 'ended', metadata_duration: '0:00'}), '0:00');
});

test('copying an entity ID supports HTTPS and the local HTTP app', async () => {
  const indexSource = source('index.js');
  const start = indexSource.indexOf('async function copyTextToClipboard(');
  const end = indexSource.indexOf("\ndocument.addEventListener('click',", start);
  const id = 'example123';
  const copied = [];
  const context = {navigator: {clipboard: {writeText: text => copied.push(text)}}};
  const copy = vm.runInNewContext(`${indexSource.slice(start, end)}\ncopyTextToClipboard`, context);
  assert.equal(await copy(id), true);
  assert.deepEqual(copied, [id]);

  const actions = [];
  const field = {select() { actions.push(this.value); }, remove() { actions.push('remove'); }};
  context.navigator = {};
  context.document = {
    activeElement: {focus() { actions.push('focus'); }},
    createElement(tag) { assert.equal(tag, 'textarea'); return field; },
    body: {append(element) { assert.equal(element, field); }},
    execCommand(command) { actions.push(command); return true; },
  };
  assert.equal(await copy(id), true);
  assert.deepEqual(actions, [id, 'copy', 'remove', 'focus']);
  context.navigator.clipboard = {writeText: async () => { throw new Error('Permission denied'); }};
  context.document.execCommand = () => false;
  assert.equal(await copy(id), false);
  assert.deepEqual(actions.slice(-3), [id, 'remove', 'focus']);
  const listener = indexSource.slice(end, indexSource.indexOf("\ndocument.addEventListener('input',", end));
  const copyCalls = [];
  vm.runInNewContext(listener, {
    document: {addEventListener(type, handle) {
      assert.equal(type, 'click');
      handle({target: {closest(selector) {
        assert.equal(selector, 'button[data-copy-entity-id]');
        return {dataset: {copyEntityId: 'UCsample'}};
      }}});
    }},
    copyTextToClipboard: value => copyCalls.push(value),
  });
  assert.deepEqual(copyCalls, ['UCsample']);
});

test('shared cards prefer cached thumbnails, use safe remote artwork, and preserve progress', () => {
  const element = tag => ({tagName: tag, children: [], style: {}, classList: {add() {}},
    append(...children) { this.children.push(...children); }});
  const context = {document: {createElement: element}, window: {}};
  vm.runInNewContext(source('video-card.js'), context);
  const create = context.window.YTLibraryVideoCard.create;
  const local = create({thumbnailPath: 'thumbs/local.jpg', thumbnailUrl: 'https://example.test/art.jpg', progressVideo: {watch_progress_percent: 50}});
  assert.equal(local.children[0].children[0].src, '/thumbs/local.jpg');
  assert.equal(local.children[0].children[1].style.width, '50%');
  const remote = create({thumbnailUrl: 'https://example.test/art.jpg'});
  assert.equal(remote.children[0].children[0].src, 'https://example.test/art.jpg');
  assert.equal(remote.children[0].children[0].referrerPolicy, 'no-referrer');
  assert.equal(remote.children[0].children[0].loading, 'lazy');
  for (const url of ['javascript:bad', 'http://example.test/art.jpg', '//example.test/art.jpg']) {
    assert.equal(create({thumbnailUrl: url}).children.length, 1);
  }
  const empty = create({thumbnailPlaceholder: true});
  assert.equal(empty.children[0].className, 'thumb-wrap');
  assert.equal(empty.children[0].children.length, 0);
});

test('shared video thumbnail opens local details even when the video title is blank', () => {
  const element = tag => ({tagName: tag, children: [], style: {},
    append(...children) { this.children.push(...children); },
    setAttribute(name, value) { this[name] = value; },
  });
  const {create} = videoCardHelpers({document: {createElement: element}});
  const options = {thumbnailPath: 'thumbs/local.jpg', localUrl: '/videos/example123'};
  const [thumb, body] = create(options).children;
  assert.equal(thumb.tagName, 'a');
  assert.equal(thumb.href, options.localUrl);
  assert.equal(thumb['aria-label'], 'Open video details');
  assert.equal(thumb.children[0].children[0].src, '/thumbs/local.jpg');
  assert.doesNotMatch(body.innerHTML, /class="playlist-title"/);

  const matchHref = `${options.localUrl}?match=example`;
  const [matchThumb] = create({...options, title: 'Example', thumbnailHref: matchHref}).children;
  assert.equal(matchThumb.href, matchHref);
  assert.equal(matchThumb['aria-label'], 'Open video details for Example');
});

test('Search and History share watch terminology without inferring Music from category', () => {
  const context = {latestWatchedAtLabel: () => 'today'};
  vm.createContext(context);
  vm.runInContext(namedFunctionSource(source('index.js'), 'videoWatchTerms') + '\n'
    + namedFunctionSource(source('index.js'), 'latestWatchDateLabel'), context);
  assert.equal(context.latestWatchDateLabel({provider_label: 'Music', provider_action: 'Listened'}), 'Last listened today');
  assert.equal(context.latestWatchDateLabel({uploader_category: 'Music'}), 'Last watched today');
  assert.equal(context.videoWatchTerms({provider_label: 'Other'}).action, 'Played');
  assert.match(namedFunctionSource(source('index.js'), 'playlistVideoCardFor'), /thumbnailUrl: video.provider_thumbnail_url/);
});

test('mixed playback lines show newer activity first and undated activity last', () => {
  const context = {
    window: {YTLibraryTime: timezoneHelpers('America/Los_Angeles')},
    latestWatchedAtLabel: video => video.latest_watch_at || '',
    watchedLineHtml: videoCardHelpers().watchedLineHtml,
  };
  const indexSource = source('index.js');
  vm.runInNewContext(
    ['videoWatchTerms', 'latestWatchDateLabel', 'playbackRowsHtml']
      .map(name => namedFunctionSource(indexSource, name)).join('\n'),
    context,
  );
  const labels = (watched, listened) => Array.from(context.playbackRowsHtml({
    latest_watch_at: watched, watch_count: 2, track_activity: [{latest_at: listened, count: 1}],
  }).matchAll(/2 watches|1 play/g), match => match[0]);
  assert.deepEqual(labels('2026-11-04T14:35:00Z', '2026-11-25T21:19:44Z'), ['1 play', '2 watches']);
  assert.deepEqual(labels('2026-11-25T21:19:44.000002Z', '2026-11-25T21:19:44.000001Z'), ['2 watches', '1 play']);
  assert.deepEqual(labels('2026-11-25', '2026-11-26T01:00:00Z'), ['2 watches', '1 play']);
  assert.deepEqual(labels('2026-11-25', '2026-11-26T10:00:00Z'), ['1 play', '2 watches']);
  assert.deepEqual(labels('2026-11-25', ''), ['2 watches', '1 play']);
  const track = (listened, watched) => context.playbackRowsHtml({
    provider_label: 'Music', provider_action: 'Listened', latest_watch_at: listened, watch_count: 1,
    watch_activity: watched && {latest_watch_at: watched, watch_progress_percent: 75, watch_count: 2},
  }, listened ? undefined : 'Last week');
  assert.match(track('2026-11-24', '2026-11-25'), /Last watched.*75%.*2 watches.*Last listened.*1 play/);
  assert.match(track('2026-11-25', '2026-11-24'), /Last listened.*1 play.*Last watched.*2 watches/);
  assert.match(track('', '2026-11-24'), /2 watches.*Last week.*1 play/);
  assert.doesNotMatch(track('2026-11-25', ''), /watched-date.*Last watched|watches/);
});

test('History labels provider listens and keeps undated feed groups explicit', () => {
  const indexSource = source('index.js');
  const context = {
    window: {YTLibraryTime: {format: value => `local:${value}`}},
    videoWatchTerms: () => ({action: 'Listened'}),
    escapeHtml: value => value,
    historyRowDateKey: () => '',
    localCollectionItemHref: (provider, id) => provider === 'music' ? `/music/${id}` : '',
    playlistVideoCardFor: (video, options) => ({
      classList: {add() {}, toggle() {}},
      options,
    }),
  };
  vm.createContext(context);
  vm.runInContext(namedFunctionSource(indexSource, 'historyWatchedAtLabel'), context);
  assert.equal(context.historyWatchedAtLabel({time_quality: 'exact', watched_at: '2026-11-22T00:00:00Z'}), 'local:2026-11-22T00:00:00Z');
  assert.equal(context.historyWatchedAtLabel({played_label: 'Last week'}), 'Last week');
  const card = namedFunctionSource(indexSource, 'historyRowCardFor');
  vm.runInContext(card, context);
  context.applyCardSearchHits = article => article;
  const item = {video_id: 'Easqg4SUl2Q', metadata_missing: true, plugin_id: 'music',
    provider_url: 'https://music.youtube.com/watch?v=Easqg4SUl2Q', provider_label: 'Music', played_label: 'Last week'};
  const music = context.historyRowCardFor(item).options;
  assert.equal(music.resultKind, 'Music');
  assert.equal(music.watchDateLabel, 'Listened Last week');
  assert.equal(music.titleHref, undefined);
  const otherProvider = context.historyRowCardFor({...item, plugin_id: 'other'}).options;
  assert.equal(otherProvider.titleHref, item.provider_url);
  assert.doesNotMatch(card, /createElement\('img'\)/);
  assert.match(indexSource, /appendPluginSearchWarnings\(meta, payload.pluginErrors/);
});
