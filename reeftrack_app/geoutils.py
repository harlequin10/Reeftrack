"""GeoJSON helpers: parsing/validation for admin boundary input and
vertex-simplification for lightweight map/list output.

Full-resolution COD boundaries are very large (hundreds of MB nationwide), so
list/overview maps serve a Douglas-Peucker simplified copy stored in
``boundary_simple`` while single-location detail views keep the full
``boundary``.
"""
import json
import math
from decimal import Decimal, InvalidOperation


# ==================== INPUT PARSING / VALIDATION ====================

def parse_decimal(value, label='Value'):
    """Parse ``value`` into a ``Decimal`` or raise ``ValueError(label message)``."""
    try:
        result = Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f'{label} must be a valid number.')
    if not result.is_finite():
        raise ValueError(f'{label} must be a valid number.')
    return result


def _polygons_of(geom):
    gtype = (geom or {}).get('type')
    if gtype == 'Polygon':
        return [geom.get('coordinates')]
    if gtype == 'MultiPolygon':
        return geom.get('coordinates') or []
    return []


def _ring_area(ring):
    if not isinstance(ring, list) or len(ring) < 3:
        return 0.0
    area = 0.0
    for i in range(len(ring) - 1):
        x1, y1 = ring[i][0], ring[i][1]
        x2, y2 = ring[i + 1][0], ring[i + 1][1]
        area += x1 * y2 - x2 * y1
    return abs(area) / 2.0


def centroid_of(geom):
    """Return the ``(latitude, longitude)`` for a Point/Polygon/MultiPolygon.

    Uses the area-weighted centroid of the largest outer ring (falling back to
    the vertex average for degenerate rings). Raises ``ValueError`` when there
    are no usable coordinates.
    """
    gtype = (geom or {}).get('type')
    if gtype == 'Point':
        coords = geom.get('coordinates') or []
        if len(coords) < 2:
            raise ValueError('Point geometry has no coordinates.')
        return coords[1], coords[0]

    polys = _polygons_of(geom)
    if not polys:
        raise ValueError('Geometry has no coordinates.')

    ring = max(polys, key=lambda poly: _ring_area(poly[0] if poly else []))[0]
    sx = sy = 0.0
    n = 0
    for p in ring:
        sx += p[0]
        sy += p[1]
        n += 1
    if n == 0:
        raise ValueError('Geometry has no coordinates.')

    a = cx = cy = 0.0
    for i in range(len(ring) - 1):
        x0, y0 = ring[i][0], ring[i][1]
        x1, y1 = ring[i + 1][0], ring[i + 1][1]
        cross = x0 * y1 - x1 * y0
        a += cross
        cx += (x0 + x1) * cross
        cy += (y0 + y1) * cross
    a *= 0.5
    if a == 0:
        return round(sy / n, 8), round(sx / n, 8)
    return round(cy / (6 * a), 8), round(cx / (6 * a), 8)


def _as_geometry(data):
    """Unwrap a Feature / FeatureCollection into a single geometry dict."""
    if not isinstance(data, dict):
        raise ValueError('Boundary is not valid GeoJSON.')
    gtype = data.get('type')

    if gtype == 'Feature':
        geom = data.get('geometry')
        if not isinstance(geom, dict):
            raise ValueError('Feature has no geometry.')
        return geom

    if gtype == 'FeatureCollection':
        polys = []
        for feature in data.get('features') or []:
            geom = (feature or {}).get('geometry') or {}
            ft = geom.get('type')
            if ft == 'Polygon':
                polys.append(geom.get('coordinates'))
            elif ft == 'MultiPolygon':
                polys.extend(geom.get('coordinates') or [])
        if not polys:
            raise ValueError('FeatureCollection contains no polygon geometry.')
        return {'type': 'MultiPolygon', 'coordinates': polys}

    return data


def _validate_polygon(geom):
    gtype = geom.get('type')
    if gtype not in ('Polygon', 'MultiPolygon'):
        raise ValueError('Boundary must be a Polygon or MultiPolygon.')
    polys = _polygons_of(geom)
    if not polys:
        raise ValueError('Boundary has no coordinates.')
    for poly in polys:
        if not poly or not isinstance(poly[0], list):
            raise ValueError('Boundary has an invalid ring.')
        if len(poly[0]) < 3:
            raise ValueError('Boundary ring needs at least 3 points.')
    return geom


def _close_rings(geom):
    """Ensure every ring is closed (first == last)."""
    def close(ring):
        if ring and ring[0] != ring[-1]:
            return ring + [ring[0]]
        return ring

    gtype = geom.get('type')
    if gtype == 'Polygon':
        return {'type': 'Polygon', 'coordinates': [close(r) for r in geom['coordinates']]}
    if gtype == 'MultiPolygon':
        return {'type': 'MultiPolygon',
                'coordinates': [[close(r) for r in poly] for poly in geom['coordinates']]}
    return geom


def parse_manual_polygon(text):
    """Parse a pasted/drawn Polygon or MultiPolygon JSON string.

    Returns the (ring-closed) geometry dict or raises ``ValueError``.
    """
    if not text or not str(text).strip():
        raise ValueError('No boundary was provided.')
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        raise ValueError('Boundary is not valid JSON.')
    if isinstance(data, dict) and data.get('type') == 'Point':
        raise ValueError('Boundary must be a Polygon or MultiPolygon.')
    geom = _as_geometry(data)
    _validate_polygon(geom)
    return _close_rings(geom)


def parse_geometry_file(uploaded_file):
    """Read an uploaded GeoJSON file and return ``(geometry, latitude, longitude)``.

    Raises ``ValueError`` on any parse/validation failure.
    """
    try:
        raw = uploaded_file.read()
    except Exception:
        raise ValueError('Could not read the uploaded file.')
    if isinstance(raw, bytes):
        try:
            raw = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            raw = raw.decode('utf-8', errors='replace')
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        raise ValueError('File is not valid JSON/GeoJSON.')

    geom = _as_geometry(data)
    if geom.get('type') == 'Point':
        coords = geom.get('coordinates') or []
        if len(coords) < 2:
            raise ValueError('Point geometry has no coordinates.')
        return geom, coords[1], coords[0]

    _validate_polygon(geom)
    geom = _close_rings(geom)
    lat, lng = centroid_of(geom)
    return geom, lat, lng


# ==================== SIMPLIFICATION (map/list output) ====================

MAX_POINTS = {
    'province': 800,
    'municipality': 500,
    'barangay': 300,
}
MAX_POLYS = {
    'province': 20,
    'municipality': 10,
    'barangay': 6,
}


def _dp_ring(ring, tol):
    """Douglas-Peucker: drop vertices without letting the outline drift.

    Uniform sampling (taking every n-th vertex) wrecks coastal outlines - a
    chord across a bay can cut kilometres off the real boundary.  DP keeps the
    vertices that matter and bounds the error to ``tol`` (degrees).
    """
    if not isinstance(ring, list) or len(ring) <= 4:
        return ring
    open_ring = ring if ring[0] == ring[-1] else list(ring) + [ring[0]]
    size = len(open_ring)
    keep = [False] * size
    keep[0] = keep[-1] = True
    tol2 = tol * tol
    stack = [(0, size - 1)]
    while stack:
        i, j = stack.pop()
        if j <= i + 1:
            continue
        ax, ay = open_ring[i][0], open_ring[i][1]
        bx, by = open_ring[j][0], open_ring[j][1]
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        best = -1.0
        idx = -1
        for k in range(i + 1, j):
            px, py = open_ring[k][0], open_ring[k][1]
            if l2 <= 0.0:
                dist = (px - ax) ** 2 + (py - ay) ** 2
            else:
                t = ((px - ax) * dx + (py - ay) * dy) / l2
                if t < 0.0:
                    t = 0.0
                elif t > 1.0:
                    t = 1.0
                qx, qy = ax + t * dx, ay + t * dy
                dist = (px - qx) ** 2 + (py - qy) ** 2
            if dist > best:
                best = dist
                idx = k
        if idx > 0 and best > tol2:
            keep[idx] = True
            stack.append((i, idx))
            stack.append((idx, j))
    out = [open_ring[k] for k in range(size) if keep[k]]
    return out if len(out) >= 4 else ring


def _simplify_ring(ring, budget):
    """Simplest ring within ``budget`` vertices, keeping the outline accurate."""
    if not isinstance(ring, list) or len(ring) <= budget:
        return ring
    xs = [p[0] for p in ring]
    ys = [p[1] for p in ring]
    span = max(max(xs) - min(xs), max(ys) - min(ys)) or 1e-9
    low = span / len(ring) * 0.5
    high = low
    out = _dp_ring(ring, high)
    for _ in range(14):
        if len(out) <= budget or high >= span:
            break
        low = high
        high *= 2.0
        out = _dp_ring(ring, high)
    if len(out) > budget:
        step = max(1, math.ceil(len(out) / budget))
        out = out[::step]
        if out[-1] != ring[-1]:
            out = out + [ring[-1]]
        if out[0] != out[-1]:
            out = out + [out[0]]
        return out
    for _ in range(6):
        mid = (low + high) / 2.0
        if mid <= low:
            break
        cand = _dp_ring(ring, mid)
        if len(cand) <= budget:
            high, out = mid, cand
        else:
            low = mid
    return out


def _prune_polys(polys, max_polys, area_ratio=0.995):
    """Keep the largest polygons until they cover ``area_ratio`` of total area."""
    if len(polys) <= 1:
        return polys
    areas = [_ring_area(p[0]) for p in polys]
    total = sum(areas)
    if total <= 0:
        return polys[:max_polys]
    order = sorted(range(len(polys)), key=lambda i: -areas[i])
    keep = []
    cum = 0.0
    for i in order:
        if len(keep) >= max_polys:
            break
        keep.append(i)
        cum += areas[i]
        if cum / total >= area_ratio:
            break
    keep.sort()
    return [polys[i] for i in keep]


def simplify_geom(geom, max_pts, max_polys=None):
    """Decimate/prune a GeoJSON Polygon/MultiPolygon for lightweight display."""
    if not geom:
        return geom
    gtype = geom.get('type')
    if gtype == 'Point':
        return geom
    coords = geom.get('coordinates')
    if not coords:
        return geom

    if gtype == 'Polygon':
        polys = [coords]
    elif gtype == 'MultiPolygon':
        polys = coords
    else:
        return geom

    if max_polys is not None:
        polys = _prune_polys(polys, max_polys)

    total = sum(len(r) for poly in polys for r in poly if isinstance(r, list))
    budget_total = int(max_pts)

    def _simp_ring(r):
        if total <= budget_total:
            return r
        share = max(12, int(round(budget_total * len(r) / total)))
        return _simplify_ring(r, share)

    decimated = [[_simp_ring(r) for r in poly] for poly in polys]
    decimated = [[[[round(p[0], 6), round(p[1], 6)] for p in r] for r in poly] for poly in decimated]

    if gtype == 'Polygon':
        return {'type': 'Polygon', 'coordinates': decimated[0]}
    return {'type': 'MultiPolygon', 'coordinates': decimated}


def level_of(obj):
    name = obj.__class__.__name__.lower()
    return name if name in MAX_POINTS else None


def apply_boundary_simple(obj):
    """Recompute ``obj.boundary_simple`` from ``obj.boundary`` for its level."""
    lvl = level_of(obj)
    if lvl is None:
        return
    obj.boundary_simple = simplify_geom(obj.boundary, MAX_POINTS[lvl], MAX_POLYS[lvl])
