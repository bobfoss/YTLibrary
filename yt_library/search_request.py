"""Typed, request-local input for Search and video collections. No database or plugin lookups."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
import re
from typing import Any

from .search_hits import QUOTED_TERM


Params = Mapping[str, list[str]]
Selection = set[str] | None

OMNI_SEARCH_KIND_ORDER = ("video", "clip", "playlist", "channel")
SEARCH_SORTS = frozenset(
    {"relevance", "title", "title_desc", "newest", "oldest", "most_watched", "most_liked", "type"}
)
CHANNEL_SEARCH_SORTS = SEARCH_SORTS | {"recently_subscribed"}


def split_search_query(query: str) -> tuple[str, tuple[str, ...]]:
    """Keep quotes for matching. A backslash quotes a leading minus (e.g. a video ID)."""
    text = query.strip()
    excluded = []

    def take_exclusion(match: re.Match[str]) -> str:
        if not match[1]:
            return match[0]  # A minus inside a positive phrase is literal.
        excluded.append(match[2])
        return ""

    text = re.sub(rf'(?<!\S)(-?)({QUOTED_TERM}|[^\s"-]\S*)\s*', take_exclusion, text)
    return re.sub(r"(?<!\S)\\-", "-", text.rstrip()), tuple(dict.fromkeys(excluded))


@dataclass(frozen=True, slots=True)
class SearchPage:
    limit: int = 100
    offset: int = 0

    def offset_for(self, total: int) -> int:
        if total and self.offset >= total:
            return ((total - 1) // self.limit) * self.limit
        return self.offset

    @classmethod
    def collection(cls, params: Params) -> SearchPage:
        # Legacy browse routes reset the pair on invalid input.
        try:
            return cls(max(1, min(500, int(_first(params, "limit") or 100))),
                       max(0, int(_first(params, "offset") or 0)))
        except ValueError:
            return cls()

    @classmethod
    def omni(cls, params: Params) -> SearchPage:
        try:
            limit = max(1, min(5000, int(_first(params, "limit") or 100)))
        except ValueError:
            limit = 100
        try:
            offset = max(0, int(_first(params, "offset") or 0))
        except ValueError:
            offset = 0
        return cls(limit, offset)


@dataclass(frozen=True, slots=True, kw_only=True)
class SearchScope:
    kinds: Selection = None
    playlist_group: str = ""
    channel_group: str = ""
    video_source: str = ""
    channel_source: str = ""
    channel_id: str = ""
    playlist_id: str = ""
    collection: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class VideoFilters:
    availability: Selection = None
    reaction: Selection = None
    completion: Selection = None
    partial_min_percent: int = 1
    membership: Selection = None
    video_type: Selection = None
    broadcast_status: Selection = None
    ai_disclosure: Selection = None
    uploader_category: Selection = None
    notes: Selection = None
    duplicates_only: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class EntityFilters:
    channel_subscription: Selection = None
    channel_notification: Selection = None
    channel_status: Selection = None
    channel_notes: Selection = None
    clip_ownership: Selection = None
    clip_notes: Selection = None
    playlist_meta: Selection = None
    playlist_ownership: Selection = None
    playlist_notes: Selection = None


@dataclass(frozen=True, slots=True, kw_only=True)
class SearchRequest:
    query: str = ""
    fields: Selection = None
    scope: SearchScope = field(default_factory=SearchScope)
    video: VideoFilters = field(default_factory=VideoFilters)
    entities: EntityFilters = field(default_factory=EntityFilters)
    page: SearchPage = field(default_factory=SearchPage)
    sort: str | None = None
    display_timezone: str = "UTC"


@dataclass(frozen=True, slots=True)
class ProviderMatches:
    """Each inclusion is required. No inclusions and one empty inclusion differ."""

    included: Sequence[Collection[str]] = ()
    excluded: Sequence[Collection[str]] = ()
    facets: Mapping[str, Collection[str]] = field(default_factory=dict)
    match_ids: Collection[str] = ()
    matches: Mapping[str, Collection[str]] = field(default_factory=dict)
    omitted: Collection[str] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class SearchEvidence:
    videos: ProviderMatches = field(default_factory=ProviderMatches)
    clips: ProviderMatches = field(default_factory=ProviderMatches)
    playlist_ids: Collection[str] | None = None
    channel_ids: Collection[str] | None = None
    projections: Mapping[str, Mapping[str, Mapping[str, Any]]] = field(default_factory=dict)
    descriptors: Sequence[Mapping[str, Any]] = ()
    grouped_plugins: Collection[str] | None = None
    history: list[dict[str, Any]] | None = None
    excluded_history: Collection[str] = ()


def _first(params: Params, name: str) -> str:
    return (params.get(name) or [""])[0]


def query_set_param(
    params: Params,
    name: str,
) -> set[str] | None:
    value = _first(params, name)
    if value == "__none__":
        return set()
    return {item for item in value.split(",") if item} if value else None


def query_bool_param(
    params: Params,
    name: str,
    *,
    default: bool = True,
) -> bool:
    values = params.get(name)
    if values is None:
        return default
    return values[0].strip().lower() not in {"0", "false", "no"}


def bounded_partial_min_percent(value: Any) -> int:
    try:
        return max(1, min(99, int(value)))
    except (TypeError, ValueError):
        return 1


@dataclass(frozen=True, slots=True)
class ProviderSelection:
    included: set[str]
    excluded: set[str]
    search: set[str]
    facets: tuple[str, ...]

    @classmethod
    def parse(cls, params: Params, kind: str) -> ProviderSelection:
        included = set(params.get(f"{kind}_filter_plugin") or ())
        excluded = set(params.get(f"{kind}_exclude_filter_plugin") or ())
        requested = params.get(f"{kind}_search_plugin")
        search = included.copy() if requested is None else set(requested) - {"", "__none__"}
        facets = dict.fromkeys([*(params.get(f"{kind}_facet_plugin") or ()), *included, *excluded, *search])
        return cls(included, excluded, search, tuple(facets))


def parse_search_request(
    params: Params, *, collection: str | None = None, playlist_id: str | None = None, display_timezone: str = "UTC",
) -> SearchRequest:
    """Translate wire names once. An omitted filter is unrestricted; __none__ matches nothing."""
    def selection(name: str) -> Selection:
        return query_set_param(params, name)

    prefix = "" if collection is not None else "video_"
    if collection is not None:
        scope = SearchScope(
            collection=collection, playlist_id=playlist_id or "",
            channel_id="" if playlist_id is not None else _first(params, "channel_id"),
        )
        categories = ("public", "unlisted", "private", "members_only", "unavailable", "unknown", "removed")
        availability = {name for name in categories if query_bool_param(params, name)}
        entities = EntityFilters()
        page = SearchPage.collection(params)
        sort = _first(params, "sort") or ("playlist_order" if playlist_id is not None else "newest_added")
    else:
        scope = SearchScope(
            kinds=selection("kinds"), playlist_group=_first(params, "playlist_group_key"),
            channel_group=_first(params, "channel_group_key"), channel_id=_first(params, "video_channel_id").strip(),
            video_source=_first(params, "video_source"), channel_source=_first(params, "channel_source"),
        )
        availability = selection("video_meta")
        entities = EntityFilters(
            channel_subscription=selection("channel_subscription"),
            channel_notification=selection("channel_notification"), channel_status=selection("channel_status"),
            channel_notes=selection("channel_notes"), clip_ownership=selection("clip_ownership"),
            clip_notes=selection("clip_notes"), playlist_meta=selection("playlist_meta"),
            playlist_ownership=selection("playlist_ownership"), playlist_notes=selection("playlist_notes"),
        )
        page = SearchPage.omni(params)
        sort = _first(params, "sort") or None
    video = VideoFilters(
        availability=availability, reaction=selection(prefix + "reaction"),
        completion=selection(prefix + "completion"),
        partial_min_percent=bounded_partial_min_percent(_first(params, prefix + "completion_min_percent") or 1),
        membership=None if collection is not None else selection("video_playlist_membership"),
        video_type=selection("video_type"), broadcast_status=selection(prefix + "broadcast_status"),
        ai_disclosure=selection(prefix + "ai_disclosure"), uploader_category=selection(prefix + "uploader_category"),
        notes=selection(prefix + "notes"), duplicates_only=collection is not None and query_bool_param(params, "duplicates", default=False),
    )
    return SearchRequest(
        query=_first(params, "q"), fields=selection("search_fields"), scope=scope, video=video,
        entities=entities, sort=sort, page=page, display_timezone=display_timezone,
    )
