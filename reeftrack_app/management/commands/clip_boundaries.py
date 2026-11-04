"""Remove overlaps between the stored municipality/province polygons.

Unlike :mod:`rebuild_boundaries` this keeps the source (file) shapes and only
trims the shared edges, so outlines stay smooth instead of being assembled
from barangay fragments.

Feature rows that are not part of the source file (e.g. Metro Manila, the HUC
cities) were derived from barangay unions; ``--close`` fills the hairline gaps
between those fragments and drops insignificant slivers.

Usage::

    manage.py clip_boundaries --levels municipality,province \\
        --municipalities C:\\path\\municipalities.geojson \\
        --provinces C:\\path\\provinces.geojson
"""

import json
import os
import time

import numpy as np
import shapely
from shapely.geometry import MultiPolygon, mapping, shape
from shapely.ops import unary_union

from django.core.management.base import BaseCommand
from django.db import transaction

from reeftrack_app.geoutils import MAX_POINTS, MAX_POLYS, centroid_of, simplify_geom
from reeftrack_app.management.commands.rebuild_boundaries import (
    KM2, MIN_OVERLAP_KM2, area_km2, polygonal,
)
from reeftrack_app.models import Barangay, Municipality, Province

MODELS = {
    'barangay': (Barangay, 'ADM4_PCODE', 'ADM4_EN'),
    'municipality': (Municipality, 'ADM3_PCODE', 'ADM3_EN'),
    'province': (Province, 'ADM2_PCODE', 'ADM2_EN'),
}


def pcode_to_psgc(pcode):
    digits = ''.join(ch for ch in (pcode or '') if ch.isdigit())
    if len(digits) == 5:
        return digits + '00000'
    if len(digits) == 7:
        return digits + '000'
    if len(digits) == 10:
        return digits
    return None


class Command(BaseCommand):
    help = 'Trim overlaps between stored municipality/province polygons.'

    def add_arguments(self, parser):
        parser.add_argument('--levels', default='municipality,province')
        parser.add_argument('--barangays', default=None)
        parser.add_argument('--municipalities', default=None)
        parser.add_argument('--provinces', default=None)
        parser.add_argument('--close', type=float, default=25.0,
                            help='metres used to close gaps in derived shapes (0 = off)')
        parser.add_argument('--dry-run', action='store_true')

    def say(self, message, **kwargs):
        self.stdout.write(message, **kwargs)
        self.stdout.flush()

    def source_codes(self, path, code_key):
        if not path or not os.path.exists(path):
            return set()
        with open(path, encoding='utf-8-sig') as handle:
            features = json.load(handle).get('features') or []
        codes = set()
        for feature in features:
            props = feature.get('properties') or {}
            code = pcode_to_psgc(props.get(code_key))
            if code:
                codes.add(code)
            psgc = (props.get('psgc_code') or '').strip()
            if psgc:
                codes.add(psgc)
        return codes

    def handle(self, *args, **opts):
        levels = {name.strip() for name in opts['levels'].split(',') if name.strip()}
        files = {
            'barangay': self.source_codes(opts['barangays'], 'ADM4_PCODE'),
            'municipality': self.source_codes(opts['municipalities'], 'ADM3_PCODE'),
            'province': self.source_codes(opts['provinces'], 'ADM2_PCODE'),
        }
        for level in ('barangay', 'municipality', 'province'):
            if level in levels:
                self.trim(level, files[level], 0 if level == 'barangay' else opts['close'],
                          opts['dry_run'])

    def trim(self, level, imported, close_m, dry):
        model = MODELS[level][0]
        rows = list(model.objects.only('id', 'name', 'psgc_code', 'boundary'))
        entries = []
        for row in rows:
            if not row.boundary:
                continue
            geom = shape(row.boundary)
            if not geom.is_valid:
                geom = shapely.make_valid(geom)
            geom = polygonal(geom)
            if geom is None or geom.is_empty:
                continue
            entries.append([row, geom])

        # close hairline gaps in shapes assembled from barangay fragments
        closed = 0
        if close_m:
            delta = close_m / 111_320.0
            for entry in entries:
                row, geom = entry
                if row.psgc_code in imported or geom.geom_type == 'Polygon':
                    continue
                filled = polygonal(geom.buffer(delta, join_style=2).buffer(-delta, join_style=2))
                if filled is None or filled.is_empty:
                    continue
                total = filled.area
                parts = [p for p in shapely.get_parts(filled)
                         if p.geom_type == 'Polygon' and p.area >= total * 0.002]
                if parts:
                    entry[1] = parts[0] if len(parts) == 1 else MultiPolygon(parts)
                    closed += 1
        if closed:
            self.say(f'  {level}: closed gaps in {closed} derived shapes')

        geoms = [entry[1] for entry in entries]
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
        self.say(f'  {level}: {len(left)} overlapping pairs ({overlap_km2[big].sum():,.1f} km2)')

        neighbours = {}
        for i, j in zip(left, right):
            neighbours.setdefault(int(i), set()).add(int(j))
            neighbours.setdefault(int(j), set()).add(int(i))

        def priority(index):
            row = entries[index][0]
            return (0 if row.psgc_code in imported else 1, row.psgc_code or '')

        settled = {}
        written = 0
        batch = []
        for index in sorted(range(len(entries)), key=priority):
            geom = entries[index][1]
            winners = [settled[j] for j in neighbours.get(index, ())
                       if j in settled and settled[j] is not None]
            if winners:
                geom = geom.difference(unary_union(winners))
                if not geom.is_valid:
                    geom = shapely.make_valid(geom)
                geom = polygonal(geom)
                if geom is None or geom.is_empty:
                    geom = entries[index][1]
            settled[index] = geom
            row = entries[index][0]
            data = mapping(geom)
            try:
                row.latitude, row.longitude = centroid_of(data)
            except (ValueError, KeyError, TypeError):
                continue
            row.boundary = data
            row.boundary_simple = simplify_geom(
                data, MAX_POINTS[level], MAX_POLYS[level])
            batch.append(row)
            if len(batch) >= 200:
                if not dry:
                    with transaction.atomic():
                        model.objects.bulk_update(
                            batch, ['boundary', 'boundary_simple', 'latitude', 'longitude'],
                            batch_size=200)
                written += len(batch)
                batch = []
        if batch:
            if not dry:
                with transaction.atomic():
                    model.objects.bulk_update(
                        batch, ['boundary', 'boundary_simple', 'latitude', 'longitude'],
                        batch_size=200)
            written += len(batch)
        self.say(f'  {level}: {written} polygons written'
                 f'{" (dry run)" if dry else ""}')
