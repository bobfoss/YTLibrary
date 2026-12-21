(function libraryClient(global) {
  'use strict';

  const libraryId = global.YT_LIBRARY_CONFIG.libraryId;
  if (!libraryId) throw new Error('Missing library identity. Reload this page.');

  function localUrl(path) {
    const url = new URL(path, global.location.origin);
    if (url.origin !== global.location.origin) throw new TypeError('Expected a local library URL');
    return url;
  }

  function resource(path) {
    const url = localUrl(path);
    url.searchParams.set('_ytl', libraryId);
    return url.href;
  }

  function image(path) {
    return resource('/' + String(path).replace(/^\/+/, ''));
  }

  async function request(path, options = {}) {
    const headers = new Headers(options.headers);
    headers.set('X-YT-Library-Id', libraryId);
    const response = await global.fetch(localUrl(path).href, { ...options, headers, mode: 'same-origin' });
    if (response.status === 409 && response.headers.get('X-YT-Library-Changed') === '1') {
      const notice = document.getElementById('library-changed');
      if (notice.hidden) {
        notice.hidden = false;
        notice.textContent = 'The library changed. Reload the page before continuing.';
      }
      throw new Error('Request stopped before processing.');
    }
    return response;
  }

  global.YTLibraryClient = Object.freeze({ libraryId, request, resource, image });
})(window);
