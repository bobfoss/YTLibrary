"""Plain-text match evidence shared by native search and optional providers."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from functools import lru_cache


FTS_MARK_START = "\ufdd0"
FTS_MARK_END = "\ufdd1"
QUOTED_TERM = r'"\s*[^\s"][^"]*"(?=\s|$)'
_PHRASE = re.compile(rf"(?<!\S){QUOTED_TERM}")
PREFIX_TOKENS = re.compile(r"[^\W_]+(?:['’-][^\W_]+)*")
_WORD = r"[^\W_]"


def search_parts(query: str) -> tuple[tuple[str, bool], ...]:
    """Return (text, quoted) pairs. Preserve the original literal when there are no phrases."""
    parts = []
    start = 0
    for match in _PHRASE.finditer(query):
        parts.extend((word, False) for word in query[start:match.start()].split())
        parts.append((match[0][1:-1].strip(), True))
        start = match.end()
    if not parts:
        return ((query, False),)
    parts.extend((word, False) for word in query[start:].split())
    return tuple(parts)


def fts_expression(query: str, prefix_tokens: re.Pattern[str] | None = None) -> str:
    """Build a bound FTS5 expression. Only unquoted tokens are eligible for prefix matching."""
    terms = []
    for text, quoted in search_parts(query):
        if quoted:
            terms.append('"' + text.replace('"', '""') + '"')
        elif prefix_tokens:
            terms.extend('"' + token.replace('"', '""') + '"*' for token in prefix_tokens.findall(text))
        else:
            terms.extend('"' + word.replace('"', '""') + '"' for word in text.split())
    return " AND ".join(terms)


def _search_patterns(query: str, identifier: bool) -> tuple[tuple[str, re.Pattern[str]], ...]:
    """Pair each expression with a cheap literal check for long fields."""
    parts = search_parts(query)
    if identifier:
        if len(parts) == 1 and parts[0][1]:
            value = parts[0][0]
            return ((value, re.compile(r"\A" + re.escape(value) + r"\Z")),)
        return ((query, re.compile(re.escape(query))),)
    patterns = []
    for text, quoted in parts:
        for term in (text,) if quoted else text.split():
            words = term.split()
            pattern = re.escape(words[0])
            for left, right in zip(words, words[1:]):
                gap = r"[\W_]+" if left[-1].isalnum() and right[0].isalnum() else r"\s+"
                pattern += gap + re.escape(right)
            if term[0].isalnum():
                pattern = rf"(?<!{_WORD})" + pattern
            if term[-1].isalnum():
                pattern += rf"(?!{_WORD})" if quoted else _WORD + "*"
            patterns.append((max(words, key=len), re.compile(pattern)))
    return tuple(patterns)


def text_matcher(*, identifier: bool = False) -> Callable[[str | None, str], bool]:
    """Compile expressions once per connection. Each field must match every part."""
    patterns = lru_cache(maxsize=32)(_search_patterns)

    def contains(value: str | None, folded_term: str) -> bool:
        folded = (value or "").casefold()
        if not folded_term or (identifier and '"' not in folded_term):
            return folded_term in folded
        for literal, pattern in patterns(folded_term, identifier):
            if literal not in folded or not pattern.search(folded):
                return False
        return True

    return contains


def search_segments(value: str, query: str, *, identifier: bool = False) -> list[dict]:
    """Return original text and marks only if this field satisfies the whole query."""
    if not value or not query.strip():
        return []
    folded = value.casefold()
    ranges = []
    for literal, pattern in _search_patterns(query.strip().casefold(), identifier):
        if literal not in folded:
            return []
        before = len(ranges)
        ranges.extend(match.span() for match in pattern.finditer(folded))
        if len(ranges) == before:
            return []
    return _range_segments(value, folded, ranges, str.casefold)


def marked_segments(value: str, start: str = FTS_MARK_START, end: str = FTS_MARK_END) -> list[dict]:
    """Convert FTS delimiters into text and match flags."""
    segments = []
    matched = False
    for part in re.split(f"({re.escape(start)}|{re.escape(end)})", value):
        if part == start:
            matched = True
        elif part == end:
            matched = False
        elif part:
            segments.append({"text": part, "match": matched})
    return segments


def text_segments(value: str, terms: Iterable[str], *, fold=str.casefold) -> list[dict]:
    """Find literal terms on folded text and map them back to original characters."""
    folded = fold(value)
    ranges = []
    for term in set(terms):
        if term:
            ranges.extend((match.start(), match.end()) for match in re.finditer(re.escape(term), folded))
    return _range_segments(value, folded, ranges, fold)


def _range_segments(value: str, folded: str, ranges: list[tuple[int, int]], fold: Callable[[str], str]) -> list[dict]:
    if not ranges:
        return [{"text": value}] if value else []
    if len(folded) != len(value) or any(len(fold(char)) != 1 for char in value if not char.isascii()):
        offsets = [index for index, char in enumerate(value) for _ in fold(char)]
        ranges = [(offsets[start], offsets[end - 1] + 1) for start, end in ranges]
    bounds: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if bounds and start <= bounds[-1][1]:
            bounds[-1] = (bounds[-1][0], max(end, bounds[-1][1]))
        else:
            bounds.append((start, end))
    segments = []
    cursor = 0
    for start, end in bounds:
        if start > cursor:
            segments.append({"text": value[cursor:start]})
        segments.append({"text": value[start:end], "match": True})
        cursor = end
    if cursor < len(value):
        segments.append({"text": value[cursor:]})
    return segments


def normalize_search_hit(hit: Mapping, *, require_target: bool = False) -> dict:
    """Validate provider contributions before sending them to the browser."""
    if not isinstance(hit, Mapping):
        raise ValueError("Search hits must be mappings")
    if "segments" not in hit and isinstance(hit.get("markedText"), str):
        hit = {**hit, "segments": marked_segments(hit["markedText"])}
    if "segments" not in hit and require_target and isinstance(hit.get("snippet"), str):
        if not isinstance(hit.get("target"), str):
            raise ValueError("Search excerpts require a detail target")
        return dict(hit)
    segments = hit.get("segments")
    if (
        not isinstance(hit.get("field"), str) or not hit["field"]
        or (require_target and not hit.get("target"))
        or any(key in hit and not isinstance(hit[key], str) for key in ("label", "target"))
        or ("offsetMs" in hit and hit["offsetMs"] is not None
            and (type(hit["offsetMs"]) is not int or hit["offsetMs"] < 0))
        or not isinstance(segments, list)
        or any(not isinstance(segment, Mapping) or not isinstance(segment.get("text"), str)
               or type(segment.get("match", False)) is not bool for segment in segments)
        or not any(segment.get("match") and segment["text"] for segment in segments)
    ):
        raise ValueError("Invalid structured search hit")
    normalized = {key: hit[key] for key in ("field", "label", "target", "offsetMs") if key in hit}
    return {**normalized, "segments": [
        {"text": segment["text"], "match": segment.get("match", False)} for segment in segments
    ]}


def native_search_hits(kind: str, row: Mapping, query: str, fields: set[str], *, history: bool = False) -> list[dict]:
    """Describe the matching native fields of one hydrated result."""
    term = query.strip().casefold()
    if not term:
        return []
    if kind == "video":
        columns = {
            "titles": (row.get("metadata_title") or (row.get("provider_title") if history else None),),
            "channel_names": (row.get("metadata_channel") or (row.get("provider_channel") if history else None),
                              row.get("metadata_channel_aliases")),
            "ids": (row.get("video_id"),),
            "descriptions": (row.get("metadata_description"),),
        }
    elif kind == "clip":
        columns = {
            "titles": (row.get("title"),),
            "channel_names": tuple(row.get(key) for key in (
                "resolved_owner_title", "owner_title", "owner_aliases", "source_channel_title",
                "source_channel_aliases",
            )),
            "ids": (row.get("clip_id"), row.get("source_video_id")),
        }
    elif kind == "playlist":
        columns = {
            "titles": (row.get("title"),),
            "channel_names": (row.get("owner_channel_title"), row.get("owner_channel_aliases")),
            "ids": (row.get("playlist_id"), row.get("owner_channel_id")),
            "descriptions": (row.get("description"),),
        }
    elif kind == "channel":
        columns = {
            "channel_names": (row.get("title"), row.get("aliases")),
            "ids": (row.get("channel_id"),),
            "descriptions": (row.get("description"), row.get("status_reason")),
        }
    else:
        return []
    hits = []
    for field, values in columns.items():
        if field not in fields:
            continue
        for value in dict.fromkeys(value for value in values if value):
            segments = search_segments(value, term, identifier=field == "ids")
            if segments:
                if field == "descriptions":
                    hits.extend({"field": field, "segments": line} for line in matching_lines(segments))
                else:
                    hits.append({"field": field, "segments": segments})
    if "tags" in fields:
        normalized_query = unicodedata.normalize("NFKC", query.strip())
        for tag in row.get("tags", ()):
            normalized = unicodedata.normalize("NFKC", tag)
            if segments := search_segments(normalized, normalized_query):
                if tag != normalized:
                    segments = [{"text": tag, "match": True}]
                hits.append({"field": "tags", "segments": segments})
    return hits


def matching_lines(segments: list[dict]) -> list[list[dict]]:
    """Keep the marked portions of multiline excerpts aligned with their source."""
    lines: list[list[dict]] = [[]]
    for segment in segments:
        for index, part in enumerate(segment["text"].splitlines(keepends=True)):
            if index:
                lines.append([])
            if text := part.rstrip("\r\n"):
                lines[-1].append({**segment, "text": text})
        if segment["text"].endswith(("\n", "\r")):
            lines.append([])
    return [line for line in lines if any(part.get("match") for part in line)]
