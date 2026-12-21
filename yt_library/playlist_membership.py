"""Reconcile current memberships without replacing surviving database rows."""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import contextmanager
import sqlite3
from typing import Any

_MembershipMatch = tuple[dict[str, Any], dict[str, Any] | None]


class AmbiguousMembershipError(ValueError):
    """A scan cannot safely identify existing duplicate occurrences."""


@contextmanager
def membership_transaction(conn: sqlite3.Connection):
    conn.execute("SAVEPOINT membership_reconcile")
    try:
        yield
    except Exception:
        conn.execute("ROLLBACK TO membership_reconcile")
        conn.execute("RELEASE membership_reconcile")
        raise
    else:
        conn.execute("RELEASE membership_reconcile")


def _membership_plan(
    previous: list[dict[str, Any]], incoming: list[dict[str, Any]], *,
    observed_at: str | None, retain_missing: bool, remove_missing: bool,
) -> tuple[list[_MembershipMatch], set[int]]:
    """Match each incoming occurrence to at most one old row, without writing."""
    by_position = {row["position"]: row for row in previous}
    by_occurrence: dict[str, list[dict[str, Any]]] = defaultdict(list)
    old_positions: dict[str, list[int]] = defaultdict(list)
    videos_without_occurrence_ids: set[str | None] = set()
    for row in previous:
        if row["set_video_id"]:
            by_occurrence[row["set_video_id"]].append(row)
        else:
            videos_without_occurrence_ids.add(row["video_id"])
        if row["video_id"]:
            old_positions[row["video_id"]].append(row["position"])

    new_positions: dict[str, list[int]] = defaultdict(list)
    for index, item in enumerate(incoming, 1):
        if item.get("video_id"):
            new_positions[item["video_id"]].append(index)
    # Compare each group only once, even when a single video fills the playlist.
    unchanged = {key for key, positions in old_positions.items() if positions == new_positions.get(key)}
    new_sets = Counter(row.get("set_video_id") for row in incoming if row.get("set_video_id"))
    used: set[int] = set()
    plan: list[_MembershipMatch] = []
    for index, item in enumerate(incoming, 1):
        item = dict(item, position=index)
        video_id = item.get("video_id") or None
        set_id = item.get("set_video_id") or ""
        match = None
        if set_id and (new_sets[set_id] != 1 or len(by_occurrence.get(set_id, ())) > 1):
            raise AmbiguousMembershipError("Ambiguous playlist occurrence identity; prior membership preserved")
        if set_id in by_occurrence:
            match = by_occurrence[set_id][0]
            if match["video_id"] and video_id and match["video_id"] != video_id:
                raise AmbiguousMembershipError("Conflicting playlist occurrence identity")
        elif set_id and video_id not in videos_without_occurrence_ids:
            pass  # A new explicit occurrence, including remove/re-add or duplicates.
        elif video_id and video_id in old_positions:
            positions = old_positions[video_id]
            if len(positions) == len(new_positions[video_id]) == 1:
                match = by_position[positions[0]]
            elif video_id in unchanged:
                match = by_position[index]
            else:
                raise AmbiguousMembershipError("Duplicate membership changed without stable occurrence IDs; prior membership preserved")
        elif not video_id and index in by_position and not by_position[index]["video_id"]:
            match = by_position[index]
        if match:
            if set_id and match["set_video_id"] and match["set_video_id"] != set_id:
                raise AmbiguousMembershipError("Conflicting playlist occurrence identity; prior membership preserved")
            row_id = match["membership_rowid"]
            if row_id in used:
                raise AmbiguousMembershipError("Repeated playlist occurrence identity")
            used.add(row_id)
        elif observed_at is not None and video_id and (len(new_positions[video_id]) == 1 or set_id):
            item["first_seen_at"] = observed_at
        else:
            item["first_seen_at"] = None
        plan.append((item, match))

    retained_position = (len(incoming) + 1) * 1000
    for row in previous:
        if row["membership_rowid"] in used:
            continue
        if not remove_missing or (retain_missing and row["video_id"] not in new_positions and (
            row["membership_state"] == "retained_unavailable" or row["source_quality"] == "takeout"
        )):
            state = "retained_unavailable" if remove_missing else row["membership_state"]
            plan.append((dict(row, position=retained_position, membership_state=state), row))
            used.add(row["membership_rowid"])
            retained_position += 1
    return plan, used


def reconcile_memberships(
    conn: sqlite3.Connection,
    playlist_id: str,
    incoming: list[dict[str, Any]],
    now: str,
    *,
    observe_new: bool = False,
    retain_missing: bool = True,
    remove_missing: bool = True,
) -> None:
    from .playlist_dates import valid_added_date
    previous = [dict(row) for row in conn.execute(
        "SELECT rowid AS membership_rowid, * FROM playlist_items WHERE playlist_id=? ORDER BY position",
        (playlist_id,),
    )]
    plan, used = _membership_plan(
        previous, incoming, observed_at=now if observe_new else None,
        retain_missing=retain_missing, remove_missing=remove_missing,
    )

    columns = ("position", "video_id", "membership_state", "unavailable_kind", "source_quality",
               "match_type", "match_confidence", "set_video_id", "added_at", "added_at_source", "first_seen_at")
    moving = {old["membership_rowid"] for item, old in plan if old and item["position"] != old["position"]}
    with membership_transaction(conn):
        # Temporarily park only moving rows to avoid position-key collisions.
        floor = min([0] + [row["position"] for row in previous]) - len(previous) - 1
        for offset, row in enumerate(previous):
            if row["membership_rowid"] not in used:
                conn.execute("DELETE FROM playlist_items WHERE rowid=?", (row["membership_rowid"],))
            elif row["membership_rowid"] in moving:
                conn.execute("UPDATE playlist_items SET position=? WHERE rowid=?", (floor - offset, row["membership_rowid"]))
        for item, old in plan:
            video_id = item.get("video_id") or None
            item["added_at"] = valid_added_date(item.get("added_at")) or None
            added = (old or {}).get("added_at") or item.get("added_at") or None
            source = (old or {}).get("added_at_source") or "unknown"
            if item.get("added_at") and item["added_at"] == added and (not old or not old.get("added_at") or source == "unknown"):
                source = item.get("added_at_source") or "unknown"
            first_seen = old["first_seen_at"] if old else item["first_seen_at"]
            values = {
                "position": item["position"], "video_id": video_id,
                "membership_state": item.get("membership_state") or ("current" if video_id else "unresolved_unavailable"),
                "unavailable_kind": item.get("unavailable_kind") or (item.get("availability") or "unavailable" if not video_id else ""),
                "source_quality": item.get("source_quality") or "youtube",
                "match_type": item.get("match_type") or ("" if video_id else "ambiguous_hidden_slot"),
                "match_confidence": item.get("match_confidence") or ("video_id" if video_id else "hidden_slot_only"),
                "set_video_id": item.get("set_video_id") or (old or {}).get("set_video_id") or "",
                "added_at": added, "added_at_source": source, "first_seen_at": first_seen,
            }
            if old:
                if any(old[key] != values[key] for key in columns):
                    conn.execute(
                        "UPDATE playlist_items SET " + ", ".join(key + "=?" for key in columns) + ", updated_at=? WHERE rowid=?",
                        (*[values[key] for key in columns], now, old["membership_rowid"]),
                    )
            else:
                conn.execute(
                    "INSERT INTO playlist_items(playlist_id, " + ", ".join(columns) + ", updated_at) VALUES (" + ",".join("?" for _ in range(len(columns) + 2)) + ")",
                    (playlist_id, *[values[key] for key in columns], now),
                )
