"""Close gaps between stored boundaries so each level tiles its parent."""

import shapely
import numpy as np
from shapely.geometry import MultiPolygon, Polygon, mapping, shape
from shapely.ops import unary_union

from django.core.management.base import BaseCommand
from django.db import transaction

from reeftrack_app.geoutils import MAX_POINTS, MAX_POLYS, centroid_of, simplify_geom
from reeftrack_app.models import Barangay, Municipality, Province
from reeftrack_app.management.commands.rebuild_boundaries import polygonal


def load(model):
    rows = []
    for row in model.objects.only('id', 'name', 'boundary'):
        if not row.boundary:
            continue
        geom = shape(row.boundary)
        if not geom.is_valid:
            geom = shapely.make_valid(geom)
        geom = polygonal(geom)
        if geom is None or geom.is_empty:
            continue
        rows.append([row, geom, False])
    return rows


def owner(piece, geoms, tree, nearest=False):
    """Index of the neighbour sharing the longest border with ``piece``."""
    shared = tree.query(piece.boundary, predicate='intersects')
    best = None
    best_len = 0.0
    for i in shared:
        i = int(i)
        try:
            length = piece.intersection(geoms[i]).length
        except shapely.errors.GEOSException:
            continue
        if length > best_len:
            best, best_len = i, length
    if best is not None or not nearest:
        return best
    return int(np.argmin([geom.distance(piece) for geom in geoms]))


def fill(geoms, parent, blockers=(), nearest=False):
    """Extend neighbours over the holes/gaps inside ``parent``.

    ``blockers`` are geometries outside the group that already cover part of
    the parent (neighbouring provinces' shapes), so no overlap is created.
    """
    covered = unary_union(list(geoms) + list(blockers))
    gaps = parent.difference(covered)
    pieces = [p for p in shapely.get_parts(gaps) if p.geom_type == 'Polygon'
              and p.area > 0]
    if not pieces:
        return 0, 0, 0.0
    tree = shapely.STRtree(geoms)
    added = 0.0
    filled = 0
    for piece in pieces:
        i = owner(piece, geoms, tree, nearest)
        if i is None:
            continue
        merged = polygonal(unary_union([geoms[i], piece]))
        if merged is None:
            continue
        geoms[i] = merged
        added += piece.area
        filled += 1
    return filled, len(pieces) - filled, added


class Command(BaseCommand):
    help = 'Fill gaps so provinces, municipalities and barangays tile their parents'

    def add_arguments(self, parser):
        parser.add_argument('--levels', default='province,municipality,barangay')
        parser.add_argument('--dry-run', action='store_true')

    def say(self, message, **kwargs):
        self.stdout.write(message, **kwargs)

    def save(self, model, level, rows, dry):
        changed = [row for row, geom, touched in rows if touched]
        for row, geom, touched in rows:
            if not touched:
                continue
            data = mapping(geom)
            try:
                row.latitude, row.longitude = centroid_of(data)
            except (ValueError, KeyError, TypeError):
                continue
            row.boundary = data
            row.boundary_simple = simplify_geom(
                data, MAX_POINTS[level], MAX_POLYS[level])
        batch = []
        for row in changed:
            batch.append(row)
            if len(batch) >= 200:
                if not dry:
                    with transaction.atomic():
                        model.objects.bulk_update(
                            batch, ['boundary', 'boundary_simple', 'latitude', 'longitude'],
                            batch_size=200)
                batch = []
        if batch and not dry:
            with transaction.atomic():
                model.objects.bulk_update(
                    batch, ['boundary', 'boundary_simple', 'latitude', 'longitude'],
                    batch_size=200)
        return len(changed)

    def handle(self, *args, **opts):
        dry = opts['dry_run']
        levels = {x.strip() for x in (opts['levels'] or '').split(',') if x.strip()}

        provinces = []
        if 'province' in levels:
            provinces = load(Province)
            self.say(f'province: {len(provinces)} shapes')
            geoms = [entry[1] for entry in provinces]
            country = unary_union(geoms)
            holes = [Polygon(ring) for part in shapely.get_parts(country)
                     if part.geom_type == 'Polygon' for ring in part.interiors]
            holes = [h for h in holes if h.area > 0]
            tree = shapely.STRtree(geoms)
            for hole in holes:
                i = owner(hole, geoms, tree)
                if i is None:
                    continue
                merged = polygonal(unary_union([geoms[i], hole]))
                if merged is None:
                    continue
                geoms[i] = merged
                provinces[i][1] = merged
                provinces[i][2] = True
            self.say(f'  filled {len(holes)} holes')
            self.say(f'province: {self.save(Province, "province", provinces, dry)} updated')

        if 'municipality' in levels:
            provinces = provinces or load(Province)
            prov_by_id = {entry[0].id: entry[1] for entry in provinces}
            rows = load(Municipality)
            groups = {}
            for entry in rows:
                groups.setdefault(entry[0].province_id, []).append(entry)
            all_geoms = [entry[1] for entry in rows]
            all_tree = shapely.STRtree(all_geoms)
            total = 0.0
            count = 0
            skipped = 0
            for prov_id, members in groups.items():
                parent = prov_by_id.get(prov_id)
                if parent is None:
                    continue
                geoms = [entry[1] for entry in members]
                own = {id(g) for g in geoms}
                blockers = [all_geoms[int(i)]
                            for i in all_tree.query(shapely.box(*parent.bounds), predicate='intersects')
                            if id(all_geoms[int(i)]) not in own]
                pieces, skip, added = fill(geoms, parent, blockers)
                for (entry, geom) in zip(members, geoms):
                    if geom is not entry[1]:
                        entry[1] = geom
                        entry[2] = True
                count += pieces
                skipped += skip
                total += added
            self.say(f'municipality: filled {count} gap pieces '
                     f'({total * 11000:,.0f} km2 approx), {skipped} covered elsewhere')
            self.say(f'municipality: {self.save(Municipality, "municipality", rows, dry)} updated')

        if 'barangay' in levels:
            munis = load(Municipality)
            muni_by_id = {entry[0].id: entry[1] for entry in munis}
            rows = []
            groups = {}
            for row in Barangay.objects.only('id', 'name', 'boundary', 'municipality_id'):
                if not row.boundary:
                    continue
                geom = shape(row.boundary)
                if not geom.is_valid:
                    geom = shapely.make_valid(geom)
                geom = polygonal(geom)
                if geom is None or geom.is_empty:
                    continue
                groups.setdefault(row.municipality_id, []).append([row, geom, False])
            count = 0
            area = 0.0
            failed = 0
            for muni_id, members in groups.items():
                parent = muni_by_id.get(muni_id)
                if parent is None:
                    continue
                for entry in members:
                    clipped = None
                    for candidate in (entry[1], shapely.set_precision(entry[1], 1e-7)):
                        try:
                            clipped = polygonal(candidate.intersection(parent))
                        except shapely.errors.GEOSException:
                            clipped = None
                        if clipped is not None and not clipped.is_empty:
                            break
                    if clipped is not None and not clipped.is_empty:
                        if not clipped.equals(entry[1]):
                            entry[1] = clipped
                            entry[2] = True
                geoms = [entry[1] for entry in members]
                try:
                    pieces, skip, added = fill(geoms, parent, nearest=True)
                except shapely.errors.GEOSException:
                    failed += 1
                    continue
                for (entry, geom) in zip(members, geoms):
                    if geom is not entry[1]:
                        entry[1] = geom
                        entry[2] = True
                count += pieces
                area += added
            if failed:
                self.say(f'  skipped {failed} municipalities with invalid geometry')
            for members in groups.values():
                rows.extend(members)
            self.say(f'barangay: filled {count} gap pieces '
                     f'({area * 11000:,.0f} km2 approx)')
            self.say(f'barangay: {self.save(Barangay, "barangay", rows, dry)} updated')
