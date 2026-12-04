import json

from django import template
from django.utils.safestring import mark_safe

register = template.Library()


@register.filter
def tojson(value):
    """Render a Python value as raw, safe JSON.

    Used to embed a stored GeoJSON dict into a
    `<script type="application/json" id="...">` block or a data attribute.
    Values are validated numeric geometries, so the raw output is safe.
    """
    return mark_safe(json.dumps(value))


def _cpce_rows(summary):
    """Return the ``major`` rows from a CPCe summary dict or a Transect."""
    if not summary:
        return []
    if isinstance(summary, dict):
        return summary.get('major') or []
    return getattr(summary, 'major', None) or []


@register.filter
def twb_points(summary):
    """Total TAPE, SHADOW, BLOCKS, IND (TWB) points in a CPCe summary."""
    for row in _cpce_rows(summary):
        name = (row.get('name') or '').upper()
        if 'TWB' in name or 'TAPE' in name:
            try:
                return int(row.get('points') or 0)
            except (TypeError, ValueError):
                return 0
    return 0


@register.filter
def twb_percent(summary):
    """TWB cover percentage in a CPCe summary."""
    for row in _cpce_rows(summary):
        name = (row.get('name') or '').upper()
        if 'TWB' in name or 'TAPE' in name:
            try:
                return round(float(row.get('percent') or 0), 2)
            except (TypeError, ValueError):
                return 0
    return 0


@register.filter
def net_points(summary):
    """Points left after removing TWB from a CPCe summary total."""
    if not summary:
        return 0
    if isinstance(summary, dict):
        total = summary.get('total_points')
    else:
        total = getattr(summary, 'total_points', None)
    if total in (None, ''):
        total = sum(int(row.get('points') or 0) for row in _cpce_rows(summary))
    try:
        return int(total) - twb_points(summary)
    except (TypeError, ValueError):
        return 0