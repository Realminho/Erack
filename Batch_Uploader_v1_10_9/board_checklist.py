"""Selection helpers for the OTA board checkbox list.

Board keys are unique row IDs in display order.  Shift-click selects an
inclusive range from the last ordinary click; Ctrl is not required to check
multiple independent boards.  This module is deliberately Tk-independent.
"""
from __future__ import annotations

MAX_OTA_TARGETS = 200


def click_selection(rows, checked, anchor, clicked, *, shift=False, maximum=MAX_OTA_TARGETS):
    """Return (checked set, anchor) for an ordinary or Shift+click.

    Existing checks remain checked on Shift+click. An ordinary click toggles
    one row, and sets the new range anchor.  Limits are enforced atomically.
    """
    rows = list(rows)
    if clicked not in rows:
        return set(checked).intersection(rows), anchor
    checked = set(checked).intersection(rows)
    if shift and anchor in rows:
        left = rows.index(anchor)
        right = rows.index(clicked)
        checked.update(rows[min(left, right):max(left, right) + 1])
        next_anchor = anchor
    else:
        if clicked in checked:
            checked.remove(clicked)
        else:
            checked.add(clicked)
        next_anchor = clicked
    if len(checked) > maximum:
        raise ValueError(f'한 번에 선택 가능한 OTA 보드는 최대 {maximum}대입니다.')
    return checked, next_anchor


def checked_in_display_order(rows, checked):
    """Keep OTA command order stable regardless of click order."""
    return [row for row in rows if row in checked]
