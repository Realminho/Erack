"""Dependency-free pagination and sorting used by WCS GUI and tests."""
import re

PAGE_SIZE = 20
DEFAULT_COLUMNS, DEFAULT_ROWS = 4, 5
MAX_COLUMNS, MAX_ROWS = 10, 10


def validate_grid_size(columns, rows):
    """Convert UI values to a safe board-grid size (1..10 in each axis)."""
    try:
        # int('3.5') fails as intended; boolean values are not user settings.
        if isinstance(columns, bool) or isinstance(rows, bool):
            raise ValueError
        col, row = int(str(columns).strip()), int(str(rows).strip())
    except (ValueError, TypeError, OverflowError):
        raise ValueError('열과 행은 1~10 사이의 정수여야 합니다.') from None
    if not 1 <= col <= MAX_COLUMNS or not 1 <= row <= MAX_ROWS:
        raise ValueError('열과 행은 각각 1~10 사이여야 합니다.')
    return col, row


def load_grid_size(settings):
    """Corrupted/old config falls back to 4x5 instead of preventing startup."""
    try:
        return validate_grid_size(settings.get('columns', DEFAULT_COLUMNS),
                                  settings.get('rows', DEFAULT_ROWS))
    except (ValueError, TypeError, AttributeError):
        return DEFAULT_COLUMNS, DEFAULT_ROWS

def natural_key(value):
    return tuple((0, int(v)) if v.isdigit() else (1, v.lower())
                 for v in re.split(r'(\d+)', str(value)))

def paginate(items, page=0, page_size=PAGE_SIZE):
    if page_size < 1:
        raise ValueError('page_size must be positive')
    total_pages = max(1, (len(items) + page_size - 1) // page_size)
    current = max(0, min(int(page), total_pages - 1))
    return list(items[current * page_size: (current + 1) * page_size]), current, total_pages
