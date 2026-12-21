(function browserStateModule(global) {
  'use strict';

  // Each consumer owns a slot. An abort is best effort: even a transport
  // that ignores it cannot publish or clear a replacement request.
  function requestSlot() {
    let current = null;
    function cancel() {
      const previous = current;
      current = null;
      previous?.controller.abort();
    }
    function run(load, apply, { force = false } = {}) {
      if (current && !force) return current.promise;
      if (force) cancel();
      const request = { controller: new AbortController() };
      current = request;
      request.promise = load(request.controller)
        .then(async value => {
          if (current !== request) return null;
          await apply(value);
          return value;
        })
        .catch(error => {
          if (current !== request || error?.name === 'AbortError') return null;
          throw error;
        })
        .finally(() => {
          if (current === request) current = null;
        });
      return request.promise;
    }
    return { cancel, run, get pending() { return current !== null; } };
  }

  function complete(payload) {
    return !payload.resultsIncomplete && !payload.pluginErrors?.length;
  }

  function requestCache(limit) {
    const entries = new Map();
    function store(key, data) {
      entries.delete(key);
      entries.set(key, { data });
      if (entries.size > limit) {
        for (const [id, entry] of entries) {
          if (entries.size <= limit) break;
          if (!entry.promise) entries.delete(id);
        }
      }
      return data;
    }
    function read(key, load) {
      const cached = entries.get(key);
      if (cached?.promise) return cached.promise;
      if (cached) return Promise.resolve(store(key, cached.data));
      const promise = Promise.resolve().then(load).then(payload => {
        if (entries.get(key)?.promise === promise) {
          entries.delete(key);
          if (complete(payload)) store(key, payload);
        }
        return payload;
      }).catch(error => {
        if (entries.get(key)?.promise === promise) entries.delete(key);
        throw error;
      });
      entries.set(key, { promise });
      return promise;
    }
    return {
      read, store,
      peek: key => entries.get(key)?.data ?? null,
      get size() { return entries.size; },
    };
  }

  function snapshot(cache, key, build) {
    if (!cache.has(key)) cache.set(key, build());
    return cache.get(key);
  }

  function copyGroups(groups) {
    return Object.fromEntries(Object.entries(groups || {}).map(([id, counts]) => [id, { ...counts }]));
  }

  // Native counts, video-provider counts and clip-provider counts have
  // different context keys. None should depend on a page remaining cached.
  function facetSnapshots() {
    const native = new Map();
    const videos = new Map();
    const clips = new Map();

    function common(payload, key) {
      return snapshot(native, key, () => ({
        videoTypeCounts: { ...payload.videoTypeCounts },
        broadcastStatusCounts: { ...payload.broadcastStatusCounts },
        aiDisclosureCounts: { ...payload.aiDisclosureCounts },
        completionCounts: { ...payload.completionCounts },
        reactionCounts: { ...payload.reactionCounts },
        uploaderCategoryCounts: { ...payload.uploaderCategoryCounts },
      }));
    }
    function videoCounts(payload, key) {
      return snapshot(videos, key, () => copyGroups(payload.metaCounts?.videoPlugins));
    }
    return {
      search(payload, key, videoKey, clipKey) {
        if (!complete(payload)) return payload;
        const stable = common(payload, key);
        stable.metaCounts ??= copyGroups(payload.metaCounts);
        stable.playlistMembershipCounts ??= { ...payload.playlistMembershipCounts };
        return {
          ...payload, ...stable,
          metaCounts: {
            ...stable.metaCounts,
            videoPlugins: videoCounts(payload, videoKey),
            clipPlugins: snapshot(clips, clipKey, () => copyGroups(payload.metaCounts?.clipPlugins)),
          },
        };
      },
      collection(payload, key, videoKey) {
        if (!complete(payload)) return payload;
        const stable = common(payload, key);
        stable.counts ??= { ...payload.counts };
        stable.noteCounts ??= { ...payload.noteCounts };
        return {
          ...payload, ...stable,
          metaCounts: { ...payload.metaCounts, videoPlugins: videoCounts(payload, videoKey) },
        };
      },
    };
  }

  function searchReads() {
    return { pages: requestCache(6), facets: facetSnapshots() };
  }

  function libraryReads() {
    return {
      views: requestCache(24),
      search: searchReads(),
      collection: facetSnapshots(),
      optionCounts: new Map(),
      historyPages: requestCache(6),
      activity: requestCache(4),
      channelCounts: requestCache(128),
    };
  }

  function tabSearch() {
    const key = `yt-library-retained-search-url:${YTLibraryClient.libraryId}`;
    let url = '/search';
    try {
      const saved = global.sessionStorage.getItem(key);
      if (saved?.startsWith('/search')) url = saved;
    } catch { /* Tab storage may be blocked. */ }
    return {
      get url() { return url; },
      remember(href) {
        if (!href.startsWith('/search')) return;
        url = href;
        try {
          global.sessionStorage.setItem(key, url);
        } catch { /* Keep the in-memory URL. */ }
      },
    };
  }

  function createBrowser() {
    const bootstrap = requestSlot();
    const search = tabSearch();
    let reads = libraryReads();
    let generation = 0;
    let prefetchTimer = null;

    function invalidateView() {
      generation += 1;
      global.clearTimeout(prefetchTimer);
      prefetchTimer = null;
      return generation;
    }

    function refresh() {
      invalidateView();
      reads = libraryReads();
    }

    function invalidateAnnotations() {
      reads = { ...reads, views: requestCache(24), search: searchReads(), collection: facetSnapshots() };
    }

    function invalidateSearch() {
      reads = { ...reads, search: searchReads() };
    }

    function prefetch({ page, pageCount }, fetchPage, additional, withLoading) {
      global.clearTimeout(prefetchTimer);
      const requests = [page + 1, page - 1]
        .filter(number => number >= 1 && number <= pageCount)
        .map(number => () => fetchPage(number));
      if (!requests.length && !additional.length) return;
      const owner = generation;
      const current = () => owner === generation;
      async function run(batch) {
        for (const request of batch) {
          if (!current()) return;
          try {
            await request(current);
          } catch { /* Speculation must not block the active page. */ }
        }
      }
      prefetchTimer = global.setTimeout(() => {
        prefetchTimer = null;
        void withLoading(() => Promise.all([run(additional), run(requests)]));
      }, 150);
    }

    return {
      bootstrap, search, refresh, invalidateAnnotations, invalidateSearch, invalidateView, prefetch,
      get reads() { return reads; },
      get generation() { return generation; },
    };
  }

  global.YTLibraryBrowserState = Object.freeze({ createBrowser, requestSlot });
})(window);
