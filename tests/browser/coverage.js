// Instrument complete served scripts. Select functions from Istanbul's maps,
// not source fragments; keep unrelated rendering out of the state-owner gate.
const assert = require('node:assert/strict');
const { Script } = require('node:vm');
const { createInstrumenter } = require('istanbul-lib-instrument');

const scopes = {
  '/library-client.js': [],
  '/browser-state.js': [],
  '/history-workflow.js': ['watchTotal'],
  '/admin-plugin-packages.js': ['render', 'change', 'syncToggles'],
  '/admin.js': [
    'loadLogPage', 'fetchStatusJson', 'loadRuntimeStatus', 'loadStatus', 'scheduleActionPolls',
    'adminEvents', 'connectAdminEventStreams', 'disconnectAdminEventStreams',
    'logMatchesSelection', 'addLogRows', 'applyLogs',
    'suspendAdminPage', 'resumeAdminPage',
  ],
  '/index.js': ['loadData', 'fetchViewData', 'scheduleAdjacentPagePrefetch',
    'pruneScopedSearchParams', 'searchKindFacetKeys', 'searchKindEnabled', 'renderedSearchKindSelectionState',
    'syncMetaFilterAncestors', 'syncMetaFilterGroup', 'restoreEmptySearchKindFacets',
    'clipViewsLabel', 'clipDurationLabel',
    'channelTabCountKey', 'cachedChannelTabCount', 'storeChannelTabCount',
    'fetchChannelPlaylistedVideos', 'fetchChannelPlaylists', 'fetchChannelTabCount',
    'fetchHistoryPage', 'hydrateChannelTabCounts'],
};
const instrument = createInstrumenter();
const hits = {};

function compile(src, code) {
  if (Object.hasOwn(scopes, src)) code = instrument.instrumentSync(code, src);
  return new Script(code, { filename: src });
}

function check() {
  const failures = [];
  for (const [src, functions] of Object.entries(scopes)) {
    const data = hits[src];
    assert.ok(data, 'Not executed: ' + src);
    const ranges = functions.map(name => {
      const fn = Object.values(data.fnMap).find(fn => fn.name === name);
      assert.ok(fn, 'Unknown scope: ' + src + ' ' + name);
      return fn.loc;
    });
    const includes = line => !ranges.length || ranges.some(range => line >= range.start.line && line <= range.end.line);
    for (const [kind, locations, counts] of [
      ['statements', data.statementMap, data.s], ['branches', data.branchMap, data.b],
    ]) {
      const lines = Object.entries(locations).flatMap(([id, entry]) => {
        const line = (entry.loc || entry).start.line;
        return includes(line) ? [].concat(counts[id]).map(count => ({ line, count })) : [];
      });
      assert.ok(lines.length, 'Empty scope: ' + src + ' ' + kind);
      const missed = lines.filter(hit => !hit.count).map(hit => hit.line);
      const percent = 100 * (lines.length - missed.length) / lines.length;
      console.log(src, kind, percent.toFixed(2) + '%', missed.length ? 'missed at ' + missed.join(', ') : '');
      if (percent < 95) failures.push(src + ' ' + kind);
    }
  }
  assert.deepEqual(failures, [], 'Browser state coverage below 95%: ' + failures.join(', '));
}

module.exports = { compile, hits, check };
