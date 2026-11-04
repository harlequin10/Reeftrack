"""Precompute simplified (decimated) location boundaries for map/list views.

Full-resolution ``boundary`` GeoJSON is very large (the nationwide municipal
set alone is ~560 MB of JSON). Rendering that in list/overview maps is far too
heavy, so this command stores a vertex-decimated copy in ``boundary_simple``
which map/list endpoints serve instead. Single-location detail views keep
using the full ``boundary``.

Usage::

    python manage.py simplify_location_boundaries                 # all levels
    python manage.py simplify_location_boundaries --level province
    python manage.py simplify_location_boundaries --province 2    # one province's kids
"""
from django.core.management.base import BaseCommand
from django.db import transaction

from reeftrack_app.geoutils import MAX_POINTS, MAX_POLYS, simplify_geom
from reeftrack_app.models import Barangay, Municipality, Province


def _size(obj):
    if obj is None:
        return 0
    import json
    return len(json.dumps(obj))


class Command(BaseCommand):
    help = "Precompute simplified boundaries (boundary_simple) for provinces/municipalities/barangays."

    def add_arguments(self, parser):
        parser.add_argument('--level', choices=['province', 'municipality', 'barangay', 'all'],
                            default='all')
        parser.add_argument('--province', type=int, default=None,
                            help="Only process a single province (its municipalities+barangays).")
        parser.add_argument('--force', action='store_true',
                            help="Recompute even where boundary_simple is already set.")

    def handle(self, *args, **opts):
        level = opts['level']
        force = opts['force']
        prov_id = opts['province']

        levels = ['province', 'municipality', 'barangay'] if level == 'all' else [level]
        for lvl in levels:
            self._run_level(lvl, prov_id, force)

    def _run_level(self, lvl, prov_id, force):
        if lvl == 'province':
            qs = Province.objects.all()
            if prov_id is not None:
                qs = qs.filter(id=prov_id)
        elif lvl == 'municipality':
            qs = Municipality.objects.all()
            if prov_id is not None:
                qs = qs.filter(province_id=prov_id)
        else:
            qs = Barangay.objects.all()
            if prov_id is not None:
                qs = qs.filter(municipality__province_id=prov_id)

        if not force:
            qs = qs.filter(boundary_simple__isnull=True)

        max_pts = MAX_POINTS[lvl]
        max_polys = MAX_POLYS[lvl]
        total = qs.count()
        self.stdout.write(f"[{lvl}] {total} rows to simplify (max_pts={max_pts}, max_polys={max_polys})")

        done = 0
        saved_before = 0
        saved_after = 0
        batch = []
        for obj in qs.only('id', 'boundary').iterator(chunk_size=200):
            before = _size(obj.boundary)
            if before == 0:
                continue
            simple = simplify_geom(obj.boundary, max_pts, max_polys)
            after = _size(simple)
            obj.boundary_simple = simple
            saved_before += before
            saved_after += after
            batch.append(obj)
            done += 1
            if len(batch) >= 200:
                with transaction.atomic():
                    self._bulk(batch, lvl)
                batch = []
                self.stdout.write(f"  ... {done}/{total}", ending='\r')
        if batch:
            with transaction.atomic():
                self._bulk(batch, lvl)
        ratio = (saved_after / saved_before * 100) if saved_before else 0
        self.stdout.write(
            f"[{lvl}] done: {done} rows, {saved_before/1e6:.1f} MB -> {saved_after/1e6:.1f} MB ({ratio:.1f}%)"
        )

    def _bulk(self, batch, lvl):
        if lvl == 'province':
            Province.objects.bulk_update(batch, ['boundary_simple'], batch_size=200)
        elif lvl == 'municipality':
            Municipality.objects.bulk_update(batch, ['boundary_simple'], batch_size=200)
        else:
            Barangay.objects.bulk_update(batch, ['boundary_simple'], batch_size=200)
