import hashlib
import os

from django import template
from django.contrib.staticfiles import finders
from django.templatetags.static import static
from django.utils.safestring import mark_safe

register = template.Library()

_asset_versions = {}


@register.simple_tag
def asset(path):
    """Static URL with ?v=<content hash>, so browsers load a changed CSS/JS file at once
    instead of a cached old copy (the hash changes only when the file changes)."""
    url = static(path)
    found = finders.find(path)
    if not found:
        return url
    try:
        mtime = os.path.getmtime(found)
    except OSError:
        return url
    cached = _asset_versions.get(found)
    if cached is None or cached[0] != mtime:
        with open(found, "rb") as handle:
            cached = (mtime, hashlib.sha256(handle.read()).hexdigest()[:10])
        _asset_versions[found] = cached
    return f"{url}?v={cached[1]}"

# One visual tone per status value, shared by requests, payments, jobs,
# printers and accounts so the same word always looks the same.
STATUS_TONES = {
    "AWAITING_PAYMENT": "wait",
    "WAITING": "wait",
    "SCANNED": "ok",
    "EXPIRED": "neutral",
    "INITIATED": "wait",
    "QUEUED": "info",
    "IN_PROGRESS": "info",
    "BUSY": "info",
    "PAYMENT_CONFIRMED": "info",
    "COMPLETED": "ok",
    "CONFIRMED": "ok",
    "AVAILABLE": "ok",
    "ACTIVE": "ok",
    "PAYMENT_REJECTED": "bad",
    "REJECTED": "bad",
    "FAILED": "bad",
    "ERROR": "bad",
    "BLOCKED": "bad",
    "CANCELLED": "neutral",
    "OFFLINE": "neutral",
    "DELETED": "neutral",
}


@register.filter
def status_tone(value):
    return STATUS_TONES.get(str(value), "neutral")


@register.simple_tag(takes_context=True)
def current(context, *url_names):
    """aria-current="page" when the current view is one of url_names."""
    request = context.get("request")
    match = getattr(request, "resolver_match", None)
    if match is not None and match.url_name in url_names:
        # Constant attribute only; no user-supplied text is ever marked safe.
        return mark_safe('aria-current="page"')
    return ""


@register.filter
def code_label(value):
    """PAYMENT_CONFIRMED -> Payment confirmed (for raw status codes in reports)."""
    text = str(value).replace("_", " ").strip().lower()
    return text[:1].upper() + text[1:]


@register.filter
def page_list(value):
    """Stored page selection "1-3,5" -> "1-3, 5" for display."""
    return str(value).replace(",", ", ")
