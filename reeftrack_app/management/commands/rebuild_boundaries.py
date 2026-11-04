"""Rebuild the location hierarchy from the barangay layer.

Barangay polygons are clipped against each other so that no two features
cover the same ground, then municipalities and provinces are rebuilt as the
union of their barangays.  The result is one internally consistent dataset:
province > municipality > barangay boundaries nest exactly and the map fills
no longer overlap.

Priorities during clipping (first wins, the other loses the shared area):

1. barangays imported from the new source file (features listed in
   ``--barangays``), preferred over rows still on the legacy COD geometry;
2. lower PSGC code.

Usage::

    manage.py rebuild_boundaries --barangays C:\\path\\barangays.geojson
"""

import json
import os
import time

import numpy as np
import shapely
from shapely.geometry import MultiPolygon, Polygon, mapping, shape
from shapely.ops import unary_union

from django.core.management.base import BaseCommand
from django.db import transaction

from reeftrack_app.geoutils import MAX_POINTS, MAX_POLYS, centroid_of, simplify_geom
from reeftrack_app.models import Barangay, Municipality, Province

KM2 = 111.32 * 110.574
MIN_OVERLAP_KM2 = 0.002


def polygonal(geom):
    """Return ``geom`` as a Polygon/MultiPolygon (dropping line/point noise)."""
    if geom is None or geom.is_empty:
        return None
    kind = geom.geom_type
    if kind in ('Polygon', 'MultiPolygon'):
        return geom
    parts = [p for p in shapely.get_parts(geom)
             if p.geom_type == 'Polygon' and not p.is_empty]
    if not parts:
        return None
    return parts[0] if len(parts) == 1 else MultiPolygon(parts)


def area_km2(geom):
    if geom is None or geom.is_empty:
        return 0.0
    return geom.area * KM2 * np.cos(np.radians(geom.centroid.y))


class Command(BaseCommand):
    help = 'Clip barangay overlaps and rebuild municipality/province boundaries.'

    def add_arguments(self, parser):
        parser.add_argument('--barangays', default=None,
                            help='barangays.geojson used to recognise new geometry')
        parser.add_argument('--levels', default='barangay,municipality,province',
                            help='comma separated levels to write')
        parser.add_argument('--dry-run', action='store_true')

    def say(self, message, **kwargs):
        self.stdout.write(message, **kwargs)
        self.stdout.flush()

    def handle(self, *args, **opts):
        levels = {name.strip() for name in opts['levels'].split(',') if name.strip()}
        dry = opts['dry_run']
        started = time.time()

        imported_codes = set()
        path = opts['barangays']
        if path:
            if not os.path.exists(path):
                raise SystemExit(f'File not found: {path}')
            self.say(f'  reading {path} ...')
            with open(path, encoding='utf-8-sig') as handle:
                features = json.load(handle).get('features') or []
            for feature in features:
                code = ((feature.get('properties') or {}).get('psgc_code') or '').strip()
                if code:
                    imported_codes.add(code)
            self.say(f'  {len(imported_codes)} imported barangay codes')

        # ------------------------------------------------------------------
        # load and index barangay geometry
        # ------------------------------------------------------------------
        rows = list(Barangay.objects.only(
            'id', 'name', 'psgc_code', 'municipality_id', 'boundary'))
        geoms = []
        meta = []
        for row in rows:
            if not row.boundary:
                continue
            geom = shape(row.boundary)
            if not geom.is_valid:
                geom = shapely.make_valid(geom)
            geom = polygonal(geom)
            if geom is None or geom.is_empty:
                continue
            geoms.append(geom)
            meta.append(row)
        self.say(f'  {len(geoms)} / {len(rows)} barangays with geometry')
        if not geoms:
            return

        tree = shapely.STRtree(geoms)
        pairs = tree.query(geoms, predicate='intersects')
        left, right = pairs[0], pairs[1]
        keep = left < right
        left, right = left[keep], right[keep]

        array = np.array(geoms, dtype=object)
        overlap = shapely.area(shapely.intersection(array[left], array[right]))
        lat = np.array([geoms[int(i)].centroid.y for i in left])
        overlap_km2 = overlap * KM2 * np.cos(np.radians(lat))
        big = overlap_km2 > MIN_OVERLAP_KM2
        left, right = left[big], right[big]
        self.say(f'  {len(left)} overlapping pairs ({overlap_km2[big].sum():,.1f} km2)')

        neighbours = {}
        for i, j in zip(left, right):
            neighbours.setdefault(int(i), set()).add(int(j))
            neighbours.setdefault(int(j), set()).add(int(i))

        # ------------------------------------------------------------------
        # clip: earlier polygons keep the disputed area
        # ------------------------------------------------------------------
        def priority(index):
            row = meta[index]
            is_imported = row.psgc_code in imported_codes
            return (0 if is_imported else 1, row.psgc_code or '')

        settled = {}
        clipped = {}
        order = sorted(range(len(geoms)), key=priority)
        started_clip = time.time()
        for done, index in enumerate(order, 1):
            geom = geoms[index]
            winners = [settled[j] for j in neighbours.get(index, ())
                       if j in settled and settled[j] is not None]
            if winners:
                other = unary_union(winners)
                if geom.intersects(other):
                    geom = geom.difference(other)
                    if not geom.is_valid:
                        geom = shapely.make_valid(geom)
                    geom = polygonal(geom)
                    if geom is None:
                        geom = Polygon()
            settled[index] = geom
            clipped[index] = geom
            if done % 5000 == 0:
                self.say(f'  ... {done}/{len(order)}', ending='\r')
        self.say(f'  clipped in {time.time() - started_clip:.1f}s')

        emptied = [meta[i] for i, g in clipped.items()
                   if g is None or g.is_empty or area_km2(g) < 0.01]
        if emptied:
            self.say(f'  {len(emptied)} barangays fully covered by a neighbour: '
                     + ', '.join(f'{r.name} [{r.psgc_code}]' for r in emptied[:6]))

        def is_valid(data):
            try:
                return shape(data).is_valid
            except Exception:
                return False

        def payload(geom, level, fallback=None):
            """(boundary, boundary_simple, lat, lng); boundary is None if empty."""
            geom = polygonal(geom)
            if geom is None or geom.is_empty:
                source = fallback if fallback is not None else geom
                try:
                    lat, lng = centroid_of(mapping(source))
                except (ValueError, KeyError, TypeError):
                    lat, lng = None, None
                return None, None, lat, lng
            data = mapping(geom)
            try:
                lat, lng = centroid_of(data)
            except (ValueError, KeyError, TypeError):
                return None, None, None, None
            simple = simplify_geom(data, MAX_POINTS[level], MAX_POLYS[level])
            if not is_valid(simple):
                # clipping can leave self-touching rings; snap them to a grid
                snapped = polygonal(shapely.set_precision(geom, 1e-6))
                if snapped is not None and not snapped.is_empty:
                    candidate = mapping(snapped)
                    simple = simplify_geom(candidate, MAX_POINTS[level], MAX_POLYS[level])
                    if is_valid(simple):
                        data = candidate
                    else:
                        simple = candidate
            return data, simple, lat, lng

        def write(model, level, updates):
            written = 0
            batch = []
            for obj, values in updates:
                if values is None:
                    continue
                obj.boundary, obj.boundary_simple, obj.latitude, obj.longitude = values
                batch.append(obj)
                if len(batch) >= 200:
                    if not dry:
                        with transaction.atomic():
                            model.objects.bulk_update(
                                batch, ['boundary', 'boundary_simple',
                                        'latitude', 'longitude'], batch_size=200)
                    written += len(batch)
                    batch = []
            if batch:
                if not dry:
                    with transaction.atomic():
                        model.objects.bulk_update(
                            batch, ['boundary', 'boundary_simple',
                                    'latitude', 'longitude'], batch_size=200)
                written += len(batch)
            self.say(f'  {level}: {written} boundaries rebuilt'
                     f'{" (dry run)" if dry else ""}')

        # ------------------------------------------------------------------
        # barangays
        # ------------------------------------------------------------------
        if 'barangay' in levels:
            updates = [(meta[i], payload(clipped[i], 'barangay', geoms[i]))
                       for i in range(len(geoms))]
            write(Barangay, 'barangay', updates)

        # ------------------------------------------------------------------
        # municipalities = union of their barangays
        # ------------------------------------------------------------------
        muni_geoms = {}
        if 'municipality' in levels or 'province' in levels:
            grouped = {}
            for i, row in enumerate(meta):
                grouped.setdefault(row.municipality_id, []).append(clipped[i])
            munis = list(Municipality.objects.only('id', 'name', 'province_id'))
            for muni in munis:
                parts = [g for g in grouped.get(muni.id, []) if g is not None and not g.is_empty]
                if not parts:
                    continue
                merged = polygonal(unary_union(parts))
                if merged is None or merged.is_empty:
                    continue
                muni_geoms[muni.id] = merged
        if 'municipality' in levels:
            updates = [(muni, payload(muni_geoms[muni.id], 'municipality'))
                       for muni in munis if muni.id in muni_geoms]
            write(Municipality, 'municipality', updates)

        # ------------------------------------------------------------------
        # provinces = union of their municipalities
        # ------------------------------------------------------------------
        if 'province' in levels:
            grouped = {}
            for muni in munis:
                geom = muni_geoms.get(muni.id)
                if geom is not None:
                    grouped.setdefault(muni.province_id, []).append(geom)
            provinces = list(Province.objects.only('id', 'name'))
            updates = []
            for prov in provinces:
                parts = grouped.get(prov.id) or []
                if not parts:
                    continue
                merged = polygonal(unary_union(parts))
                if merged is None or merged.is_empty:
                    continue
                updates.append((prov, payload(merged, 'province')))
            write(Province, 'province', updates)

        self.say(f'Done in {time.time() - started:.1f}s'
                 + (' (dry run - nothing written)' if dry else ''))
