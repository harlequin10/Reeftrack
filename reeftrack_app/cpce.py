"""CPCe (Coral Point Count with Excel extensions) workbook parsing.

Parses the per-transect "RESULTS SUMMARY CHART" sheet that CPCe exports, which
contains a major-category breakdown (CORAL / ALGAE / ABIOTIC / ...) and a list of
individual categories (including hard-coral species) with point counts and percent
cover.

The mapping below resolves each species' CPCe code (e.g. "DIP") to a family
(e.g. "FAVIIDAE") so the system can store a ``major_category`` for every species.
"""
import openpyxl

# CPCe category code -> family (major_category) mapping.
CODE_FAMILY = {
    # Acroporidae
    'ACB': 'ACROPORIDAE', 'ACC': 'ACROPORIDAE', 'ACD': 'ACROPORIDAE',
    'ACH': 'ACROPORIDAE', 'ACT': 'ACROPORIDAE', 'ACR': 'ACROPORIDAE',
    'AST': 'ACROPORIDAE', 'ISO': 'ACROPORIDAE',
    'MONTB': 'ACROPORIDAE', 'MONTE': 'ACROPORIDAE', 'MONTF': 'ACROPORIDAE',
    # Agariciidae
    'COE': 'AGARICIIDAE', 'LEPS': 'AGARICIIDAE', 'LEPT': 'AGARICIIDAE',
    'PACE': 'AGARICIIDAE', 'PACF': 'AGARICIIDAE', 'PAV': 'AGARICIIDAE',
    # Dendrophylliidae
    'TURB': 'DENDROPHYLLIIDAE',
    # Euphylliidae
    'BUB': 'EUPHYLLIIDAE', 'EUP': 'EUPHYLLIIDAE',
    # Faviidae / Merulinidae (treated as FAVIIDAE for compatibility)
    'CAU': 'FAVIIDAE', 'CYP': 'FAVIIDAE', 'DIP': 'FAVIIDAE',
    'ECHI': 'FAVIIDAE', 'FAV': 'FAVIIDAE', 'FVI': 'FAVIIDAE',
    'GONIA': 'FAVIIDAE', 'LEPA': 'FAVIIDAE', 'MON': 'FAVIIDAE',
    'OULA': 'FAVIIDAE', 'OULO': 'FAVIIDAE', 'PLAT': 'FAVIIDAE',
    'HYD': 'FAVIIDAE',
    # Fungiidae
    'AF': 'FUNGIIDAE', 'CMR': 'FUNGIIDAE', 'FOT': 'FUNGIIDAE',
    # Merulinidae
    'MER': 'MERULINIDAE',
    # Mussidae
    'ACAN': 'MUSSIDAE', 'LOB': 'MUSSIDAE', 'SYM': 'MUSSIDAE',
    # Pectiniidae / Lobophylliidae
    'ECHY': 'PECTINIIDAE', 'MYC': 'PECTINIIDAE', 'OXY': 'PECTINIIDAE',
    'PEC': 'PECTINIIDAE',
    # Pocilloporidae
    'POC': 'POCILLOPORIDAE', 'SER': 'POCILLOPORIDAE', 'STY': 'POCILLOPORIDAE',
    # Poritidae
    'GONIO': 'PORITIDAE', 'PORB': 'PORITIDAE', 'PORE': 'PORITIDAE',
    'PORM': 'PORITIDAE',
    # Siderastreidae
    'COS': 'SIDERASTREIDAE',
    # Oculinidae
    'GAL': 'OCULINIDAE',
    # Non-scleractinian
    'HEL': 'NON-SCLERACTINIAN CORALS', 'MILL': 'NON-SCLERACTINIAN CORALS',
    'TUBI': 'NON-SCLERACTINIAN CORALS',
    # Other corals with no specific genus
    'CB': 'OTHER CORALS WITH NO SPECIFIC GENUS',
    'CE': 'OTHER CORALS WITH NO SPECIFIC GENUS',
    'CF': 'OTHER CORALS WITH NO SPECIFIC GENUS',
    'CM': 'OTHER CORALS WITH NO SPECIFIC GENUS',
    'CSM': 'OTHER CORALS WITH NO SPECIFIC GENUS',
}

# Major-category names CPCe prints in the left "RESULTS SUMMARY CHART" table.
MAJOR_KEYS = (
    'CORAL (HC)', 'ALGAE ASSEMBLAGE (AA)', 'ABIOTIC (AB)', 'MACROALGAE (MA)',
    'HALIMEDA (HA)', 'OTHER BIOTA (OB)', 'TAPE, SHADOW, BLOCKS, IND (TWB)',
)


def _cell(row, idx):
    return row[idx] if len(row) > idx else None


def _code_of(name):
    """Extract the parenthetical code from a CPCe category name, e.g. 'DIP'."""
    if not name:
        return None
    if '(' in name and ')' in name:
        return name[name.rindex('(') + 1:name.rindex(')')].strip().upper()
    return None


def _has_summary(ws):
    """Return True when this sheet contains the CPCe RESULTS SUMMARY CHART."""
    try:
        for row in ws.iter_rows(min_row=1, max_row=60, max_col=1, values_only=True):
            if row and str(row[0]).strip() == 'RESULTS SUMMARY CHART':
                return True
    except Exception:
        pass
    return False


def _transect_sheet(wb, transect_number=None):
    """Pick the sheet that holds the transect's RESULTS SUMMARY CHART.

    A transect normally has its own workbook, so the summary sheet is chosen by
    its content rather than by position. When several sheets carry a summary the
    one named after the transect number wins, then the first summary sheet.
    """
    names = wb.sheetnames
    if not names:
        return None

    # 1) The sheet named after the transect, when it has a summary.
    if transect_number is not None:
        want = str(transect_number)
        if want in names and _has_summary(wb[want]):
            return wb[want]

    # 2) The first sheet that contains a summary chart.
    for name in names:
        if _has_summary(wb[name]):
            return wb[name]

    # 3) Fallbacks for non-standard exports.
    if transect_number is not None and str(transect_number) in names:
        return wb[str(transect_number)]
    for name in names:
        if name.isdigit():
            return wb[name]
    return wb[names[0]]


def parse_cpce_workbook(filepath, transect_number=None, sheet_name=None):
    """Parse a CPCe workbook and return the transect's summary.

    When ``sheet_name`` is given, that worksheet is used (the user picked it in
    the upload form). Otherwise the sheet is chosen automatically as the one
    holding the "RESULTS SUMMARY CHART".

    Returns ``{'major': [{'name', 'points', 'percent'}, ...],
               'species': [{'name', 'code', 'points', 'percent', 'section'}, ...],
               'total_points': int}`` or ``None`` when no summary sheet is found.
    """
    try:
        wb = openpyxl.load_workbook(filepath, read_only=True, data_only=True)
    except Exception:
        return None

    try:
        if sheet_name:
            if sheet_name not in wb.sheetnames:
                return None
            ws = wb[sheet_name]
        else:
            ws = _transect_sheet(wb, transect_number)
        if ws is None:
            return None

        header_row = None
        for i, row in enumerate(ws.iter_rows(values_only=True), start=1):
            if row and row[0] == 'RESULTS SUMMARY CHART':
                header_row = i
                break
        if header_row is None:
            return None

        major = []
        species = []
        section = None
        total_points = None

        for row in ws.iter_rows(values_only=True, min_row=header_row + 1):
            left_name = _cell(row, 0)
            right_name = _cell(row, 6)

            # Left table: major categories (ends at "TOTALS").
            if left_name and str(left_name).strip() == 'TOTALS':
                total_points = _cell(row, 1)
            elif left_name and str(left_name) in MAJOR_KEYS:
                major.append({
                    'name': str(left_name),
                    'points': _cell(row, 1),
                    'percent': _cell(row, 2),
                })

            # Right table: individual categories.
            if right_name:
                s = str(right_name).strip()
                if s == s.lower() and '(' not in s:
                    section = s
                    continue
                code = _code_of(s)
                species.append({
                    'name': s,
                    'code': code,
                    'points': _cell(row, 7),
                    'percent': _cell(row, 8),
                    'section': section,
                })

        return {'major': major, 'species': species, 'total_points': total_points,
                'sheet': ws.title}
    finally:
        try:
            wb.close()
        except Exception:
            pass


def list_sheets(filepath):
    """Return ``[{'name': str, 'has_summary': bool}, ...]`` for a workbook.

    Used by the upload form to let the user pick which worksheet belongs to the
    transect being added. Returns ``[]`` when the workbook cannot be opened.
    """
    try:
        wb = openpyxl.load_workbook(filepath, read_only=True, data_only=True)
    except Exception:
        return []
    try:
        return [{'name': name, 'has_summary': _has_summary(wb[name])}
                for name in wb.sheetnames]
    finally:
        try:
            wb.close()
        except Exception:
            pass


# CPCe "Z..." rows are family-level aggregate summaries (e.g. "ZAcroporidae").
# They must never be counted: they would double-count the species rows above.
# Explicitly non-hard-coral labels are excluded as well.
_EXCLUDED_NAME_HINTS = ('non-scleractinian', 'non scleractinian', 'soft coral', 'sponge')


def _is_hard_coral(sp):
    code = (sp.get('code') or '').upper()
    name = (sp.get('name') or '').lower()
    if code.startswith('Z'):
        return False
    if any(hint in name for hint in _EXCLUDED_NAME_HINTS):
        return False
    return True


def coral_species(parsed):
    """Return only hard-coral species (section == 'coral', percent > 0).

    Algae / abiotic / other-biota rows live in other sections and are ignored, so
    coral-reef health is always computed from hard coral alone.
    """
    out = []
    for sp in (parsed or {}).get('species', []):
        if sp.get('section') != 'coral':
            continue
        if not _is_hard_coral(sp):
            continue
        if sp.get('percent'):
            try:
                if float(sp['percent']) > 0:
                    out.append(sp)
            except (TypeError, ValueError):
                continue
    return out


# ==================== LICUANAN ET AL. (2020) ASSESSMENT SCALE ====================
# Two independent grades are defined by the paper (Table 1):
#
#   Hard coral cover (HCC)        Coral diversity (TAUs)
#   Category A  > 44%             Category A  > 26
#   Category B  > 33% - 44%       Category B  > 22 - 26
#   Category C  > 22% - 33%       Category C  > 18 - 22
#   Category D  0 - 22%           Category D  0 - 18
#
# "TAU" = taxonomic amalgamation unit: corals identified to genus (and sometimes
# growth form), which is exactly what CPCe records per species row. So the number
# of hard-coral taxa found is the TAU count.
#
# The paper explicitly recommends letter grades over value-laden words such as
# "poor" or "fair", so the labels are Category A - D.
_CATEGORY_COLORS = {
    'A': '#16a34a',
    'B': '#2563eb',
    'C': '#d97706',
    'D': '#dc2626',
}


def hcc_category(cover):
    """Return the Licuanan et al. (2020) hard-coral-cover grade for ``cover`` %.

    Boundaries follow Table 1 exactly: A only above 44%, B above 33% up to 44%,
    C above 22% up to 33%, D from 0% to 22%.
    """
    try:
        cover = float(cover)
    except (TypeError, ValueError):
        return {'key': '', 'label': 'Not rated', 'color': '#6b7280', 'avg': 0}
    if cover > 44:
        cat = 'A'
    elif cover > 33:
        cat = 'B'
    elif cover > 22:
        cat = 'C'
    else:
        cat = 'D'
    return {'key': cat, 'label': f'Category {cat}',
            'color': _CATEGORY_COLORS[cat], 'avg': cover}


def diversity_category(taus):
    """Return the Licuanan et al. (2020) coral-diversity grade for a TAU count.

    Boundaries follow Table 1 exactly: A above 26, B above 22 up to 26, C above
    18 up to 22, D from 0 to 18.
    """
    try:
        taus = int(round(float(taus)))
    except (TypeError, ValueError):
        return {'key': '', 'label': 'Not rated', 'color': '#6b7280', 'taus': 0}
    if taus > 26:
        cat = 'A'
    elif taus > 22:
        cat = 'B'
    elif taus > 18:
        cat = 'C'
    else:
        cat = 'D'
    return {'key': cat, 'label': f'Category {cat}',
            'color': _CATEGORY_COLORS[cat], 'taus': taus}


def tau_count(species):
    """Number of distinct hard-coral taxa (TAUs) in a list of species dicts."""
    seen = set()
    for sp in species or []:
        key = (sp.get('code') or '').strip() or (sp.get('name') or '').strip()
        if key:
            seen.add(key)
    return len(seen)
