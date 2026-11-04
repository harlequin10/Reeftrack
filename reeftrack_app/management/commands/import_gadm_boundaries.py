"""Re-import location boundaries from GADM/PSGC-matched GeoJSON files.

The original nationwide import used the PSA/PSA-COD administrative boundary
pack, whose polygons are noticeably off in a number of places. This command
replaces every stored boundary (and the derived centroid / simplified copy)
with geometry from a GADM boundary set that has been matched to PSGC codes.

Matching is deliberately conservative, in three passes so that a greedy
assignment can never steal a better candidate from another row:

1. PSGC code match **and** agreeing name / parent
2. PSGC code match alone (largest polygon wins)
3. name match inside the same province / municipality

Rows that cannot be matched keep their existing boundary, so a partial file
never wipes data.

Usage::

    python manage.py import_gadm_boundaries --dry-run
    python manage.py import_gadm_boundaries \\
        --provinces "C:/path/provinces.geojson" \\
        --municipalities "C:/path/municipalities.geojson" \\
        --barangays "C:/path/barangays.geojson"
"""
import json
import os
import re
import unicodedata
from collections import defaultdict

from django.core.management.base import BaseCommand
from django.db import transaction

from reeftrack_app.geoutils import MAX_POINTS, MAX_POLYS, centroid_of, simplify_geom
from reeftrack_app.models import Barangay, Municipality, Province


# Synthetic provinces in the system (no PSGC province row) mapped to the
# GADM region/district codes that hold their member municipalities.
SYNTHETIC_PROVINCES = {
    '1300000000': {'name': 'Metro Manila', 'adm1': 'PH13'},
    '0990100000': {'name': 'City of Isabela', 'adm1': 'PH09901'},
    '1999900000': {'name': 'Special Geographic Area', 'adm1': 'PH19999'},
}


def norm_name(value):
    """Lowercase, strip accents and punctuation for name comparison."""
    text = unicodedata.normalize('NFKD', value or '')
    text = text.encode('ascii', 'ignore').decode('ascii').lower()
    text = re.sub(r'[^a-z0-9]+', ' ', text)
    return re.sub(r'\s+', ' ', text).strip()


def loose_name(value):
    """Normalised name with parentheticals and administrative prefixes removed."""
    text = re.sub(r'\s*\([^)]*\)', ' ', value or '')
    text = norm_name(text)
    text = re.sub(r'^(city|municipality|town|province) of ', '', text)
    return text.strip()


def pcode_to_psgc(pcode):
    """PSGC 10-digit code from a GADM PCODE (``PH0102801`` -> ``0102801000``).

    The PCODE is the reliable key: the files' ``psgc_code``/``psgc_name``
    fields are unreliable where the publisher's match was fuzzy.
    """
    digits = re.sub(r'\D', '', pcode or '')
    if len(digits) == 5:
        return digits + '00000'
    if len(digits) == 7:
        return digits + '000'
    if len(digits) == 10:
        return digits
    return None


def core_name(value):
    """Name with administrative filler words removed ("City of X" == "X City")."""
    text = loose_name(value)
    tokens = [t for t in text.split(' ') if t not in ('city', 'of', 'town', 'municipality')]
    return ' '.join(tokens)


def feature_names(props, adm_key):
    """Name carried by the geometry itself (``ADM*_EN``).

    The publisher's ``psgc_name`` is not used: it is shifted in places (it can
    label a polygon with its neighbour's name), while ``ADM*_EN`` always
    describes the polygon it is attached to.
    """
    name = (props.get(adm_key) or '').strip()
    if not name:
        name = (props.get('psgc_name') or '').strip()
    return [name] if name else []


def feature_area(feature):
    """Rough polygon area used only to break ties between candidates."""
    props = feature.get('properties') or {}
    area = props.get('Shape_Area')
    try:
        if area is not None:
            return float(area)
    except (TypeError, ValueError):
        pass
    geom = feature.get('geometry') or {}
    coords = geom.get('coordinates') or []
    polys = [coords] if geom.get('type') == 'Polygon' else coords
    total = 0.0
    for poly in polys:
        ring = (poly or [None])[0]
        if not ring or len(ring) < 3:
            continue
        acc = 0.0
        for i in range(len(ring) - 1):
            x1, y1 = ring[i][0], ring[i][1]
            x2, y2 = ring[i + 1][0], ring[i + 1][1]
            acc += x1 * y2 - x2 * y1
        total += abs(acc) / 2.0
    return total


class FeatureIndex:
    """Index file features by PSGC code and by (parent, name)."""

    def __init__(self, features, adm_key, parent_of, code_key):
        self.features = features
        self.parent_of = parent_of
        self._names = {}
        self._loose = {}
        self._core = {}
        self._area = {}
        self.by_code = defaultdict(list)
        self.by_name = defaultdict(list)
        self.by_core = defaultdict(list)
        for feature in features:
            props = feature.get('properties') or {}
            code = pcode_to_psgc(props.get(code_key)) or \
                (props.get('psgc_code') or '').strip()
            if code:
                self.by_code[code].append(feature)
            parent = parent_of(props)
            for name in feature_names(props, adm_key):
                self._names[id(feature)] = self._names.get(id(feature), set()) | {norm_name(name)}
                self._loose[id(feature)] = self._loose.get(id(feature), set()) | {loose_name(name)}
                self._core[id(feature)] = self._core.get(id(feature), set()) | {core_name(name)}
                self.by_name[(parent, norm_name(name))].append(feature)
                self.by_name[(parent, loose_name(name))].append(feature)
                self.by_core[(parent, core_name(name))].append(feature)
            self._area[id(feature)] = feature_area(feature)

    def names(self, feature):
        return self._names.get(id(feature), set())

    def loose(self, feature):
        return self._loose.get(id(feature), set())

    def core(self, feature):
        return self._core.get(id(feature), set())

    def area(self, feature):
        return self._area.get(id(feature), 0.0)

    def code_matches(self, code):
        return self.by_code.get(code, [])

    def name_matches(self, parent, name):
        return self.by_name.get((parent, norm_name(name)), []) + \
            self.by_name.get((parent, loose_name(name)), []) + \
            self.by_core.get((parent, core_name(name)), [])

    def name_score(self, row_name, feature):
        """3 = exact, 2 = loose, 1 = core ("City of X" == "X City"), 0 = no match."""
        if norm_name(row_name) in self.names(feature):
            return 3
        if loose_name(row_name) in self.loose(feature):
            return 2
        if core_name(row_name) in self.core(feature):
            return 1
        return 0


class BaseImportCommand(BaseCommand):
    """Shared matching/writing helpers for the GADM boundary import."""

    def say(self, message, **kwargs):
        self.stdout.write(message, **kwargs)
        self.stdout.flush()

    def load_features(self, path):
        if not path:
            return []
        if not os.path.exists(path):
            raise SystemExit(f'File not found: {path}')
        self.say(f'  reading {path} ...')
        with open(path, encoding='utf-8-sig') as handle:
            data = json.load(handle)
        return data.get('features') or []

    def best_code_match(self, index, code, parent, row_name, used, strict=True):
        """Best unused feature carrying ``code`` (optionally only in ``parent``)."""
        cands = [c for c in index.code_matches(code) if id(c) not in used]
        if strict:
            cands = [c for c in cands
                     if index.parent_of(c.get('properties') or {}) == parent]
        if not cands:
            return None
        return max(cands, key=lambda c: (index.name_score(row_name, c), index.area(c)))

    def apply(self, model, level, matches, dry_run):
        """Write boundary / boundary_simple / centroid for matched rows."""
        max_pts = MAX_POINTS[level]
        max_polys = MAX_POLYS[level]
        total = len(matches)
        written = 0
        batch = []
        for obj, feature in matches:
            geom = (feature or {}).get('geometry')
            if not geom:
                continue
            try:
                lat, lng = centroid_of(geom)
            except ValueError:
                continue
            obj.boundary = geom
            obj.boundary_simple = simplify_geom(geom, max_pts, max_polys)
            obj.latitude = lat
            obj.longitude = lng
            batch.append(obj)
            if len(batch) >= 200:
                if not dry_run:
                    with transaction.atomic():
                        model.objects.bulk_update(
                            batch, ['boundary', 'boundary_simple', 'latitude', 'longitude'],
                            batch_size=200)
                written += len(batch)
                batch = []
                self.say(f'  ... {written}/{total}', ending='\r')
        if batch:
            if not dry_run:
                with transaction.atomic():
                    model.objects.bulk_update(
                        batch, ['boundary', 'boundary_simple', 'latitude', 'longitude'],
                        batch_size=200)
            written += len(batch)
        self.say(f'  {level}: {written} boundaries updated'
                          f'{" (dry run)" if dry_run else ""}')


class Command(BaseImportCommand):
    help = "Replace stored location boundaries with GADM/PSGC-matched geometry."

    def add_arguments(self, parser):
        parser.add_argument('--provinces', default=None, help='provinces.geojson')
        parser.add_argument('--municipalities', default=None, help='municipalities.geojson')
        parser.add_argument('--barangays', default=None, help='barangays.geojson')
        parser.add_argument('--levels', default='province,municipality,barangay',
                            help='Comma separated subset of levels to import.')
        parser.add_argument('--dry-run', action='store_true',
                            help='Report the match without writing anything.')

    def handle(self, *args, **opts):
        dry = opts['dry_run']
        levels = {x.strip() for x in (opts['levels'] or '').split(',') if x.strip()}

        prov_features = self.load_features(opts['provinces']) if 'province' in levels else []
        muni_features = self.load_features(opts['municipalities']) if 'municipality' in levels else []
        brgy_features = self.load_features(opts['barangays']) if 'barangay' in levels else []

        if not (prov_features or muni_features or brgy_features):
            raise SystemExit('No level selected or no files given.')

        # ------------------------------------------------------------------
        # provinces
        # ------------------------------------------------------------------
        prov_by_code = {}
        adm2_to_prov = {}
        if prov_features:
            self.say(f'[province] {len(prov_features)} features')
            prov_rows = list(Province.objects.only('id', 'psgc_code', 'name'))
            prov_by_code = {p.psgc_code: p for p in prov_rows}
            for feature in prov_features:
                props = feature.get('properties') or {}
                code = (props.get('psgc_code') or '').strip()
                adm2 = props.get('ADM2_PCODE')
                if code and adm2:
                    adm2_to_prov[adm2] = code

            index = FeatureIndex(prov_features, 'ADM2_EN', lambda p: None, 'ADM2_PCODE')
            used = set()
            matches = []
            unmatched = []

            # pass 1 - PCODE-derived PSGC code
            pending = []
            for row in prov_rows:
                feature = self.best_code_match(
                    index, (row.psgc_code or '').strip(), None, row.name, used)
                if feature is None:
                    pending.append(row)
                else:
                    used.add(id(feature))
                    matches.append((row, feature))
            by_code = len(matches)

            # pass 2 - name only
            still = []
            for row in pending:
                candidates = [c for c in index.name_matches(None, row.name)
                              if id(c) not in used]
                if not candidates:
                    still.append(row)
                    continue
                best = max(candidates, key=lambda c: (index.name_score(row.name, c),
                                                      index.area(c)))
                used.add(id(best))
                matches.append((row, best))

            unmatched = still
            self.say(f'  matched {len(matches)} / {len(prov_rows)} provinces'
                     f' (by code: {by_code}, by name: {len(matches) - by_code})')
            if unmatched:
                names = ', '.join(f'{r.name} [{r.psgc_code}]' for r in unmatched[:8])
                self.say(f'  no GADM boundary for {len(unmatched)}: {names}')
            self.apply(Province, 'province', matches, dry)

        # ------------------------------------------------------------------
        # municipalities
        # ------------------------------------------------------------------
        adm2_to_db_prov = {}
        for adm2, code in adm2_to_prov.items():
            if code in prov_by_code:
                adm2_to_db_prov[adm2] = prov_by_code[code].psgc_code
        # synthetic provinces: fall back on the GADM region code / name
        syn_by_adm1 = {v['adm1']: k for k, v in SYNTHETIC_PROVINCES.items()}
        db_prov_names = {}
        for code, prov in prov_by_code.items():
            db_prov_names[norm_name(prov.name)] = code
            db_prov_names[loose_name(prov.name)] = code

        def muni_parent(props):
            adm2 = props.get('ADM2_PCODE')
            if adm2 in adm2_to_db_prov:
                return adm2_to_db_prov[adm2]
            adm1 = props.get('ADM1_PCODE')
            if adm1 in syn_by_adm1:
                return syn_by_adm1[adm1]
            raw = props.get('ADM2_EN') or ''
            base = re.sub(r'\s*\([^)]*\)', ' ', raw)
            for key in (norm_name(raw), norm_name(base), loose_name(raw), core_name(raw)):
                if key in db_prov_names:
                    return db_prov_names[key]
            return None

        adm3_to_muni = {}
        if muni_features:
            self.say(f'[municipality] {len(muni_features)} features')
            muni_rows = list(Municipality.objects.only('id', 'psgc_code', 'name', 'province_id'))
            prov_code_by_id = {p.id: p.psgc_code
                               for p in Province.objects.only('id', 'psgc_code')}
            prov_name_by_id = {p.id: p.name
                               for p in Province.objects.only('id', 'name')}
            index = FeatureIndex(muni_features, 'ADM3_EN', muni_parent, 'ADM3_PCODE')
            used = set()
            matches = []
            unmatched = []

            pending = []
            for row in muni_rows:
                parent = prov_code_by_id.get(row.province_id)
                feature = self.best_code_match(
                    index, (row.psgc_code or '').strip(), parent, row.name, used)
                if feature is None:
                    pending.append(row)
                else:
                    used.add(id(feature))
                    matches.append((row, feature))
            by_code = len(matches)

            still = []
            for row in pending:
                parent = prov_code_by_id.get(row.province_id)
                feature = self.best_code_match(
                    index, (row.psgc_code or '').strip(), parent, row.name, used,
                    strict=False)
                if feature is None:
                    still.append(row)
                    continue
                used.add(id(feature))
                matches.append((row, feature))

            final = []
            for row in still:
                parent = prov_code_by_id.get(row.province_id)
                candidates = [c for c in index.name_matches(parent, row.name) if id(c) not in used]
                if not candidates:
                    final.append(row)
                    continue
                best = max(candidates, key=lambda c: (index.name_score(row.name, c),
                                                      index.area(c)))
                used.add(id(best))
                matches.append((row, best))

            unmatched = final
            for row, feature in matches:
                adm3 = (feature.get('properties') or {}).get('ADM3_PCODE')
                if adm3:
                    adm3_to_muni.setdefault(adm3, []).append(row)

            self.say(f'  matched {len(matches)} / {len(muni_rows)} municipalities'
                     f' (by code: {by_code}, by name: {len(matches) - by_code})')
            if unmatched:
                names = ', '.join(f'{r.name} [{prov_name_by_id.get(r.province_id)}]'
                                  for r in unmatched[:8])
                self.say(f'  no GADM boundary for {len(unmatched)}: {names}')
            self.apply(Municipality, 'municipality', matches, dry)

        # ------------------------------------------------------------------
        # barangays
        # ------------------------------------------------------------------
        if brgy_features:
            self.say(f'[barangay] {len(brgy_features)} features')
            muni_by_id = {m.id: m for m in Municipality.objects.only('id', 'name')}
            muni_id_by_code = {m.psgc_code: m.id
                               for m in Municipality.objects.only('id', 'psgc_code')}

            # HUC cities are absent from municipalities.geojson, so their barangay
            # features carry a foreign ADM3 code and are indexed under parent=None.
            # Map the bare ADM3 name to the DB municipality so they can be matched.
            muni_id_by_name = {}
            muni_id_by_loose = {}
            muni_id_by_core = {}
            for m in Municipality.objects.only('id', 'name'):
                muni_id_by_name.setdefault(norm_name(m.name), m.id)
                muni_id_by_loose.setdefault(loose_name(m.name), m.id)
                muni_id_by_core.setdefault(core_name(m.name), m.id)

            def muni_id_from_adm3_name(adm3_name):
                if not adm3_name:
                    return None
                return (muni_id_by_name.get(norm_name(adm3_name)) or
                        muni_id_by_loose.get(loose_name(adm3_name)) or
                        muni_id_by_core.get(core_name(adm3_name)))

            def brgy_parent(props):
                adm3 = props.get('ADM3_PCODE')
                rows = adm3_to_muni.get(adm3) or []
                if rows:
                    return rows[0].id
                code = pcode_to_psgc(adm3)
                if code and code in muni_id_by_code:
                    return muni_id_by_code[code]
                return muni_id_from_adm3_name(props.get('ADM3_EN'))

            index = FeatureIndex(brgy_features, 'ADM4_EN', brgy_parent, 'psgc_code')
            used = set()
            matches = []
            brgy_rows = Barangay.objects.only(
                'id', 'psgc_code', 'name', 'municipality_id').iterator(chunk_size=2000)
            pending = []
            for row in brgy_rows:
                feature = self.best_code_match(
                    index, (row.psgc_code or '').strip(), row.municipality_id,
                    row.name, used)
                if feature is None:
                    pending.append(row)
                else:
                    used.add(id(feature))
                    matches.append((row, feature))
            by_code = len(matches)

            still = []
            for row in pending:
                feature = self.best_code_match(
                    index, (row.psgc_code or '').strip(), row.municipality_id,
                    row.name, used, strict=False)
                if feature is None:
                    still.append(row)
                    continue
                used.add(id(feature))
                matches.append((row, feature))

            final = []
            for row in still:
                candidates = [c for c in index.name_matches(row.municipality_id, row.name)
                              if id(c) not in used]
                if not candidates:
                    # HUC barangays are indexed under parent=None
                    candidates = [c for c in index.name_matches(None, row.name)
                                  if id(c) not in used]
                if not candidates:
                    final.append(row)
                    continue
                best = max(candidates, key=lambda c: (index.name_score(row.name, c),
                                                      index.area(c)))
                if index.name_score(row.name, best) < 2:
                    final.append(row)
                    continue
                used.add(id(best))
                matches.append((row, best))

            unmatched = final
            self.say(f'  matched {len(matches)} / '
                     f'{len(matches) + len(unmatched)} barangays'
                     f' (by code: {by_code}, by name: {len(matches) - by_code})')
            if unmatched:
                names = ', '.join(
                    f'{r.name} [{muni_by_id[r.municipality_id].name}]' for r in unmatched[:8])
                self.say(f'  no GADM boundary for {len(unmatched)}: {names}')
            self.apply(Barangay, 'barangay', matches, dry)

        self.say('Done.' + (' (dry run - nothing written)' if dry else ''))
