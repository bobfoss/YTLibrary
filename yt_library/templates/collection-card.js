(function () {
  const { createBase, entityTitleRowHtml, playableRowsHtml } = window.YTLibraryVideoCard;

  function mediaElement(options) {
    if (!options.thumbnailPath && !options.placeholderThumbnail) return null;
    let media;
    if (options.thumbnailPath) {
      media = document.createElement('img');
      media.loading = 'lazy';
      media.alt = '';
      media.src = YTLibraryClient.image(options.thumbnailPath);
    } else {
      media = document.createElement('div');
      media.setAttribute('aria-hidden', 'true');
    }
    media.className = 'thumb';
    if (!options.thumbnailHref) return media;
    const link = document.createElement('a');
    link.className = 'thumb-link';
    link.href = options.thumbnailHref;
    link.append(media);
    return link;
  }

  function create(options) {
    return createBase({
      ...options,
      media: options.media || mediaElement(options),
      titleRow: entityTitleRowHtml(options.titleHtml || '', options.entityKind, options.entityId, options.actionsHtml),
      metadataHtml: `${options.playable ? playableRowsHtml(options.playable) : ''}${options.bodyHtml || ''}${options.lastUpdatedHtml || ''}`,
    });
  }

  window.YTLibraryCollectionCard = { create };
})();
