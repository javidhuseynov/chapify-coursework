"""Page selection ("print pages 1-3, 5 and 8-10").

The user types a selection the way print dialogs accept it. The server parses
it against the page count of the PDF, so the price is always based on pages
that really exist. A selection is stored in a normalised form:

    " 8-10 , 1-3,5,2 "  ->  "1-3,5,8-10"

Pages are printed in document order and each page at most once; the copies
setting is the way to print a page several times. An empty selection means
"all pages".

This module has no Django dependency so that it can be unit tested on its own.
"""

import re

MAX_SELECTION_LENGTH = 200

_PART = re.compile(r"^(\d+)(?:\s*-\s*(\d+))?$")


class PageRangeError(ValueError):
    """The selection cannot be used. The message is user-facing."""


def parse_page_range(text, page_count):
    """Return the selected page numbers (sorted, 1-based) for ``page_count`` pages."""
    text = (text or "").strip()

    if not text:
        return list(range(1, page_count + 1))

    if len(text) > MAX_SELECTION_LENGTH:
        raise PageRangeError(f"The page selection is too long (at most {MAX_SELECTION_LENGTH} characters).")

    pages = set()

    for part in text.split(","):
        part = part.strip()

        if not part:
            continue

        match = _PART.match(part)

        if not match:
            raise PageRangeError(
                f'"{part[:20]}" is not a page or a range. Use page numbers and ranges such as 1-3, 5, 8-10.'
            )

        first = int(match.group(1))
        last = int(match.group(2)) if match.group(2) else first

        if first < 1 or last < 1:
            raise PageRangeError("Page numbers start at 1.")

        if first > last:
            raise PageRangeError(f"The range {first}-{last} is backwards. Write it as {last}-{first}.")

        if last > page_count:
            raise PageRangeError(
                f"The document has {page_count} page{'s' if page_count != 1 else ''}, so page {last} does not exist."
            )

        pages.update(range(first, last + 1))

    if not pages:
        raise PageRangeError("Choose at least one page.")

    return sorted(pages)


def format_pages(pages, page_count):
    """Normalised text for a list of page numbers; "" when all pages are selected."""
    pages = sorted(set(pages))

    if pages == list(range(1, page_count + 1)):
        return ""

    parts = []
    start = previous = None

    for page in pages:
        if start is None:
            start = previous = page
        elif page == previous + 1:
            previous = page
        else:
            parts.append(_part(start, previous))
            start = previous = page

    if start is not None:
        parts.append(_part(start, previous))

    return ",".join(parts)


def normalise_page_range(text, page_count):
    """Validate ``text`` and return (normalised text, number of selected pages)."""
    pages = parse_page_range(text, page_count)
    return format_pages(pages, page_count), len(pages)


def describe_page_range(text, page_count):
    """Human-readable selection: "all 12 pages" or "pages 1-3, 5 (4 of 12)"."""
    if not text:
        return f"all {page_count} page{'s' if page_count != 1 else ''}"

    selected = len(parse_page_range(text, page_count))
    label = "page" if selected == 1 else "pages"
    return f"{label} {text.replace(',', ', ')} ({selected} of {page_count})"


def _part(first, last):
    return str(first) if first == last else f"{first}-{last}"
