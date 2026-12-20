(function adminTransportModule(global) {
  'use strict';

  async function postJson(path, params = {}) {
    const query = new URLSearchParams(params).toString();
    const url = query ? `${path}?${query}` : path;
    return post(url);
  }

  function postBody(path, body) {
    return post(path, { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  }

  async function post(path, options) {
    const response = await YTLibraryClient.request(path, { method: 'POST', ...options });
    let payload = {};
    try {
      payload = await response.json();
    } catch (error) {
      // Restarting the service can leave a successful response without a JSON body.
    }
    if (!response.ok) {
      const providedMessage = payload && typeof payload.error === 'string'
        ? payload.error.trim()
        : '';
      const message = providedMessage || `Request failed: ${response.status}`;
      throw new Error(message);
    }
    return payload;
  }

  global.YTLibraryAdminTransport = Object.freeze({ postJson, postBody });
})(window);
