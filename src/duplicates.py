"""Detect duplicate drafts: same rfq_id + same lines within 24h of NOW.
The later-created draft is marked duplicate_of the earlier one."""
from datetime import datetime, timedelta


def _lines_signature(lines: list[dict]) -> tuple:
    return tuple(
        sorted(
            (l["part_number"], l["quantity"], l["unit"]) for l in lines
        )
    )


def find_duplicates(drafts: list[dict], now: datetime, window_hours: int = 24) -> dict[str, str]:
    """Returns {draft_id: duplicate_of_draft_id} for drafts that are duplicates.
    Among drafts sharing rfq_id + line signature within the window, every
    draft but the earliest (by created_at) is marked a duplicate of the
    earliest one."""
    window = timedelta(hours=window_hours)
    by_key: dict[tuple, list[dict]] = {}

    for draft in drafts:
        created_at = datetime.fromisoformat(draft["created_at"])
        if (now - created_at) > window:
            continue
        key = (draft["rfq_id"], _lines_signature(draft["lines"]))
        by_key.setdefault(key, []).append(draft)

    duplicate_of: dict[str, str] = {}
    for key, group in by_key.items():
        if len(group) < 2:
            continue
        group_sorted = sorted(group, key=lambda d: d["created_at"])
        original = group_sorted[0]
        for dup in group_sorted[1:]:
            duplicate_of[dup["draft_id"]] = original["draft_id"]

    return duplicate_of
