(function () {
  function escapeHtml(value) {
    return String(value || '').replace(/[&<>"']/g, character => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[character]));
  }

  const searchHighlightMark = '<mark class="search-highlight">';

  function searchHighlightSegmentsHtml(segments) {
    return segments.map(({text, match}) => match
      ? `${searchHighlightMark}${escapeHtml(text)}</mark>` : escapeHtml(text)).join('');
  }

  function searchHighlightHitHtml(hit) {
    if (Array.isArray(hit?.segments)) return searchHighlightSegmentsHtml(hit.segments);
    if (typeof hit?.markedText === 'string') return searchHighlightDelimitedHtml(hit.markedText, /([\ufdd0\ufdd1])/u, '\ufdd0', '\ufdd1');
    return searchHighlightSnippetHtml(hit?.snippet);
  }

  function applySearchHighlight(node, hit, prefix = '') {
    node.innerHTML = escapeHtml(prefix) + searchHighlightHitHtml(hit);
  }

  function searchHighlightTextHtml(value, query) {
    const text = String(value || '');
    const term = String(query || '').trim();
    if (!term) return escapeHtml(text);
    const escapedTerm = term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const matches = text.matchAll(new RegExp(escapedTerm, 'giu'));
    const segments = [];
    let offset = 0;
    for (const match of matches) {
      const index = Number(match.index);
      segments.push({text: text.slice(offset, index)}, {text: match[0], match: true});
      offset = index + match[0].length;
    }
    segments.push({text: text.slice(offset)});
    return searchHighlightSegmentsHtml(segments);
  }

  function searchHighlightSnippetHtml(value) {
    return searchHighlightDelimitedHtml(value, /(<mark>|<\/mark>)/, '<mark>', '</mark>');
  }

  function searchHighlightDelimitedHtml(value, delimiters, start, end) {
    let match = false;
    const segments = [];
    for (const part of String(value || '').split(delimiters)) {
      if (part === start) match = true;
      else if (part === end) match = false;
      else if (part) segments.push({text: part, match});
    }
    return searchHighlightSegmentsHtml(segments);
  }

  function searchHighlightExcerptHtml(value, query, options = {}) {
    const text = String(value || '');
    const term = String(query || '').trim();
    if (!term) return escapeHtml(text);
    const escapedTerm = term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const match = new RegExp(escapedTerm, 'iu').exec(text);
    if (!match) return escapeHtml(text);
    const before = Number.isFinite(Number(options.before))
      ? Math.max(0, Math.floor(Number(options.before)))
      : 64;
    const after = Number.isFinite(Number(options.after))
      ? Math.max(0, Math.floor(Number(options.after)))
      : 140;
    let start = Math.max(0, match.index - before);
    let end = Math.min(text.length, match.index + match[0].length + after);
    if (start > 0) {
      const leadingFragment = /^\S+\s+/.exec(text.slice(start, match.index));
      if (leadingFragment) start += leadingFragment[0].length;
    }
    if (end < text.length) {
      const trailingFragment = /\s+\S*$/.exec(text.slice(match.index + match[0].length, end));
      if (trailingFragment) end -= trailingFragment[0].length;
    }
    const excerpt = `${start > 0 ? '…' : ''}${text.slice(start, end)}${end < text.length ? '…' : ''}`;
    return searchHighlightTextHtml(excerpt, term);
  }

  const searchHighlight = Object.freeze({
    apply: applySearchHighlight,
    excerptHtml: searchHighlightExcerptHtml,
    hitHtml: searchHighlightHitHtml,
    snippetHtml: searchHighlightSnippetHtml,
    textHtml: searchHighlightTextHtml,
  });

  function detailRowHtml(items, className = 'details') {
    const filtered = (items || []).filter(Boolean);
    return filtered.length ? `<div class="${className}">${filtered.join('')}</div>` : '';
  }

  function membersOnlyIconHtml() {
    return '<svg class="members-only-icon" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 12 12" width="12" height="12" focusable="false" aria-hidden="true"><path d="M6 .5a5.5 5.5 0 100 11 5.5 5.5 0 000-11Zm.27 2.045.906 1.837 2.027.295a.3.3 0 01.166.511l-1.467 1.43.346 2.019a.3.3 0 01-.435.316L6 8l-1.813.953a.3.3 0 01-.435-.316l.346-2.019-1.467-1.43a.3.3 0 01.166-.511l2.027-.295.907-1.837a.3.3 0 01.539 0Z"></path></svg>';
  }

  function badgeRowsHtml(badges) {
    return detailRowHtml(
      (badges || [])
        .filter(badge => badge && badge.label)
        .map(badge => {
          const rawLabel = String(badge.label || '').trim();
          const membersOnly = ['subscriber_only', 'members only'].includes(rawLabel.toLowerCase());
          const label = membersOnly ? 'Members only' : rawLabel;
          const title = badge.title ? ` title="${escapeHtml(badge.title)}"` : '';
          const className = membersOnly ? 'badge members-only-badge' : 'badge';
          const icon = membersOnly ? membersOnlyIconHtml() : '';
          return `<span class="${className}"${title}>${icon}${escapeHtml(label)}</span>`;
        }),
      'details badge-lines'
    );
  }

  function linkTargetAttributes(url) {
    const value = String(url || '');
    return value.startsWith('/') || value.startsWith('#')
      ? ''
      : ' target="_blank" rel="noreferrer"';
  }

  function creatorHtml(path, name, url) {
    if (!name) return '';
    const avatar = path ? `<img class="channel-avatar" src="${escapeHtml(YTLibraryClient.image(path))}" alt="">` : '';
    const content = `${avatar}<span class="creator-name">${escapeHtml(name)}</span>`;
    const attributes = linkTargetAttributes(url);
    return url
      ? `<a class="creator-link creator-chip" href="${escapeHtml(url)}"${attributes}>${content}</a>`
      : `<span class="creator-chip">${content}</span>`;
  }

  function watchProgressPercent(video) {
    const value = Number((video || {}).watch_progress_percent || 0);
    if (!Number.isFinite(value) || value <= 0) return 0;
    return Math.max(1, Math.min(100, Math.round(value)));
  }

  function thumbnailWithProgress(path, video, remoteUrl = '') {
    const wrap = document.createElement('div');
    wrap.className = 'thumb-wrap';
    const image = document.createElement('img');
    image.className = 'thumb';
    image.loading = 'lazy';
    image.alt = '';
    image.src = path ? YTLibraryClient.image(path) : remoteUrl;
    if (!path) image.referrerPolicy = 'no-referrer';
    wrap.append(image);
    const progress = watchProgressPercent(video);
    if (progress) {
      const bar = document.createElement('div');
      bar.className = 'watch-progress';
      bar.style.width = `${progress}%`;
      wrap.append(bar);
    }
    return wrap;
  }

  function watchedLineHtml(video, {action = 'Watched', noun = 'watch', plural = 'watches'} = {}, dateLabel = '') {
    const progress = watchProgressPercent(video);
    const count = Number((video || {}).watch_count || 0);
    const hasCount = Number.isFinite(count) && count > 0;
    if (!dateLabel && !progress && !hasCount) return '';
    const dateHtml = dateLabel ? `<span class="watched-date">${escapeHtml(dateLabel)}</span>` : '';
    const progressHtml = progress
      ? `<span class="watched-progress">${dateLabel ? ' · ' : escapeHtml(action) + ' '}${progress}%</span>`
      : '';
    const countHtml = hasCount
      ? `<span class="watched-count">${dateLabel || progress ? ' · ' : escapeHtml(action) + ' · '}${count} ${escapeHtml(count === 1 ? noun : plural)}</span>`
      : '';
    return `<div class="watched-line${progress ? ' has-progress' : ''}">${dateHtml}${progressHtml}${countHtml}</div>`;
  }

  function watchDates(video) {
    return (Array.isArray((video || {}).watch_dates) ? video.watch_dates : [])
      .map(value => String(value || '').slice(0, 10))
      .filter(value => /^\d{4}-\d{2}-\d{2}$/.test(value))
      .sort();
  }

  function watchSparklineHtml(video, options = {}) {
    const dates = watchDates(video);
    if (!dates.length) return '';
    const times = dates.map(date => Date.parse(`${date}T00:00:00Z`)).filter(Number.isFinite);
    if (!times.length) return '';
    const detail = Boolean(options.detail);
    const width = Number(options.width || (detail ? 260 : 86));
    const height = Number(options.height || (detail ? 18 : 14));
    const padding = Number(options.padding || (detail ? 8 : 5));
    const maxBuckets = Number(options.maxBuckets || (detail ? 36 : 18));
    const bucketScale = Number(options.bucketScale || (detail ? 2.2 : 1.4));
    const min = Math.min(...times);
    const max = Math.max(...times);
    const span = Math.max(1, max - min);
    const bucketCount = Math.min(maxBuckets, Math.max(1, Math.ceil(Math.sqrt(times.length) * bucketScale)));
    const buckets = new Map();
    for (const time of times) {
      const index = span === 1 ? 0 : Math.min(bucketCount - 1, Math.floor(((time - min) / span) * bucketCount));
      const bucket = buckets.get(index) || { count: 0, time };
      bucket.count += 1;
      bucket.time = Math.max(bucket.time, time);
      buckets.set(index, bucket);
    }
    const latestIndex = [...buckets.entries()].sort((left, right) => right[1].time - left[1].time)[0]?.[0];
    const maxCount = Math.max(...[...buckets.values()].map(bucket => bucket.count));
    const dots = [...buckets.entries()].sort((left, right) => left[0] - right[0]).map(([index, bucket]) => {
      const x = bucketCount === 1
        ? width - padding
        : padding + (index / (bucketCount - 1)) * (width - padding * 2);
      const radius = Math.min(
        detail ? 5.5 : 4.2,
        (detail ? 2.2 : 1.8) + Math.sqrt(bucket.count / maxCount) * (detail ? 3.3 : 2.4)
      );
      const latest = index === latestIndex ? ' latest' : '';
      return `<circle class="spark-dot${latest}" cx="${x.toFixed(1)}" cy="${(height / 2).toFixed(1)}" r="${radius.toFixed(1)}"></circle>`;
    }).join('');
    const title = `${times.length} ${times.length === 1 ? 'watch' : 'watches'} from ${dates[0]} to ${dates[dates.length - 1]}`;
    return `<svg class="watch-sparkline${detail ? ' detail' : ''}" viewBox="0 0 ${width} ${height}" role="img" aria-label="${escapeHtml(title)}"><title>${escapeHtml(title)}</title>${dots}</svg>`;
  }

  const timelineModels = new WeakMap();
  let timelineObserver;
  const timelineDayMs = 86400000;
  const timelineLongDate = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeZone: 'UTC' });
  const timelineShortDate = new Intl.DateTimeFormat(undefined, { month: 'short', year: 'numeric', timeZone: 'UTC' });

  function createWatchTimeline(dates, range, { noun = 'watch', plural = 'watches' } = {}) {
    const asDay = value => Date.parse(`${value}T00:00:00Z`);
    const start = asDay(range?.start);
    const end = asDay(range?.end);
    if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return null;
    const days = new Map();
    for (const date of watchDates({ watch_dates: dates })) {
      const time = asDay(date);
      if (time >= start && time <= end) days.set(time, (days.get(time) || 0) + 1);
    }
    if (!days.size) return null;
    const chart = document.createElement('figure');
    chart.className = 'watch-timeline';
    const rangeLabel = time => timelineLongDate.format(time);
    const total = [...days.values()].reduce((sum, count) => sum + count, 0);
    chart.setAttribute('role', 'img');
    chart.setAttribute('aria-label', `${rangeLabel(start)} through ${rangeLabel(end)}. ${total} dated ${total === 1 ? noun : plural} on ${days.size} ${days.size === 1 ? 'day' : 'days'}. Last ${rangeLabel([...days.keys()].at(-1))}.`);
    timelineModels.set(chart, { start, end, days, noun, plural, width: 0 });
    return chart;
  }

  function renderWatchTimeline(chart) {
    const model = timelineModels.get(chart);
    const width = chart.clientWidth;
    if (!model || !width || width === model.width) return;
    model.width = width;
    const { start, end, days, noun, plural } = model;
    const span = Math.max(timelineDayMs, end - start);
    const position = day => (day - start) / span;
    const columnCount = Math.max(1, Math.floor(width / 10));
    const stacks = new Map();
    for (const [day, count] of days) {
      const column = Math.min(columnCount - 1, Math.floor(position(day) * columnCount));
      const entries = stacks.get(column) || [];
      entries.push([day, count]);
      stacks.set(column, entries);
    }
    const latest = [...days.keys()].at(-1);
    const marks = [...stacks].map(([column, entries]) => {
      const count = entries.reduce((sum, [, dailyCount]) => sum + dailyCount, 0);
      const description = entries.map(([day, n]) => `${timelineLongDate.format(day)}: ${n} ${n === 1 ? noun : plural}`).join('\n');
      let dots = '';
      let remaining = 8;
      for (const [day, dailyCount] of [...entries].reverse()) {
        for (let n = 0; n < Math.min(dailyCount, remaining); n++) {
          dots += `<i${day === latest && n === 0 ? ' class="latest"' : ''}></i>`;
        }
        remaining = Math.max(0, remaining - dailyCount);
      }
      const center = 100 * (column + 0.5) / columnCount;
      return `<span class="watch-timeline-stack" style="--watch-x:${center}%" title="${escapeHtml(description)}">${dots}${count > 8 ? `<span>${count}</span>` : ''}</span>`;
    });
    const multiYear = span >= 366 * timelineDayMs;
    const yearStep = multiYear ? 12 : 1;
    const firstMonth = new Date(start);
    const ticks = [];
    let lastTick = 32;
    for (let month = yearStep; ; month += yearStep) {
      const day = Date.UTC(firstMonth.getUTCFullYear(), firstMonth.getUTCMonth() + month, 1);
      if (day >= end) break;
      const x = position(day) * width;
      if (x - lastTick < 57 || width - x < 94) continue;
      lastTick = x;
      const caption = multiYear ? new Date(day).getUTCFullYear() : timelineShortDate.format(day);
      ticks.push(`<span class="watch-timeline-tick" style="--watch-x:${100 * position(day)}%">${escapeHtml(caption)}</span>`);
    }
    chart.innerHTML = `<div class="watch-timeline-plot">${marks.join('')}</div>
      <div class="watch-timeline-axis"><span>${escapeHtml(timelineShortDate.format(start))}</span>${ticks.join('')}<span>${escapeHtml(timelineLongDate.format(end))}</span></div>`;
  }

  function layoutWatchTimelines(container) {
    const relayout = () => {
      if (container.classList.contains('layout-detailed')) {
        container.querySelectorAll('.watch-timeline').forEach(renderWatchTimeline);
      }
    };
    if (!timelineObserver && typeof ResizeObserver === 'function') {
      timelineObserver = new ResizeObserver(relayout);
      timelineObserver.observe(container);
    }
    relayout();
  }

  function reactionLabel(video) {
    const reaction = String((video || {}).reaction || '').trim().toUpperCase();
    if (reaction === 'LIKE') return 'Liked';
    if (reaction === 'DISLIKE') return 'Disliked';
    return '';
  }

  function thumbIconHtml(kind, active) {
    const classes = `reaction-icon ${kind}${active ? ' active' : ''}`;
    return `
      <svg class="${classes}" viewBox="0 0 24 24" aria-hidden="true">
        <path d="M7 10v11H3V10h4Zm4.8 11H19c.9 0 1.7-.6 1.9-1.5l1.1-6.2c.2-1.2-.7-2.3-1.9-2.3h-5.4l.8-3.8c.1-.6 0-1.2-.4-1.6L14.2 4 8.7 9.5c-.5.5-.7 1.1-.7 1.8V19c0 1.1.9 2 2 2h1.8Z"></path>
      </svg>
    `;
  }

  function reactionIconsHtml(video) {
    const reaction = String((video || {}).reaction || '').trim().toUpperCase();
    return `
      <div class="reaction-line" title="${escapeHtml(reactionLabel(video) || 'No like/dislike captured')}">
        ${thumbIconHtml('like', reaction === 'LIKE')}
        ${thumbIconHtml('dislike', reaction === 'DISLIKE')}
      </div>
    `;
  }

  function uploaderCategoryHtml(value) {
    const category = String(value || '').trim();
    return category
      ? `<div class="details uploader-category"><span class="uploader-category-label">Uploader category: </span><span>${escapeHtml(category)}</span></div>`
      : '';
  }

  function entityTitleGroupHtml(titleHtml, kind, value) {
    const id = escapeHtml(value);
    const label = `Copy ${escapeHtml(kind)} ID`;
    const idButton = id
      ? ` <button type="button" class="entity-card-id" data-copy-entity-id="${id}" title="${label}" aria-label="${label} ${id}">${id}</button>` : '';
    return `<span class="entity-card-title-group">${titleHtml}${idButton}</span>`;
  }

  function entityTitleRowHtml(titleHtml, kind, id, actionsHtml = '') {
    return `<div class="title-row">${entityTitleGroupHtml(titleHtml, kind, id)}${actionsHtml}<span class="entity-card-slot entity-card-actions" data-entity-card-slot="actions"></span></div>`;
  }

  function titleRowHtml(options) {
    const titleText = String(options.title || '');
    const title = options.titleHtml === undefined
      ? escapeHtml(titleText)
      : String(options.titleHtml || '');
    const explicitHref = title && options.titleHref;
    const href = explicitHref || (title && options.localUrl);
    const titleClass = explicitHref ? options.titleClass || 'video-title' : 'playlist-title';
    const target = explicitHref && options.titleTarget ? ` target="${escapeHtml(options.titleTarget)}"` : '';
    const rel = target && options.titleTarget === '_blank' ? ' rel="noreferrer"' : '';
    const titleNode = href
      ? `<a class="${escapeHtml(titleClass)}" href="${escapeHtml(href)}"${target}${rel}>${title}</a>`
      : `<span class="video-title">${title}</span>`;
    const externalLabel = escapeHtml(options.externalLabel || 'YouTube');
    const externalTitle = (!explicitHref || options.showExternalLinkWithTitle) && options.externalUrl && options.externalIconHtml
      ? `<a class="external-link" href="${escapeHtml(options.externalUrl)}" target="_blank" rel="noreferrer" title="Open on ${externalLabel}" aria-label="Open ${escapeHtml(titleText)} on ${externalLabel}">${options.externalIconHtml}</a>`
      : '';
    return entityTitleRowHtml(titleNode, 'video', options.videoId, externalTitle);
  }

  function availabilityRowHtml(options) {
    return [options.availabilityHtml, options.typeDecoratorHtml, options.aiDisclosureDecoratorHtml,
      options.autoDubbedDecoratorHtml].filter(Boolean).join('');
  }

  function createBase(options) {
    const article = document.createElement('article');
    article.className = ['card', options.className || ''].filter(Boolean).join(' ');
    const body = document.createElement('div');
    body.className = 'body';
    let text = body;
    if (options.detail) {
      const layout = document.createElement('div');
      layout.className = 'detail-layout';
      const media = document.createElement('div');
      media.className = 'detail-thumb';
      if (options.media) media.append(options.media);
      text = document.createElement('div');
      layout.append(media, text);
      body.append(layout);
    } else if (options.media) article.append(options.media);
    text.innerHTML = `
      ${options.resultKind ? `<div class="result-kind">${escapeHtml(options.resultKind)}</div>` : ''}
      ${options.headerHtml || ''}
      ${options.titleRow}
      <div class="${options.decoratorClass || 'details'}">
        ${options.decoratorHtml || ''}
        <span class="entity-card-slot entity-card-primary-metadata" data-entity-card-slot="primaryMetadata"></span>
        ${options.primaryTailHtml || ''}
      </div>
      ${options.metadataHtml || ''}
      <div class="entity-card-decoration-row">
        <div class="entity-card-slot entity-card-secondary-metadata" data-entity-card-slot="secondaryMetadata"></div>
        ${options.annotationMetaHtml || ''}
      </div>
      ${options.annotationNoteHtml || ''}
      <div class="search-result-summary-slot" data-search-result-slot="summaries"></div>
      ${options.descriptionHtml || ''}
      <div data-card-search-matches></div>
      ${options.tailHtml || ''}
    `;
    if (options.searchMatches) text.querySelector('[data-card-search-matches]').append(options.searchMatches);
    if (options.content) text.append(options.content);
    article.append(body);
    return article;
  }

  function mediaElement(options) {
    const remoteThumbnail = typeof options.thumbnailUrl === 'string' && options.thumbnailUrl.startsWith('https://')
      ? options.thumbnailUrl : '';
    if (options.thumbnailPath || remoteThumbnail) {
      const thumbnail = thumbnailWithProgress(options.thumbnailPath, options.progressVideo || {}, remoteThumbnail);
      const thumbnailHref = options.thumbnailHref ?? options.localUrl;
      if (thumbnailHref) {
        const link = document.createElement('a');
        link.className = 'thumb-link';
        link.href = thumbnailHref;
        const label = options.detailLabel || 'video';
        link.setAttribute('aria-label', options.title ? `Open ${label} details for ${options.title}` : `Open ${label} details`);
        link.append(thumbnail);
        return link;
      }
      return thumbnail;
    } else if (options.thumbnailPlaceholder) {
      const placeholder = document.createElement('div');
      placeholder.className = 'thumb-wrap';
      return placeholder;
    }
    return null;
  }

  function playableRowsHtml(options) {
    return `${detailRowHtml(options.durationDetails, 'details video-duration-details')}
      ${detailRowHtml(options.identifiers, 'details video-identifiers')}
      ${options.recoveryHtml || ''}
      ${options.watchDateHtml || ''}
      ${options.latestWatchDateHtml || ''}
      ${options.watchedHtml || ''}`;
  }

  function create(options) {
    const media = mediaElement(options);
    const className = [options.className, !media && options.noThumbnailClass].filter(Boolean).join(' ');
    return createBase({
      ...options,
      className,
      media,
      titleRow: titleRowHtml(options),
      headerHtml: `
      ${options.channelHtml ? `<div class="details video-card-channel">${options.channelHtml}</div>` : ''}
      ${options.position ? `<div class="position">#${escapeHtml(options.position)}</div>` : ''}
      `,
      decoratorClass: 'video-availability-row',
      decoratorHtml: availabilityRowHtml(options),
      primaryTailHtml: options.featureMetadataHtml,
      metadataHtml: `
      ${options.movieMetadataHtml || ''}
      ${options.contentWarningHtml || ''}
      ${badgeRowsHtml(options.badges)}
      ${detailRowHtml(options.details)}
      ${playableRowsHtml(options)}
      ${options.addedDateHtml || ''}
      ${options.content ? '' : `
      ${options.sparklineHtml || ''}
      ${options.reactionHtml || ''}
      ${uploaderCategoryHtml(options.uploaderCategory)}
      `}`,
      annotationMetaHtml: options.content ? '' : options.annotationMetaHtml,
      annotationNoteHtml: options.content ? '' : options.annotationNoteHtml,
      descriptionHtml: options.descriptionHtml
        ? `<div class="description" data-search-result-native-summary>${options.descriptionHtml}</div>`
        : (options.description ? `<div class="description" data-search-result-native-summary>${escapeHtml(options.description)}</div>` : options.emptyDescriptionHtml),
      tailHtml: options.content ? '' : `${detailRowHtml(options.sources)}${options.playlistSourcesHtml || ''}`,
    });
  }

  window.YTLibraryVideoCard = {
    availabilityRowHtml,
    badgeRowsHtml,
    create,
    createBase,
    entityTitleRowHtml,
    createWatchTimeline,
    creatorHtml,
    detailRowHtml,
    entityTitleGroupHtml,
    escapeHtml,
    linkTargetAttributes,
    layoutWatchTimelines,
    membersOnlyIconHtml,
    playableRowsHtml,
    reactionLabel,
    reactionIconsHtml,
    searchHighlight,
    thumbnailWithProgress,
    thumbIconHtml,
    titleRowHtml,
    uploaderCategoryHtml,
    watchProgressPercent,
    watchSparklineHtml,
    watchedLineHtml,
  };
})();
