"""Publish bounded, literal worksheets from the Treasury monthly execution, compensation and RAIM files.

Incremental update rules (one source never blocks another):

* Files whose bytes still match the reviewed pins are converted and checked exactly as before.
* Open files (the current and previous calendar year, the yearly RAIM liabilities file, and any
  new yearly file that appears in the catalogue) are re-read every run and accepted after a
  structural check: headings, year, month names, currency, classification and size limits.
  Months are discovered from the data; a new file must contain every month that was already
  published, so history is only ever added to, never lost.
* Closed historical files are reused from the published site instead of being re-downloaded.
* When a source is unavailable or fails a check, the previously published copy is kept; when
  there is none, only that file is skipped with a warning.
"""
import argparse
import io
import json
import re
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path

from net import with_retry

from budget_estimate_fallback import MAX_CATALOG, fetch_pages, parse_json, timestamp, transient
from net import log
from publish_budget_estimates import atomic_bytes, cleanup_created, json_bytes
from sync_budget_estimates import NoRedirect
from sync_reviewed_xlsx import amount, sha
from sync_xlsx import NS, REL, col_index
from treasury_monthly_manifest import HEADERS, NORMALIZED, SOURCES

ROOT = Path(__file__).resolve().parents[1]
DIR = 'data/treasury-sheets'
KIND = 'treasury-sheets-v1'
RAIM = 'raim-liabilities'
EXECUTION = 'state-execution'
COMPENSATION = 'state-compensation'
MAX_ARCHIVE = 21 * 1024 * 1024
MAX_EXPANDED = 200 * 1024 * 1024
MAX_PREVIEW = 2 * 1024 * 1024
MAX_ROWS = 130_000
MAX_PART_ROWS = 20_000
OPEN_YEARS_BACK = 1
RAIM_FIRST = 2009
# New yearly files appear in the same datasets under these names.
YEARLY_FILES = {
    'state-execution': ('ec81699b-3f04-4d9e-a305-8f9030c495cb',
                          re.compile(r'vb_izpilde_pa_iestadem_budzeta_progr_apakspr_adkopai_(20[0-9]{2})\.xlsx')),
    'state-compensation': ('fc8a61ab-bed4-4ab7-b98d-43a0a0c0b9b1', re.compile(r'atlidziba_pa_iestadem_(20[0-9]{2})\.xlsx')),
}
EKK_HEADERS = ('EKK', 'Vienotais EKK - Key', 'EKK nosaukums')
MONTH_LABELS = ('Janvāris', 'Februāris', 'Marts', 'Aprīlis', 'Maijs', 'Jūnijs',
                'Jūlijs', 'Augusts', 'Septembris', 'Oktobris', 'Novembris', 'Decembris')
PLAN_TYPES = ('Finansēšanas plāns gadam ar izmaiņām', 'Finansēšanas plāna prognoze gadam')
EXEC_TYPES = ('Ieņēmumi', 'Izdevumi', 'Finansēšana')
NS_MAIN = '{' + NS['m'] + '}'


@with_retry
def download(url):
    req = urllib.request.Request(url, headers={'User-Agent': 'LatvijasDatiExplorer/1.1',
                                              'Accept-Encoding': 'identity'})
    with urllib.request.build_opener(NoRedirect()).open(req, timeout=35) as response:
        if (response.status != 200 or response.geturl() != url
                or response.headers.get('Content-Encoding', 'identity').lower() != 'identity'):
            raise ValueError('Unexpected official Treasury download response')
        return response.read(MAX_ARCHIVE + 1)


def identity(rid, info=None, digest=None, scope=None):
    profile, _, url, pinned, year = (info or SOURCES[rid])[:5]
    scope = scope or ({'year': year} if year else {'from': '2009', 'through': '2025'})
    return {'previewKind': KIND, 'reportProfile': profile, 'reportScope': scope,
            'sourceFormat': 'XLSX', 'sourceUrl': url, 'sourceSha256': digest or pinned}


def is_open(info, today=None):
    """RAIM grows by one year every year; yearly files stay open until the year after next."""
    year = info[4]
    if year is None:
        return True
    today = today or datetime.now(timezone.utc).date()
    return int(year) >= today.year - OPEN_YEARS_BACK


def asset_path(rid, sid, digest):
    return f'{DIR}/{rid}-{sid}-v1-{digest}.json'


def root_nodes(handle, tag):
    """Stream typed children and detach completed XML rows from their sheetData."""
    stack = []
    for event, node in ET.iterparse(handle, events=('start', 'end')):
        if event == 'start':
            stack.append(node)
            continue
        if node.tag == NS_MAIN + 'mergeCell':
            raise ValueError('Unexpected merged Treasury cell')
        if node.tag == NS_MAIN + tag:
            yield node
            if len(stack) < 2:
                raise ValueError('Invalid Treasury workbook XML')
            stack[-2].remove(node)
            node.clear()
        stack.pop()


def xml_rows(handle, strings):
    last_row = 0
    for node in root_nodes(handle, 'row'):
        nr = int(node.get('r', '0'))
        if nr != last_row + 1 or nr > MAX_ROWS or node.get('hidden') in ('1', 'true'):
            raise ValueError('Unexpected row sequence, row limit or hidden Treasury values')
        last_row = nr
        seen, values = set(), {}
        for cell in node.findall('m:c', NS):
            coordinate = cell.get('r', '')
            match = re.fullmatch(r'([A-Z]{1,3})([1-9][0-9]*)', coordinate)
            if not match or match[2] != str(nr):
                raise ValueError('Invalid Treasury cell coordinates')
            col = col_index(coordinate)
            if col in seen:
                raise ValueError('Duplicate Treasury cell')
            seen.add(col)
            if cell.find('m:f', NS) is not None:
                raise ValueError('Unexpected formula in reviewed Treasury source')
            kind = cell.get('t', 'n')
            raw = cell.findtext('m:v', namespaces=NS)
            if kind == 's':
                if not re.fullmatch(r'[0-9]{1,6}', raw or '') or int(raw) >= len(strings):
                    raise ValueError('Invalid Treasury shared-string index')
                value = strings[int(raw)]
            elif kind == 'n':
                value = amount(cell, 'decimal') if raw is not None else None
            elif kind == 'inlineStr':
                value = ''.join(x.text or '' for x in cell.findall('.//m:t', NS))
            else:
                raise ValueError('Unsupported Treasury cell type')
            if value not in ('', None):
                if len(value) > 4096:
                    raise ValueError('Treasury cell length exceeds limit')
                values[col] = (kind, value)
        yield nr, values


def headers_for(profile, sheet):
    return EKK_HEADERS if sheet == 'EKK' else HEADERS[profile]


def cells_for(profile, sheet, headers, cells):
    if any(i >= len(headers) for i in cells):
        raise ValueError('Unexpected unlabelled Treasury value')
    vals = [None] * len(headers)
    for i, (kind, value) in cells.items():
        if sheet == 'EKK':
            numeric = False
        else:
            numeric = (2 <= i <= 7) if profile == RAIM else i == len(headers) - 1
        if (kind == 'n') != numeric:
            raise ValueError('Treasury value type differs from the reviewed source')
        vals[i] = value
    return vals


def validate_scope(profile, sheet, year, month, vals):
    if sheet == 'EKK':
        # Compensation intentionally provides an empty EKK source-code column.
        if (not vals[1] or not vals[2] or (profile == EXECUTION and not vals[0])
                or (profile == COMPENSATION and vals[0] is not None)):
            raise ValueError('Unexpected EKK reference row')
        return
    if profile == RAIM:
        if (not vals[0] or not re.fullmatch(r'[0-9]{7}', vals[1] or '')
                or not re.fullmatch(r'31\.12\.(?:2009|20[1-9][0-9])\.', vals[-1] or '')
                or any(v is None for v in vals[2:8])):
            raise ValueError('Unexpected RAIM municipality, date or measure')
        return
    i = 1 if profile == EXECUTION else 3
    expected_month_label = '#' if month == '#' else MONTH_LABELS[int(month) - 1]
    if (vals[0] != year or vals[i] != month or vals[i + 1] != expected_month_label
            or vals[-2] != 'Euro' or vals[-1] is None):
        raise ValueError('Unexpected Treasury year, month, currency or missing amount')
    kind = vals[-13]
    if profile == EXECUTION:
        if kind not in EXEC_TYPES:
            raise ValueError('Unexpected state-execution classification')
        return
    version, as_of = vals[1:3]
    if month != '#':
        if kind != 'Izdevumi' or version != '#' or as_of != '#':
            raise ValueError('Compensation plan unexpectedly appears in actuals')
    elif kind not in PLAN_TYPES or not re.fullmatch(r'[0-9]{2}\.[0-9]{2}\.[0-9]{4}', as_of or ''):
        raise ValueError('Unexpected compensation plan class or as-of date')
    else:
        day, mth, yyyy = map(int, as_of.split('.'))
        report_date = date(yyyy, mth, day)
        expected = (f'F{report_date:%y%m%d}' if kind == PLAN_TYPES[0] else 'P000000')
        if str(yyyy) != year or version != expected or (kind == PLAN_TYPES[1] and (mth, day) != (1, 1)):
            raise ValueError('Compensation plan version and date disagree')


def read_sheet(handle, strings, profile, year, sheet, blocks):
    headers = headers_for(profile, sheet)
    if sheet == 'EKK':
        kinds = ['text'] * len(headers)
    elif profile == RAIM:
        kinds = ['text', 'text', *(['decimal'] * 6), 'text']
    else:
        kinds = ['text'] * (len(headers) - 1) + ['decimal']
    table = None
    blockiter = iter(blocks)
    current = next(blockiter, None)
    tail = False
    populated = {}
    dates = set()
    last = 0
    for nr, cells in xml_rows(handle, strings):
        last = nr
        if nr == 1:
            if tuple(cells.get(i, (None, None))[1] for i in range(len(headers))) != headers or len(cells) != len(headers):
                raise ValueError('Treasury worksheet headings changed')
            continue
        if not current:
            if profile == RAIM or cells or tail:
                raise ValueError('Unexpected row after final reviewed Treasury range')
            tail = True
            continue
        sid, (_, count, month, first, end) = current
        if nr == first:
            if count != end - first + 1 or count > MAX_PART_ROWS:
                raise ValueError('Invalid reviewed Treasury part length')
            table = ([], [{} for _ in headers])
        if not first <= nr <= end or table is None or not cells:
            raise ValueError('Missing or out-of-range row within Treasury partition')
        vals = cells_for(profile, sheet, headers, cells)
        validate_scope(profile, sheet, year, month, vals)
        if profile == RAIM:
            dates.add(vals[-1])
        rows, dictionaries = table
        rows.append([None if v is None else dictionaries[i].setdefault(v, len(dictionaries[i]))
                     for i, v in enumerate(vals)])
        if nr == end:
            populated[sid] = {'name': sheet, 'total': count, 'cachedFormulaCount': 0,
                'fields': [{'id': label, 'type': kind, 'dictionary': list(dictionary)}
                           for label, kind, dictionary in zip(headers, kinds, dictionaries)],
                'rows': rows}
            table = None
            current = next(blockiter, None)
    if last == 0 or current or tail != (profile != RAIM):
        raise ValueError('Incomplete reviewed Treasury worksheet or terminal blank')
    if profile == RAIM and dates != {f'31.12.{y}.' for y in range(2009, 2026)}:
        raise ValueError('Incomplete RAIM date coverage')
    return populated


def part_id(profile, sheet, month):
    if sheet == 'EKK':
        return 'ekk'
    if profile == RAIM:
        return 'saistibas'
    return 'plans' if month == '#' else f'm{int(month):02d}'


def read_sheet_open(handle, strings, profile, year, sheet):
    """Structural reader for files that still receive new months: parts are discovered from data."""
    headers = headers_for(profile, sheet)
    if sheet == 'EKK':
        kinds = ['text'] * len(headers)
    elif profile == RAIM:
        kinds = ['text', 'text', *(['decimal'] * 6), 'text']
    else:
        kinds = ['text'] * (len(headers) - 1) + ['decimal']
    month_index = 1 if profile == EXECUTION else 3
    tables, dates, header_seen, blank_seen = {}, set(), False, False
    for nr, cells in xml_rows(handle, strings):
        if nr == 1:
            if tuple(cells.get(i, (None, None))[1] for i in range(len(headers))) != headers or len(cells) != len(headers):
                raise ValueError('Treasury worksheet headings changed')
            header_seen = True
            continue
        if not cells:
            blank_seen = True
            continue
        if blank_seen:
            raise ValueError('Unexpected data after a blank Treasury row')
        vals = cells_for(profile, sheet, headers, cells)
        month = None
        if sheet != 'EKK' and profile != RAIM:
            month = vals[month_index]
            if month != '#' and month not in {str(i) for i in range(1, 13)}:
                raise ValueError('Unexpected Treasury month key')
            if month == '#' and profile != COMPENSATION:
                raise ValueError('Unexpected Treasury plan row in execution data')
        validate_scope(profile, sheet, year, month, vals)
        if profile == RAIM and sheet != 'EKK':
            dates.add(vals[-1])
        sid = part_id(profile, sheet, month)
        rows, dictionaries, _ = tables.setdefault(sid, ([], [{} for _ in headers], month))
        if len(rows) >= MAX_PART_ROWS:
            raise ValueError('Treasury part exceeds row limit')
        rows.append([None if v is None else dictionaries[i].setdefault(v, len(dictionaries[i]))
                     for i, v in enumerate(vals)])
    if not header_seen or not tables:
        raise ValueError('Incomplete Treasury worksheet')
    through = None
    if profile == RAIM:
        years = sorted(int(d[6:10]) for d in dates)
        through = years[-1]
        if years[0] != RAIM_FIRST or years != list(range(RAIM_FIRST, through + 1)):
            raise ValueError('Incomplete RAIM date coverage')
    result = {}
    for sid, (rows, dictionaries, month) in tables.items():
        result[sid] = ({'name': sheet, 'total': len(rows), 'cachedFormulaCount': 0,
                        'fields': [{'id': label, 'type': kind, 'dictionary': list(dictionary)}
                                   for label, kind, dictionary in zip(headers, kinds, dictionaries)],
                        'rows': rows}, month)
    return result, through


def workbook_sheets(content, expected):
    """Open the workbook, check its relationships and return (zipfile, sheets, shared strings)."""
    if len(content) > MAX_ARCHIVE:
        raise ValueError('Treasury XLSX exceeds compressed limit')
    try:
        book = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as exc:
        raise ValueError('Treasury source is not a valid XLSX workbook; source changed') from exc
    items = book.infolist()
    names = {x.filename for x in items}
    if (len(items) > 100 or len(names) != len(items)
            or sum(x.file_size for x in items) > MAX_EXPANDED):
        raise ValueError('Treasury XLSX exceeds expanded XML limits')
    paths = ('xl/workbook.xml', 'xl/_rels/workbook.xml.rels')
    if any(book.getinfo(p).file_size > 1024 * 1024 for p in paths):
        raise ValueError('Treasury XLSX metadata too large')
    workbook, rels = (ET.fromstring(book.read(p)) for p in paths)
    targets = {}
    for rel in rels:
        if rel.get('TargetMode') != 'External':
            key = rel.get('Id')
            if key in targets:
                raise ValueError('Duplicate Treasury relationship')
            targets[key] = rel.get('Target')
    sheets = {}
    for worksheet in workbook.findall('m:sheets/m:sheet', NS):
        name = worksheet.get('name')
        target = targets.get(worksheet.get(REL))
        if (worksheet.get('state', 'visible') != 'visible' or name in sheets
                or not re.fullmatch(r'/?(?:xl/)?worksheets/sheet[1-9][0-9]*\.xml', target or '')):
            raise ValueError('Invalid Treasury worksheet relationship')
        target = target.lstrip('/')
        sheets[name] = (target if target.startswith('xl/') else 'xl/' + target)
    if expected != sheets.keys() or len(set(sheets.values())) != len(expected):
        raise ValueError('Unexpected Treasury worksheets')
    strings = []
    if 'xl/sharedStrings.xml' in names:
        with book.open('xl/sharedStrings.xml') as handle:
            for node in root_nodes(handle, 'si'):
                value = ''.join(text.text or '' for text in node.findall('.//m:t', NS))
                if len(value) > 4096 or len(strings) >= 45_000:
                    raise ValueError('Treasury shared strings exceed limits')
                strings.append(value)
    return book, sheets, strings


def parse_workbook_open(info, content):
    """Return ({part id: (table, month)}, report scope) for an open file."""
    profile, year = info[0], info[4]
    expected = {'Sheet1'} if profile == RAIM else {'AD', 'EKK'}
    book, sheets, strings = workbook_sheets(content, expected)
    parts, through = {}, None
    with book:
        for sheet, path in sheets.items():
            with book.open(path) as handle:
                found, sheet_through = read_sheet_open(handle, strings, profile, year, sheet)
                parts.update(found)
                through = sheet_through or through
    if profile == COMPENSATION and 'plans' not in parts:
        raise ValueError('Treasury compensation file has no annual plan rows')
    if profile != RAIM and not any(sid.startswith('m') for sid in parts):
        raise ValueError('Treasury file has no monthly rows')
    scope = {'from': str(RAIM_FIRST), 'through': str(through)} if profile == RAIM else {'year': year}
    return parts, scope


def part_order(sid):
    return (0, sid) if sid.startswith('m') else (1 if sid in ('plans', 'saistibas') else 2, sid)


def parse_workbook(rid, content):
    profile, _, _, _, year, specs = SOURCES[rid]
    book, sheets, strings = workbook_sheets(content, {v[0] for v in specs.values()})
    all_tables = {}
    with book:
        for sheet, path in sheets.items():
            with book.open(path) as handle:
                all_tables.update(read_sheet(handle, strings, profile, year, sheet,
                                            [(sid, p) for sid, p in specs.items() if p[0] == sheet]))
    return {sid: all_tables[sid] for sid in specs}


def pointer(rid, sid, digest, table=None, month=None):
    if table is None:
        name, count, month, _, _ = SOURCES[rid][-1][sid]
    else:
        name, count = table['name'], table['total']
    p = {'id': sid, 'name': name, 'total': count, 'sha256': digest, 'path': asset_path(rid, sid, digest)}
    if month is not None:
        p['month'] = month
    return p


def read_source(rid, info, source_dir):
    if source_dir is None:
        content = download(info[2])
    else:
        with (source_dir / f'{rid}.xlsx').open('rb') as handle:
            content = handle.read(MAX_ARCHIVE + 1)
    if len(content) > MAX_ARCHIVE:
        raise ValueError('Treasury XLSX exceeds compressed limit')
    return content


def months_of(preview):
    return sorted(p['month'] for p in preview.get('reportSheets', []) if isinstance(p, dict)
                  and isinstance(p.get('month'), str) and p['month'] != '#')


def fresh(rid, source_dir, info=None, *, previous=None, content=None):
    """Convert one file: exact checks for pinned bytes, structural checks for open files."""
    info = info or SOURCES[rid]
    if content is None:
        content = read_source(rid, info, source_dir)
    digest = sha(content)
    pinned = rid in SOURCES and digest == SOURCES[rid][3]
    if not pinned and (rid in SOURCES and not is_open(info)):
        raise ValueError(f'Treasury original {rid} changed; independent review required')
    if pinned:
        parts = {sid: (table, SOURCES[rid][-1][sid][2]) for sid, table in parse_workbook(rid, content).items()}
        for sid, (table, _) in parts.items():
            if sha(json_bytes(table)) != NORMALIZED[rid][sid]:
                raise ValueError(f'Treasury part {sid} no longer matches independently reviewed output')
        scope = None
        order = list(SOURCES[rid][-1])
    else:
        parts, scope = parse_workbook_open(info, content)
        order = sorted(parts, key=part_order)
        if previous:
            missing = sorted(set(months_of(previous)) - {m for _, m in parts.values() if m and m != '#'}, key=int)
            if missing:
                raise ValueError(f'Treasury update dropped already published months {missing}; keeping previous copy')
            old_through = (previous.get('reportScope') or {}).get('through')
            if old_through and scope.get('through', '0') < old_through:
                raise ValueError('Treasury RAIM update dropped already published years; keeping previous copy')
    meta = {**identity(rid, info, digest, scope), 'convertedAt': datetime.now(timezone.utc).isoformat()}
    assets, pointers = {}, []
    for sid in order:
        table, month = parts[sid]
        blob = json_bytes({'schemaVersion': 1, 'resourceId': rid, 'reportSheet': sid, **meta, 'sheets': [table]})
        if len(blob) > MAX_PREVIEW:
            raise ValueError('Treasury part exceeds browser payload limit')
        p = pointer(rid, sid, sha(blob)) if pinned else pointer(rid, sid, sha(blob), table, month)
        pointers.append(p)
        assets[p['path']] = blob
    return {**meta, 'total': sum(p['total'] for p in pointers), 'reportSheets': pointers}, assets


def discover(catalog):
    """Pinned files plus new yearly files the Treasury adds to the same datasets."""
    found = {}
    datasets = {d.get('id'): d for d in catalog['datasets'] if isinstance(d, dict)}

    def verified(did):
        ds = datasets.get(did)
        return ds is not None and not (ds.get('license_id') not in ('CC0-1.0', 'cc-zero') or ds.get('private', False)
                                       or (ds.get('organization') or {}).get('name') != 'valsts-kase')

    for rid, info in SOURCES.items():
        profile, did, url = info[:3]
        if not verified(did):
            log(f'::warning::Treasury dataset {did} is not verified public CC0; skipped')
            continue
        matches = [r for r in datasets[did].get('resources', []) if r.get('id') == rid]
        if len(matches) != 1 or matches[0].get('url') != url or matches[0].get('format') != 'XLSX':
            log(f'::warning::Treasury {profile} {info[4] or "RAIM"}: official link or format changed; skipped')
            continue
        res = matches[0]
        if res.get('local_preview') and (res['local_preview'].get('previewKind') != KIND
                or res['local_preview'].get('reportProfile') != profile):
            log(f'::warning::Refusing to replace a different Treasury preview: {rid}')
            continue
        found[rid] = (info, res)
    known_years = {(v[0], v[4]) for v in SOURCES.values()}
    for profile, (did, pattern) in YEARLY_FILES.items():
        if not verified(did):
            continue
        for res in datasets[did].get('resources', []):
            rid, url = res.get('id'), res.get('url') or ''
            match = pattern.search(url)
            if (rid in SOURCES or not match or not isinstance(rid, str) or res.get('format') != 'XLSX'
                    or url != f'https://data.gov.lv/dati/dataset/{did}/resource/{rid}/download/{match.group(0)}'):
                continue
            info = (profile, did, url, None, match.group(1), None)
            if (profile, match.group(1)) in known_years or not is_open(info) or res.get('local_preview'):
                continue
            log(f'::notice::Treasury {profile}: new yearly file {match.group(1)} discovered ({rid})')
            found[rid] = (info, res)
    return found


def selected(catalog):
    return {rid: res for rid, (_, res) in discover(catalog).items()}


def published_copy(rid, info, prior):
    """Verified copy of one file from the currently published site, or None."""
    preview = (prior or {}).get('local_preview')
    if not isinstance(preview, dict):
        return None
    digest = preview.get('sourceSha256')
    if not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest):
        raise ValueError('Published Treasury file has no valid source checksum')
    pinned = rid in SOURCES and digest == SOURCES[rid][3]
    scope = preview.get('reportScope')
    meta = identity(rid, info, digest, scope if not pinned else None)
    if any(preview.get(k) != v for k, v in meta.items()):
        raise ValueError('Incomplete previously published Treasury group')
    converted = preview.get('convertedAt')
    timestamp(converted)
    pointers = preview.get('reportSheets')
    if not isinstance(pointers, list) or not pointers or any(not isinstance(p, dict) for p in pointers):
        raise ValueError('Incomplete previously published Treasury parts')
    if pinned and [x.get('id') for x in pointers] != list(SOURCES[rid][-1]):
        raise ValueError('Incomplete previously published Treasury parts')

    def verify(p):
        sid = p.get('id')
        digest = p.get('sha256')
        if pinned:
            expected = pointer(rid, sid, digest) if sid in SOURCES[rid][-1] else None
        else:
            ok = isinstance(sid, str) and re.fullmatch(r'm(?:0[1-9]|1[0-2])|plans|ekk|saistibas', sid)
            expected = {**p, 'path': asset_path(rid, sid, digest)} if ok else None
        if (not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest) or p != expected
                or type(p.get('total')) is not int or not 0 < p['total'] <= MAX_PART_ROWS):
            raise ValueError('Invalid previously published Treasury part pointer')
        blob = fetch_pages(p['path'], MAX_PREVIEW)
        if len(blob) > MAX_PREVIEW or sha(blob) != digest:
            raise ValueError('Published Treasury part checksum mismatch')
        value = parse_json(blob)
        tables = value.get('sheets')
        if (not isinstance(tables, list) or len(tables) != 1 or not isinstance(tables[0], dict)
                or (sha(json_bytes(tables[0])) != NORMALIZED[rid][sid] if pinned else tables[0].get('total') != p['total'])
                or value != {'schemaVersion': 1, 'resourceId': rid, 'reportSheet': sid,
                             'convertedAt': converted, **meta, 'sheets': tables}):
            raise ValueError('Published Treasury part differs from independently reviewed contents')
        return p['path'], blob
    with ThreadPoolExecutor(max_workers=4) as pool:
        assets = dict(pool.map(verify, pointers))
    if preview.get('total') != sum(p['total'] for p in pointers):
        raise ValueError('Incomplete previously published Treasury group')
    return {**preview, 'snapshotFallback': True}, assets


def standby(current):
    """Verified published copies for every file that has one (kept for compatibility)."""
    prior = discover(parse_json(fetch_pages('data/catalog.json', MAX_CATALOG)))
    if not any(res.get('local_preview') for _, res in prior.values()):
        if any(r.get('local_preview') for r in current.values()):
            raise ValueError('Previously selected Treasury group cannot be verified')
        return {}
    result = {}
    for rid, (info, res) in prior.items():
        copy = published_copy(rid, info, res)
        if copy:
            result[rid] = copy
    return result


def label(info):
    return f'{info[0]} {info[4] or "2009+"}'


def update_one(rid, info, prior, source_dir=None):
    """Return (preview, assets) for one file, or None when it has to be skipped this run."""
    previous = (prior or {}).get('local_preview')
    if not is_open(info) and prior is not None:
        try:  # Incremental: closed history comes from the published site, not the source.
            copy = published_copy(rid, info, prior)
            if copy:
                copy[0].pop('snapshotFallback', None)
                return copy
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log(f'::warning::Treasury {label(info)}: published copy not reusable ({exc}); re-reading source')
    try:
        content = read_source(rid, info, source_dir)
        if previous and sha(content) == previous.get('sourceSha256'):
            try:
                copy = published_copy(rid, info, prior)
                if copy:
                    copy[0].pop('snapshotFallback', None)
                    log(f'Treasury {label(info)}: unchanged, reusing published copy')
                    return copy
            except (OSError, ValueError, KeyError, TypeError) as exc:
                log(f'::warning::Treasury {label(info)}: published copy not reusable ({exc})')
        return fresh(rid, source_dir, info, previous=previous, content=content)
    except (OSError, ValueError, KeyError, IndexError, zipfile.BadZipFile, ET.ParseError) as exc:
        reason = 'unavailable' if transient(exc) or isinstance(exc, OSError) else 'failed checks'
        log(f'::warning::Reviewed Treasury monthly/RAIM source did not pass refresh '
            f'({label(info)}, {reason}): {exc}')
    try:
        copy = published_copy(rid, info, prior)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log(f'::warning::Treasury {label(info)}: no verified published copy ({exc}); skipped')
        return None
    if copy is None:
        log(f'::warning::Treasury {label(info)}: nothing published yet; skipped this run')
    return copy


def sync(source_dir=None, *, root=None, allow_standby=False):
    public = (ROOT if root is None else Path(root)) / 'public'
    cp = public / 'data/catalog.json'
    catalog = json.loads(cp.read_bytes())
    found = discover(catalog)
    resources = {rid: res for rid, (_, res) in found.items()}
    if not allow_standby or source_dir is not None:
        # Strict/offline mode: every file must convert, otherwise nothing is written.
        if set(SOURCES) - set(found):
            raise ValueError('Reviewed Treasury official link or format changed')
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = dict(zip(found, pool.map(lambda item: fresh(item[0], source_dir, item[1][0]), found.items())))
    else:
        prior = {}
        try:
            prior = {rid: res for rid, (_, res) in discover(parse_json(fetch_pages('data/catalog.json', MAX_CATALOG))).items()}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log(f'::warning::Published site catalogue unavailable ({exc}); reading every source')
        with ThreadPoolExecutor(max_workers=2) as pool:
            done = pool.map(lambda item: (item[0], update_one(item[0], item[1][0], prior.get(item[0]))), found.items())
            results = {rid: value for rid, value in done if value is not None}
        if not results:
            log('::warning::No previous monthly/RAIM group; keeping all other site data.')
            return {}
    created, keep = [], set()
    try:
        for rid, (preview, assets) in results.items():
            for path, encoded in assets.items():
                keep.add(path)
                target = public / path
                if target.exists():
                    if target.stat().st_size != len(encoded) or target.read_bytes() != encoded:
                        raise ValueError('Existing Treasury part conflicts')
                else:
                    atomic_bytes(target, encoded)
                    created.append(target)
            resources[rid]['local_preview'] = preview
        atomic_bytes(cp, json_bytes(catalog))
    except Exception:
        cleanup_created(created)
        raise
    for rid in found:
        for entry in (public / DIR).glob(f'{rid}-*-v1-*.json'):
            if entry.relative_to(public).as_posix() not in keep:
                entry.unlink(missing_ok=True)
    log(f'Treasury monthly/RAIM originals: {len(results)}, assets: {len(keep)}, rows: '
        f'{sum(p["total"] for p, _ in results.values())}')
    return {rid: p for rid, (p, _) in results.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-dir', type=Path)
    parser.add_argument('--allow-standby', action='store_true')
    args = parser.parse_args()
    sync(args.source_dir, allow_standby=args.allow_standby)


if __name__ == '__main__':
    main()
