"""Import nationwide Philippine location boundaries from the PSA/PSGC 2023
hierarchical GeoJSON set into Province / Municipality / Barangay.

Source folder (default):
    C:\\Users\\MY PC\\Downloads\\barangay-boundaries-2023-10-24-hierarchical

Behaviour
---------
* Hierarchy is Province -> Municipality -> Barangay (province is the top level).
* Cities/municipalities are spread across several files and are merged.
* Areas with no province (NCR, City of Isabela, BARMM Special Geographic Area)
  get synthesised "pseudo provinces" so the parent FK is always satisfied.
* Rows are upserted by ``psgc_code`` first, then adopted by normalised name +
  parent so existing manually-entered rows (with linked assessments) are
  updated in place instead of duplicated.
* ``--levels`` lets you import one layer at a time; ``--limit`` caps the
  barangay pass for quick tests; ``--dry-run`` reports without writing.
"""
import io
import json
import os
import re

from django.core.management.base import BaseCommand
from django.db import transaction

from reeftrack_app.models import Barangay, Municipality, Province

DEFAULT_BASE = r'C:\Users\MY PC\Downloads\barangay-boundaries-2023-10-24-hierarchical'

MUNI_FILES = [
    'municipalities.geojson',
    'component_cities.geojson',
    'highly_urbanized_cities.geojson',
    'independent_component_cities.geojson',
    'special_geographic_areas.geojson',
]

NCR_PCODE = 'PH13'
ISABELA_PCODE = 'PH09097'
SGA_PCODE = 'PH19099'

PSEUDO_PROVINCES = {
    NCR_PCODE: ('Metro Manila', '1300000000'),
    ISABELA_PCODE: ('City of Isabela', '0990100000'),
    SGA_PCODE: ('Special Geographic Area', '1999900000'),
}


def norm_name(name):
    if not name:
        return ''
    s = re.sub(r'\(.*?\)', '', name)
    s = s.lower().replace('.', ' ')
    s = re.sub(r'\b(city|municipality|of|pob)\b', ' ', s)
    s = re.sub(r'[^a-z0-9]+', ' ', s)
    return ' '.join(s.split())


def derive_psgc(pcode):
    if not pcode:
        return None
    digits = ''.join(ch for ch in pcode if ch.isdigit())
    if not digits:
        return None
    return digits.ljust(10, '0')[:10]


def feature_psgc(props, pcode_key):
    code = (props.get('psgc_code') or '').strip()
    if len(code) == 10:
        return code
    return derive_psgc(props.get(pcode_key))


def _ring_centroid(ring):
    n = len(ring)
    if n < 3:
        return 0.0, 0.0, 0.0
    a = cx = cy = 0.0
    for i in range(n - 1):
        x0, y0 = ring[i][0], ring[i][1]
        x1, y1 = ring[i + 1][0], ring[i + 1][1]
        cross = x0 * y1 - x1 * y0
        a += cross
        cx += (x0 + x1) * cross
        cy += (y0 + y1) * cross
    a *= 0.5
    if a == 0:
        return 0.0, 0.0, 0.0
    return cx / (6 * a), cy / (6 * a), abs(a)


def geom_centroid(geom):
    """Return (lat, lng) area-weighted centroid for a GeoJSON Polygon/MultiPolygon."""
    if not geom:
        return None, None
    if geom.get('type') == 'Polygon':
        polys = [geom.get('coordinates')]
    elif geom.get('type') == 'MultiPolygon':
        polys = geom.get('coordinates')
    else:
        return None, None
    wx = wy = wsum = 0.0
    fallback = None
    for poly in polys or []:
        if not poly:
            continue
        for ri, ring in enumerate(poly):
            cx, cy, area = _ring_centroid(ring)
            if fallback is None and ring:
                fallback = (ring[0][1], ring[0][0])
            if ri == 0 and area > 0:
                wx += cx * area
                wy += cy * area
                wsum += area
    if wsum > 0:
        return wy / wsum, wx / wsum
    return fallback if fallback else (None, None)


def merge_geoms(geoms):
    out = []
    for g in geoms:
        if not g:
            continue
        if g.get('type') == 'Polygon':
            out.append(g['coordinates'])
        elif g.get('type') == 'MultiPolygon':
            out.extend(g['coordinates'])
    if not out:
        return None
    return {'type': 'MultiPolygon', 'coordinates': out}


class Command(BaseCommand):
    help = 'Import nationwide PH province/municipality/barangay boundaries from GeoJSON'

    def add_arguments(self, parser):
        parser.add_argument('--base', default=DEFAULT_BASE)
        parser.add_argument('--levels', default='provinces,municipalities,barangays')
        parser.add_argument('--limit', type=int, default=0,
                            help='Only import the first N barangays (testing)')
        parser.add_argument('--dry-run', action='store_true')

    def handle(self, *args, **opts):
        base = opts['base']
        levels = {x.strip() for x in opts['levels'].split(',') if x.strip()}
        dry = opts['dry_run']
        limit = opts['limit']

        if not os.path.isdir(base):
            self.stderr.write(self.style.ERROR(f'Base folder not found: {base}'))
            return

        self.base = base
        self.regions = self._load('regions.geojson')
        self.provinces = self._load('provinces.geojson')

        if 'provinces' in levels:
            self._import_provinces(dry)
        else:
            self._ensure_province_maps()

        if 'municipalities' in levels:
            self._import_municipalities(dry)
        else:
            self._ensure_muni_maps()

        if 'barangays' in levels:
            self._import_barangays(dry, limit)

    # ------------------------------------------------------------------ utils
    def _load(self, fn):
        path = os.path.join(self.base, fn)
        if not os.path.exists(path):
            self.stderr.write(self.style.WARNING(f'Missing file: {fn}'))
            return []
        with io.open(path, 'r', encoding='utf-8') as f:
            return json.load(f)['features']

    def _load_all_muni_features(self):
        feats = []
        for fn in MUNI_FILES:
            feats.extend(self._load(fn))
        return feats

    def _province_defs(self):
        """Return list of dicts (psgc, name, adm, geom) for real + pseudo provinces."""
        defs = []
        for f in self.provinces:
            p = f['properties']
            defs.append({
                'psgc': feature_psgc(p, 'ADM2_PCODE'),
                'name': p.get('psgc_name') or p.get('ADM2_EN'),
                'adm': p.get('ADM2_PCODE'),
                'geom': f.get('geometry'),
            })

        muni_feats = self._load_all_muni_features()

        def province_level_geom(adm2):
            for f in muni_feats:
                p = f['properties']
                if p.get('ADM2_PCODE') == adm2 and not p.get('ADM3_PCODE'):
                    return f.get('geometry')
            return None

        # Metro Manila -> use the NCR region polygon
        ncr_geom = None
        for f in self.regions:
            if f['properties'].get('ADM1_PCODE') == NCR_PCODE:
                ncr_geom = f.get('geometry')
                break
        name, code = PSEUDO_PROVINCES[NCR_PCODE]
        defs.append({'psgc': code, 'name': name, 'adm': NCR_PCODE, 'geom': ncr_geom})

        # City of Isabela -> its province-level ICC feature
        name, code = PSEUDO_PROVINCES[ISABELA_PCODE]
        defs.append({'psgc': code, 'name': name, 'adm': ISABELA_PCODE,
                     'geom': province_level_geom(ISABELA_PCODE)})

        # Special Geographic Area -> province-level feature, else merge members
        sga_geom = province_level_geom(SGA_PCODE)
        if sga_geom is None:
            sga_geom = merge_geoms([f.get('geometry') for f in
                                    self._load_all_muni_features()
                                    if f['properties'].get('ADM2_PCODE') == SGA_PCODE])
        name, code = PSEUDO_PROVINCES[SGA_PCODE]
        defs.append({'psgc': code, 'name': name, 'adm': SGA_PCODE, 'geom': sga_geom})
        return defs

    # -------------------------------------------------------------- provinces
    def _ensure_province_maps(self):
        self.prov_by_psgc = {p.psgc_code: p for p in Province.objects.exclude(psgc_code=None)}
        self.prov_adm = {d['adm']: d['psgc'] for d in self._province_defs()}

    def _import_provinces(self, dry):
        defs = self._province_defs()
        existing_psgc = {p.psgc_code: p for p in Province.objects.exclude(psgc_code=None)}
        existing_by_name = {}
        for p in Province.objects.filter(psgc_code__isnull=True):
            existing_by_name.setdefault(norm_name(p.name), p)

        created = adopted = updated = 0
        self.prov_by_psgc = {}
        for d in defs:
            if not d['psgc'] or not d['name']:
                continue
            lat, lng = geom_centroid(d['geom'])
            obj = existing_psgc.get(d['psgc'])
            if obj is None:
                obj = existing_by_name.pop(norm_name(d['name']), None)
                if obj is not None:
                    adopted += 1
                    if norm_name(obj.name) != norm_name(d['name']):
                        obj.name = d['name']
                else:
                    obj = Province(name=d['name'])
                    created += 1
            else:
                updated += 1
            obj.psgc_code = d['psgc']
            obj.latitude = lat
            obj.longitude = lng
            obj.boundary = d['geom']
            obj.is_active = True
            if not dry:
                obj.save()
            self.prov_by_psgc[d['psgc']] = obj
        self.prov_adm = {d['adm']: d['psgc'] for d in defs}
        self.stdout.write(self.style.SUCCESS(
            f'Provinces: {len(defs)} total | created={created} adopted={adopted} updated={updated}'
            + (' (dry-run)' if dry else '')))

    # ---------------------------------------------------------- municipalities
    def _resolve_province_psgc(self, props):
        adm2 = props.get('ADM2_PCODE')
        if adm2 in self.prov_adm:
            return self.prov_adm[adm2]
        if props.get('ADM1_PCODE') == NCR_PCODE:
            return PSEUDO_PROVINCES[NCR_PCODE][1]
        if adm2 in PSEUDO_PROVINCES:
            return PSEUDO_PROVINCES[adm2][1]
        return None

    def _muni_defs(self):
        """Unique cities/munis keyed by psgc_code, aggregating every ADM3_PCODE
        that refers to them (handles the Maguindanao split, HUCs, etc.)."""
        defs = {}
        for f in self._load_all_muni_features():
            p = f['properties']
            a3 = p.get('ADM3_PCODE')
            if not a3:
                continue
            psgc = feature_psgc(p, 'ADM3_PCODE')
            name = p.get('psgc_name') or p.get('ADM3_EN')
            pprov = self._resolve_province_psgc(p)
            if not psgc or not name or not pprov:
                continue
            if psgc not in defs:
                defs[psgc] = {'psgc': psgc, 'name': name, 'prov': pprov,
                              'geom': f.get('geometry'), 'adms': []}
            defs[psgc]['adms'].append(a3)
        return list(defs.values())

    def _ensure_muni_maps(self):
        self.muni_by_psgc = {m.psgc_code: m for m in Municipality.objects.exclude(psgc_code=None)}
        self.muni_psgc = set(self.muni_by_psgc)
        self.muni_by_adm = {}
        for d in self._muni_defs():
            obj = self.muni_by_psgc.get(d['psgc'])
            if obj is None:
                continue
            for adm in d['adms']:
                self.muni_by_adm[adm] = obj

    def _import_municipalities(self, dry):
        defs = self._muni_defs()
        existing_by_psgc = {m.psgc_code: m for m in Municipality.objects.exclude(psgc_code=None)}
        existing_by_key = {}
        existing_keys = set()
        for m in Municipality.objects.all().only('province_id', 'name'):
            k = (m.province_id, (m.name or '').strip())
            existing_keys.add(k)
            if not m.psgc_code:
                existing_by_key.setdefault((norm_name(m.name), m.province_id), m)

        prov_adm_to_obj = self.prov_by_psgc
        used_keys = set()
        created = adopted = updated = skipped = 0
        self.muni_by_psgc = {}
        self.muni_by_adm = {}
        for d in defs:
            prov = prov_adm_to_obj.get(d['prov'])
            if prov is None:
                skipped += 1
                continue
            lat, lng = geom_centroid(d['geom'])
            obj = existing_by_psgc.get(d['psgc'])
            if obj is None:
                key = (prov.pk, d['name'].strip())
                obj = existing_by_key.pop((norm_name(d['name']), prov.pk), None)
                if obj is not None:
                    adopted += 1
                    used_keys.add(key)
                elif key in existing_keys or key in used_keys:
                    skipped += 1
                    continue
                else:
                    obj = Municipality(name=d['name'], province=prov)
                    created += 1
                    used_keys.add(key)
            else:
                updated += 1
                obj.province = prov
            obj.psgc_code = d['psgc']
            obj.latitude = lat
            obj.longitude = lng
            obj.boundary = d['geom']
            obj.is_active = True
            if not dry:
                obj.save()
            self.muni_by_psgc[d['psgc']] = obj
            for adm in d['adms']:
                self.muni_by_adm[adm] = obj
        self.muni_psgc = set(self.muni_by_psgc)
        self.stdout.write(self.style.SUCCESS(
            f'Municipalities/cities: {len(defs)} total | created={created} adopted={adopted} '
            f'updated={updated} skipped={skipped}' + (' (dry-run)' if dry else '')))

    # -------------------------------------------------------------- barangays
    def _barangay_defs(self, limit):
        """Unique barangays keyed by psgc_code. Parent is resolved via the raw
        ADM3_PCODE (reliable join key); when a barangay appears under multiple
        ADM3 parents we prefer the one whose municipality psgc prefix matches."""
        feats = self._load('barangays.geojson')
        groups = {}
        for f in feats:
            p = f['properties']
            psgc = feature_psgc(p, 'ADM4_PCODE')
            adm3 = p.get('ADM3_PCODE')
            name = p.get('psgc_name') or p.get('ADM4_EN')
            if not psgc or not adm3 or not name:
                continue
            groups.setdefault(psgc, []).append((adm3, name, f.get('geometry')))

        result = []
        dups = 0
        for psgc, cands in groups.items():
            if len(cands) > 1:
                dups += 1
                pick = None
                for adm3, name, geom in cands:
                    muni = self.muni_by_adm.get(adm3)
                    if muni is not None and (muni.psgc_code or '')[:7] == psgc[:7]:
                        pick = (adm3, name, geom)
                        break
                if pick is None:
                    pick = cands[0]
            else:
                pick = cands[0]
            result.append((psgc,) + pick)
        if limit:
            result = result[:limit]
        return result, dups

    def _import_barangays(self, dry, limit):
        defs, dups = self._barangay_defs(limit)
        existing_psgc = {b.psgc_code: b for b in Barangay.objects.exclude(psgc_code=None)}
        existing_by_key = {}
        existing_keys = set()
        for b in Barangay.objects.all().only('municipality_id', 'name'):
            k = (b.municipality_id, (b.name or '').strip())
            existing_keys.add(k)
            if not b.psgc_code:
                existing_by_key.setdefault((norm_name(b.name), b.municipality_id), b)

        muni_by_adm = self.muni_by_adm
        pending = []
        used_keys = set()
        created = adopted = updated = skipped = 0

        def flush():
            if pending and not dry:
                Barangay.objects.bulk_create(pending, batch_size=1000)
            pending.clear()

        with transaction.atomic():
            for psgc, adm3, name, geom in defs:
                muni = muni_by_adm.get(adm3)
                if muni is None:
                    skipped += 1
                    continue
                key = (muni.pk, name.strip())
                lat, lng = geom_centroid(geom)
                obj = existing_psgc.get(psgc)
                if obj is not None:
                    updated += 1
                    obj.municipality = muni
                    obj.latitude, obj.longitude, obj.boundary = lat, lng, geom
                    if not dry:
                        obj.save()
                    used_keys.add(key)
                    continue
                obj = existing_by_key.pop((norm_name(name), muni.pk), None)
                if obj is not None:
                    adopted += 1
                    obj.psgc_code = psgc
                    obj.latitude = lat
                    obj.longitude = lng
                    obj.boundary = geom
                    obj.is_active = True
                    if not dry:
                        obj.save()
                    used_keys.add(key)
                    continue
                if key in existing_keys or key in used_keys:
                    skipped += 1
                    continue
                pending.append(Barangay(
                    name=name, municipality=muni, psgc_code=psgc,
                    latitude=lat, longitude=lng, boundary=geom, is_active=True))
                used_keys.add(key)
                created += 1
                if len(pending) >= 1000:
                    flush()
            flush()

        self.stdout.write(self.style.SUCCESS(
            f'Barangays: {len(defs)} total | created={created} adopted={adopted} '
            f'updated={updated} skipped={skipped} deduped={dups}'
            + (' (dry-run)' if dry else '')))
