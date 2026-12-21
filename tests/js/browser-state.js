const fs = require('node:fs');
const vm = require('node:vm');

const script = new vm.Script(fs.readFileSync('yt_library/templates/browser-state.js', 'utf8'));

module.exports = function browserState(window = {}) {
  script.runInNewContext({ window, AbortController, YTLibraryClient: { libraryId: 'amber' } });
  return window.YTLibraryBrowserState.createBrowser();
};
