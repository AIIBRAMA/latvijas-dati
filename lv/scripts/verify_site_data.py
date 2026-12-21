"""Neatkarīga pārbaude: vai vietnes dati atbilst oriģinālajiem avota failiem.

Kā tas strādā (vienkāršiem vārdiem):

1. Nolasa vietnes katalogu (pēc noklusējuma publicēto https://aiibrama.github.io/latvijas-dati/)
   un atrod visus resursus, kuriem vietnē ir sava datu kopija (`local_preview`).
2. Katram resursam no jauna lejupielādē oriģinālo failu no avota (data.gov.lv vai Valsts kases API)
   un aprēķina tā SHA-256 "pirkstu nospiedumu". Ja tas sakrīt ar vietnē pierakstīto, vietne
   rāda tieši šī faila versiju. Ja nesakrīt, avots ir atjaunots pēc vietnes pēdējās atjaunošanas.
3. Avota failu nolasa ar citu rīku (openpyxl / csv / json), nevis ar sinhronizācijas skriptiem,
   un pats saskaita rindas un summas pa gadiem un mēnešiem. Tieši to pašu izdara ar vietnes JSON.
   Ja skaitļi atšķiras, kaut kur ķēdē ir kļūda.

Rezultāts ir tabula GitHub Actions kopsavilkumā (GITHUB_STEP_SUMMARY) un konsolē.
Izejas kods ir 1 tikai tad, ja avota fails ir tas pats, bet skaitļi nesakrīt (īsta kļūda)
vai ja katalogu nevar nolasīt. Atjaunots avots vai neizdevusies lejupielāde ir brīdinājums.
"""
import argparse
import csv
import hashlib
import io
import json
import os
import sys
import tempfile
import unicodedata
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from net import with_retry

PAGES_URL = 'https://aiibrama.github.io/latvijas-dati/'
MAX_SOURCE = 400 * 1024 * 1024   # lielākais avots (budžeta tāmes) ir ~200 MB
MAX_ASSET = 64 * 1024 * 1024
HEADER_SCAN_ROWS = 50            # virsraksta rindu meklē pirmajās 50 rindās
TOLERANCE = Decimal('0.01')      # summas drīkst atšķirties ne vairāk kā par 1 centu
STALE_DAYS = 2                   # ja katalogs vecāks par 2 dienām, brīdina
YEAR_IDS = {'gads'}
MONTH_IDS = {'menesis_nr', 'menesis_atslega', 'menesis', 'mēnesis'}
NUMERIC_TYPES = {'number', 'decimal'}
USER_AGENT = 'LatvijasDatiExplorer-verify/1.0'

OK, CHANGED, MISMATCH, ERROR = '✅ sakrīt', '🔄 avots atjaunots', '❌ nesakrīt', '⚠️ nepārbaudīts'


# ---------- palīgfunkcijas vērtību salīdzināšanai ----------

def norm_name(value):
    """Kolonnas nosaukums salīdzināšanai: bez liekām atstarpēm, mazie burti, vienota Unicode forma."""
    return ' '.join(unicodedata.normalize('NFKC', str(value or '')).split()).casefold()


def norm_key(value):
    """Gada/mēneša vērtība kā teksts: 2025, 2025.0 un '2025' ir viens un tas pats."""
    if value is None:
        return ''
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    text = str(value).strip()
    if text.endswith('.0') and text[:-2].lstrip('-').isdigit():
        text = text[:-2]
    return text


def to_decimal(value):
    """Skaitlis precīzā Decimal formā; None, ja šūna tukša vai nav skaitlis."""
    if value is None or value == '' or isinstance(value, bool):
        return None
    if isinstance(value, (int, Decimal)):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(repr(value))  # repr atgriež īsāko precīzo pierakstu, piem. 0.1, nevis 0.1000000000000000055
    text = str(value).strip().replace(' ', '').replace(' ', '').replace(',', '.')
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def empty(value):
    return value is None or (isinstance(value, str) and not value.strip())


# ---------- kopsavilkums: rindu skaits un summas pa grupām ----------

@dataclass
class Spec:
    """Ko salīdzināt vienā darblapā: kolonnu nosaukumi avotā, grupēšanas un summu kolonnas."""
    sheet: str
    names: list            # visu kolonnu nosaukumi, kā tie ir avotā
    group: list            # gads / mēnesis
    numeric: list          # summējamās kolonnas


@dataclass
class Totals:
    rows: dict = field(default_factory=dict)    # grupa -> rindu skaits
    sums: dict = field(default_factory=dict)    # (grupa, kolonna) -> Decimal

    def add(self, key, numbers):
        self.rows[key] = self.rows.get(key, 0) + 1
        for name, value in numbers.items():
            if value is not None:
                self.sums[(key, name)] = self.sums.get((key, name), Decimal(0)) + value

    def row_count(self):
        return sum(self.rows.values())


def accumulate(totals, spec, record):
    """Pieskaita vienu rindu (vārdnīca nosaukums -> vērtība). Tukšas rindas un rindas bez gada izlaiž."""
    if all(empty(record.get(n)) for n in spec.names):
        return
    year = next((n for n in spec.group if norm_name(n) in YEAR_IDS), None)
    if year and empty(record.get(year)):
        return  # piem. kopsummas rinda faila beigās
    key = tuple(norm_key(record.get(n)) for n in spec.group)
    totals.add(key, {n: to_decimal(record.get(n)) for n in spec.numeric})


def compare(site, source, limit=8):
    """Atgriež atšķirību sarakstu (tukšs saraksts nozīmē, ka viss sakrīt)."""
    problems = []
    for key in sorted(set(site.rows) | set(source.rows)):
        label = '/'.join(k for k in key if k) or 'kopā'
        a, b = site.rows.get(key, 0), source.rows.get(key, 0)
        if a != b:
            problems.append(f'{label}: rindas vietnē {a}, avotā {b}')
    for item in sorted(set(site.sums) | set(source.sums)):
        a, b = site.sums.get(item, Decimal(0)), source.sums.get(item, Decimal(0))
        if abs(a - b) > TOLERANCE:
            key, name = item
            label = '/'.join(k for k in key if k) or 'kopā'
            problems.append(f'{label} {name}: vietnē {a:f}, avotā {b:f}')
    if len(problems) > limit:
        problems = problems[:limit] + [f'… un vēl {len(problems) - limit}']
    return problems


# ---------- vietnes puse ----------

def asset_paths(preview):
    """Visi vietnes JSON faili, kas pieder vienam resursam."""
    paths = [preview.get('path')]
    paths += [p.get('path') for p in preview.get('partitions') or [] if isinstance(p, dict)]
    paths += [p.get('path') for p in preview.get('reportSheets') or [] if isinstance(p, dict)]
    clean = []
    for path in paths:
        if isinstance(path, str) and path.startswith('data/') and '..' not in path and path not in clean:
            clean.append(path)
    return clean


def site_specs(assets):
    """Katrai vietnes darblapai nosaka, kuras kolonnas grupēt un kuras summēt."""
    specs = {}
    for asset in assets:
        for sheet in asset.get('sheets') or []:
            name = sheet.get('name') or ''
            fields = sheet.get('fields') or []
            names = [f.get('sourceId') or f.get('id') for f in fields]
            group = [n for f, n in zip(fields, names) if norm_name(f.get('id')) in YEAR_IDS | MONTH_IDS]
            numeric = [n for f, n in zip(fields, names) if f.get('type') in NUMERIC_TYPES and n not in group]
            specs.setdefault(name, Spec(name, names, group, numeric))
    return specs


def site_records(sheet):
    """Atkodē vietnes rindas: vārdnīcas indeksi -> īstās vērtības."""
    fields = sheet.get('fields') or []
    names = [f.get('sourceId') or f.get('id') for f in fields]
    for row in sheet.get('rows') or []:
        record = {}
        for f, name, value in zip(fields, names, row):
            if value is not None and isinstance(f.get('dictionary'), list):
                value = f['dictionary'][value]
            record[name] = value
        yield record


def site_totals(assets, specs):
    totals = {name: Totals() for name in specs}
    for asset in assets:
        for sheet in asset.get('sheets') or []:
            name = sheet.get('name') or ''
            for record in site_records(sheet):
                accumulate(totals[name], specs[name], record)
    return totals


# ---------- avota puse (neatkarīgi no sinhronizācijas skriptiem) ----------

def source_tables(path, fmt):
    """Atgriež {darblapas nosaukums: rindu iterators} oriģinālajam failam."""
    fmt = (fmt or '').upper()
    with open(path, 'rb') as handle:
        head = handle.read(4)
    if fmt == 'XLSX' or head.startswith(b'PK'):
        import openpyxl  # neatkarīgs XLSX lasītājs
        # failu padodam kā atvērtu plūsmu, jo openpyxl citādi pieprasa .xlsx paplašinājumu nosaukumā
        book = openpyxl.load_workbook(open(path, 'rb'), read_only=True, data_only=True)
        return {ws.title: ws.iter_rows(values_only=True) for ws in book.worksheets}
    raw = Path(path).read_bytes()
    if fmt == 'JSON' or raw.lstrip()[:1] in (b'{', b'['):
        data = json.loads(raw.decode('utf-8-sig'))
        records = data if isinstance(data, list) else next(
            (v for v in data.values() if isinstance(v, list) and v and isinstance(v[0], dict)), [])
        keys = list(dict.fromkeys(k for r in records[:1000] for k in r))
        return {'': iter([keys, *([r.get(k) for k in keys] for r in records)])}
    for encoding in ('utf-8-sig', 'cp1257'):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    first = text.split('\n', 1)[0]
    delimiter = max((';', ',', '\t'), key=first.count)
    return {'': csv.reader(io.StringIO(text, newline=''), delimiter=delimiter)}


def pick_table(tables, sheet):
    if sheet in tables:
        return tables[sheet]
    if len(tables) == 1:
        return next(iter(tables.values()))
    return None


def source_totals(path, fmt, specs):
    """Atrod katrā avota darblapā virsraksta rindu un saskaita tās pašas summas kā vietnei."""
    totals, notes = {}, []
    for name, spec in specs.items():
        tables = source_tables(path, fmt)  # katrai darblapai atver no jauna (iteratori ir vienreizēji)
        rows = pick_table(tables, name)
        if rows is None:
            raise ValueError(f'avotā nav darblapas "{name}"')
        wanted = {norm_name(n): n for n in spec.names}
        index = None
        for _ in range(HEADER_SCAN_ROWS):
            row = next(rows, None)
            if row is None:
                break
            found = {norm_name(c): i for i, c in enumerate(row) if norm_name(c) in wanted}
            if len(found) >= max(1, (len(wanted) * 6 + 9) // 10):  # vismaz 60% kolonnu
                index = {wanted[k]: i for k, i in found.items()}
                break
        if index is None:
            raise ValueError(f'darblapā "{name}" neatradu virsraksta rindu ar vietnes kolonnām')
        missing = [n for n in spec.group + spec.numeric if n not in index]
        if missing:
            notes.append(f'"{name}": avotā nav kolonnu {", ".join(missing)} — tās netiek salīdzinātas')
        specs[name] = spec = Spec(name, [n for n in spec.names if n in index],
                                  [n for n in spec.group if n in index], [n for n in spec.numeric if n in index])
        result = Totals()
        for row in rows:
            row = list(row)
            accumulate(result, spec, {n: row[i] if i < len(row) else None for n, i in index.items()})
        totals[name] = result
    return totals, notes


# ---------- tīkls ----------

@with_retry
def download(url, target):
    """Lejupielādē failu uz diska un atgriež tā SHA-256."""
    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT, 'Accept-Encoding': 'identity'})
    digest, size = hashlib.sha256(), 0
    with urllib.request.urlopen(request, timeout=120) as response, open(target, 'wb') as out:
        while chunk := response.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_SOURCE:
                raise ValueError('avota fails ir pārāk liels pārbaudei')
            digest.update(chunk)
            out.write(chunk)
    return digest.hexdigest()


@with_retry
def fetch_site(base, path):
    if not base.startswith('http'):
        return (Path(base) / path).read_bytes()
    request = urllib.request.Request(base + path, headers={'User-Agent': USER_AGENT, 'Cache-Control': 'no-cache'})
    with urllib.request.urlopen(request, timeout=60) as response:
        data = response.read(MAX_ASSET + 1)
    if len(data) > MAX_ASSET:
        raise ValueError(f'{path} ir pārāk liels')
    return data


def read_asset(base, path):
    data = fetch_site(base, path)
    if path.endswith('.gz') or data[:2] == b'\x1f\x8b':
        import gzip
        data = gzip.decompress(data)
    return json.loads(data)


# ---------- galvenā daļa ----------

@dataclass
class Result:
    title: str
    status: str
    rows: str = ''
    details: list = field(default_factory=list)


def verify_resource(base, dataset, resource, workdir, downloader=download):
    preview = resource['local_preview']
    title = f'{dataset.get("title") or dataset.get("name")} — {resource.get("name") or resource.get("id")}'
    url = preview.get('sourceUrl') or resource.get('url')
    try:
        assets = [read_asset(base, p) for p in asset_paths(preview)]
        if not assets:
            return Result(title, ERROR, details=['vietnē nav atrasts neviens datu fails'])
        specs = site_specs(assets)
        target = Path(workdir) / 'source'
        digest = downloader(url, target)
        changed = preview.get('sourceSha256') not in (None, digest)
        src, notes = source_totals(target, preview.get('sourceFormat') or resource.get('format'), specs)
        site = site_totals(assets, specs)  # pēc source_totals: specs satur tikai abās pusēs esošās kolonnas
    except Exception as exc:  # noqa: BLE001 - viens resurss nedrīkst apturēt pārējos
        return Result(title, ERROR, details=[f'{type(exc).__name__}: {exc}'])
    finally:
        Path(workdir, 'source').unlink(missing_ok=True)
    problems = [p for name in specs for p in compare(site[name], src[name])]
    count = f'{sum(t.row_count() for t in site.values())} / {sum(t.row_count() for t in src.values())}'
    if changed:
        details = ['avota fails mainījies kopš vietnes atjaunošanas (cits SHA-256); nākamā sinhronizācija to atjaunos']
        return Result(title, CHANGED, count, details + problems[:3] + notes)
    return Result(title, MISMATCH if problems else OK, count, problems + notes)


def catalog_age(catalog, now=None):
    fetched = catalog.get('fetchedAt')
    try:
        then = datetime.fromisoformat(fetched)
    except (TypeError, ValueError):
        return None
    now = now or datetime.now(timezone.utc)
    return (now - then).total_seconds() / 86400


def report(results, catalog, base):
    age = catalog_age(catalog)
    counts = {s: sum(r.status == s for r in results) for s in (OK, CHANGED, MISMATCH, ERROR)}
    lines = ['## Vietnes datu pārbaude pret avotu', '',
             f'Vietne: {base} · katalogs atjaunots: {catalog.get("fetchedAt", "nezināms")}', '',
             ' · '.join(f'{s}: {n}' for s, n in counts.items()), '']
    if age is not None and age > STALE_DAYS:
        lines += [f'⚠️ Vietnes katalogs nav atjaunots {age:.0f} dienas.', '']
    lines += ['| Resurss | Rezultāts | Rindas vietnē / avotā | Piezīmes |', '|---|---|---|---|']
    order = {MISMATCH: 0, ERROR: 1, CHANGED: 2, OK: 3}
    for r in sorted(results, key=lambda r: (order[r.status], r.title)):
        notes = '<br>'.join(d.replace('|', '\\|') for d in r.details)
        lines.append(f'| {r.title.replace("|", "/")} | {r.status} | {r.rows} | {notes} |')
    return lines


def main(argv=None, downloader=download):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--site', default=PAGES_URL,
                        help='publicētās vietnes adrese vai lokāla mape (piem. lv/public) ar data/catalog.json')
    parser.add_argument('--only', action='append', default=[], help='pārbaudīt tikai šo resursa ID (var atkārtot)')
    args = parser.parse_args(argv)
    base = args.site if not args.site.startswith('http') or args.site.endswith('/') else args.site + '/'
    try:
        catalog = json.loads(fetch_site(base, 'data/catalog.json'))
    except Exception as exc:  # noqa: BLE001
        print(f'::error::Neizdevās nolasīt vietnes katalogu: {exc}', flush=True)
        return 1
    results = []
    with tempfile.TemporaryDirectory() as workdir:
        for dataset in catalog.get('datasets') or []:
            for resource in dataset.get('resources') or []:
                if not isinstance(resource.get('local_preview'), dict):
                    continue
                if args.only and resource.get('id') not in args.only:
                    continue
                print(f'::group::{resource.get("id")}', flush=True)
                result = verify_resource(base, dataset, resource, workdir, downloader)
                print(f'{result.status} {result.title} {result.rows}', *result.details, sep='\n  ', flush=True)
                print('::endgroup::', flush=True)
                if result.status == MISMATCH:
                    print(f'::error title=Dati nesakrīt::{result.title}', flush=True)
                elif result.status != OK:
                    print(f'::warning title=Datu pārbaude::{result.title}: {result.status}', flush=True)
                results.append(result)
    lines = report(results, catalog, base)
    print('\n'.join(lines))
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as handle:
            handle.write('\n'.join(lines) + '\n')
    return 1 if any(r.status == MISMATCH for r in results) else 0


if __name__ == '__main__':
    sys.exit(main())
