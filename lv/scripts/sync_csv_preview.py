"""Convert explicitly reviewed, aggregate CSV files to the local preview format.

Only the reviewed public bytes are eligible for republication. A changed source
requires fresh review, but never removes an existing preview or changes the live
DataStore, XLSX or JSON publication paths. Use one sync process per checkout.
"""
import argparse
import csv
import hashlib
import io
import json
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from net import with_retry
import source_report

from parse_public_table_xlsx import parse_xlsx
from budget_estimate_fallback import MAX_CATALOG, fetch_pages, parse_json, require_digest, timestamp, transient
from publish_budget_estimates import atomic_bytes, exactly_one, json_bytes

ROOT = Path(__file__).resolve().parents[1]
MAX_SOURCE = 1024 * 1024
MAX_PREVIEW = 2 * 1024 * 1024
MAX_ROWS = 5_000
MAX_COLUMNS = 32
MAX_CELL = 256


@dataclass(frozen=True)
class ReviewedSource:
    dataset_id: str
    resource_id: str
    slug: str
    sha256: str
    headers: tuple[str, ...]
    empty_tail_columns: int
    row_count: int
    table_sha256: str | None = None
    organization: str = 'iub'
    publisher: str = 'Iepirkumu uzraudzības birojs'
    delimiter: str = ';'
    encoding: str = 'utf-8-sig'
    preamble: tuple[str, ...] | None = None
    source_format: str = 'CSV'
    sheet_name: str = 'Dati'
    header_row: int = 1
    decimal_columns: tuple[int, ...] = ()
    footer: tuple[str, ...] | None = None
    localized_url: bool = False
    catalog_format: str | None = None
    first_column: int = 0
    xlsx_footer_cells: tuple[str, ...] = ()
    xlsx_footer_merges: tuple[str, ...] = ()
    scope_note: str | None = None
    # A new version of the file with exactly the same columns is published without a manual review
    # (only in the scheduled run). Changed columns, sheet or types still need a person.
    auto_update: bool = True
    # Address found in the live data.gov.lv catalogue (CKAN API) when the file has moved.
    resolved_url: str | None = None

    @property
    def url(self):
        if self.resolved_url:
            return self.resolved_url
        return (f'https://data.gov.lv/dati/{"lv/" if self.localized_url else ""}dataset/{self.dataset_id}'
                f'/resource/{self.resource_id}/download/{self.slug}')


SOURCES = (
    ReviewedSource(
        '51c57e13-312c-44e7-98b6-4bd26802e0e7', 'da897dfc-5b65-40c6-a8c8-d4ca530fa411',
        'pasttju_finanstie_2019.g.1.-4.cet.csv',
        'a057384f4b1b02dcf2604d901de0c65e8bbe8fbcb9a7e7f6b8a10308eebe3f6a',
        ('Gads', 'Ceturksnis', 'Mēnesis',
         'Paziņojums par finansējuma saņēmēja iepirkuma procedūru (skaits)',
         'Paziņojums par finansējuma saņēmēja iepirkuma procedūras pārtraukšanu vai grozījumiem (skaits)',
         'Paziņojums par iepirkuma procedūras rezultātiem (skaits)',
         'Rezultātu paziņojumos norādītā līgumcena (EUR bez PVN)'),
        5, 48, 'c255aca1151c7c5e2bde86453cb6cc9d69705172d442f2a3d4a4e9616ebc6474',
    ),
    ReviewedSource(
        '492363ea-1545-4879-a241-5ce674258d57', '7f70b0fe-835c-4682-9306-66f64f757fba',
        'publikaciju-statistika-izsludinasana-pil-2021-1-cet.csv',
        '1fbb91c24943f496ff90b615ea85b25910073d7258ddbea6dc5a9ef43fd15006',
        ('Gads', 'Ce-turksnis', 'Mēnesis', 'Iepirkuma veids', 'Pēc līgum-cenu sliekšņa',
         'Iepriek-šējais informa-tīvais paziņo-jums (skaits)',
         'Paziņo-jums par plānoto līgumu 9. panta kārtībā (skaits)',
         'Paziņo-jums par metu konkursu (skaits)', 'Paziņojums par līgumu (skaits)',
         'Paziņo-jums par sociāla-jiem un citiem īpašiem pakalpo-jumiem - iepriek-šējais informa-tīvais paziņo-jums (skaits)',
         'Paziņo-jums par sociāla-jiem un citiem īpašiem pakalpo-jumiem - paziņo-jums par līgumu (skaits)',
         'Paziņo-jums par izmai-ņām vai papildu informā-ciju (skaits)'),
        3, 351, '3eab5f4b1f5cfc0e1fd02b23892c8fe10b6040b4ab743798471343e82a2bf0dc',
    ),
)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class SourceChanged(ValueError):
    """The known public source no longer matches the reviewed bytes."""


class SchemaChanged(SourceChanged):
    """The new file has different columns, sheet or column types: a person must look at it."""


class SourceMissing(ValueError):
    """The dataset or resource can no longer be found in the data.gov.lv catalogue."""


class FormatChanged(ValueError):
    """The catalogue now lists the resource in another file format."""


class PublisherChanged(ValueError):
    """Publisher, license or visibility of the dataset changed."""


# Only files hosted by data.gov.lv itself are downloaded, whatever the catalogue says.
ALLOWED_URL = re.compile(r'https://data\.gov\.lv/dati/(?:lv/)?dataset/[0-9a-f-]{36}/resource/[0-9a-f-]{36}/download/[^/?#]+')


@with_retry
def download(source):
    req = urllib.request.Request(source.url, headers={'User-Agent': 'LatvijasDatiExplorer/1.1'})
    with urllib.request.build_opener(NoRedirect()).open(req, timeout=15) as response:
        mime = {'CSV': 'text/csv', 'XLSX': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'}
        if response.status != 200:
            raise ValueError(f'Reviewed CSV endpoint returned HTTP {response.status}')
        if response.headers.get_content_type() != mime.get(source.source_format):
            raise FormatChanged(f'{source.url} now returns {response.headers.get_content_type()!r} '
                                f'instead of {mime.get(source.source_format)!r}')
        return response.read(MAX_SOURCE + 1)


def validate_text(value, limit):
    if len(value) > limit:
        raise ValueError('CSV text limit exceeded')
    if any(unicodedata.category(c) in {'Cc', 'Cf'} and c not in '\r\n\t' for c in value):
        raise ValueError('CSV contains an unsupported control character')


def parse_csv(content, source, *, pinned=True):
    """Parse a reviewed CSV. pinned=False accepts new bytes and another row count, same columns."""
    if len(content) > MAX_SOURCE:
        raise ValueError('CSV byte limit exceeded')
    if pinned and hashlib.sha256(content).hexdigest() != source.sha256:
        raise SourceChanged(f'Reviewed CSV bytes changed; source requires review: {source.resource_id}')
    if source.encoding not in ('utf-8-sig', 'cp1257') or source.delimiter not in (';', ',', '\t'):
        raise ValueError('Unsupported reviewed CSV encoding or delimiter')
    text = content.decode(source.encoding, errors='strict')
    raw = csv.reader(io.StringIO(text, newline=''), delimiter=source.delimiter, strict=True)
    if source.preamble is not None:
        if (not source.preamble or not source.preamble[0] or len(source.preamble) > MAX_COLUMNS
                or any(source.preamble[1:]) or tuple(next(raw, [])) != source.preamble):
            raise ValueError('Reviewed CSV title row changed')
        validate_text(source.preamble[0], MAX_CELL)
    header = next(raw, [])
    width = len(source.headers)
    if not 1 < width <= MAX_COLUMNS or len(header) > MAX_COLUMNS:
        raise ValueError('CSV column limit exceeded')
    expected = [*source.headers, *([''] * source.empty_tail_columns)]
    if header != expected:
        raise ValueError(f'Reviewed CSV header layout changed: expected {expected}, found {header}')
    normalized = [unicodedata.normalize('NFKC', value).strip().casefold() for value in source.headers]
    if any(not value for value in normalized) or len(set(normalized)) != width:
        raise ValueError('CSV headers must be unique after normalization')
    for label in source.headers:
        validate_text(label, MAX_CELL)

    rows = []
    found_footer = False
    dictionaries = [[] for _ in source.headers]
    lookups = [{} for _ in source.headers]
    for row_number, raw_row in enumerate(raw, 2):
        if row_number > MAX_ROWS + 1:
            raise ValueError('CSV record limit exceeded')
        if not raw_row:
            continue
        if len(raw_row) != len(expected):
            raise ValueError(f'CSV record {row_number} width does not match its header')
        if any(raw_row[width:]):
            raise ValueError(f'CSV record {row_number} has data in an unlabelled column')
        if not any(raw_row):
            continue
        if source.footer is not None and tuple(raw_row) == source.footer:
            if (found_footer or (pinned and len(rows) != source.row_count) or not source.footer[0]
                    or any(source.footer[1:])):
                raise ValueError('Unexpected position of reviewed CSV source note')
            validate_text(source.footer[0], MAX_CELL)
            found_footer = True
            continue
        if found_footer:
            raise ValueError('Unexpected data after reviewed CSV source note')
        row = []
        for i, value in enumerate(raw_row[:width]):
            validate_text(value, MAX_CELL)
            if value == '':
                row.append(None)
                continue
            if value not in lookups[i]:
                lookups[i][value] = len(dictionaries[i])
                dictionaries[i].append(value)
            row.append(lookups[i][value])
        rows.append(row)
    if not rows or (pinned and len(rows) != source.row_count) or (source.footer is not None and not found_footer):
        raise ValueError('Reviewed CSV record count changed')
    sheet = {
        'name': 'Dati',
        'fields': [{'id': name, 'type': 'text', 'dictionary': dictionary}
                   for name, dictionary in zip(source.headers, dictionaries)],
        'rows': rows, 'total': len(rows), 'cachedFormulaCount': 0,
        **({'sourceCaption': source.preamble[0]} if source.preamble is not None else {}),
        **({'sourceFooter': source.footer[0]} if found_footer else {}),
    }
    if pinned and source.table_sha256 is not None and sha256(json_bytes(sheet)) != source.table_sha256:
        raise ValueError('Reviewed CSV table digest differs from the expected conversion')
    return sheet


def sha256(content):
    return hashlib.sha256(content).hexdigest()


def check_dataset(dataset, source):
    if (dataset.get('license_id') not in ('CC0-1.0', 'cc-zero') or dataset.get('private', False)
            or (dataset.get('organization') or {}).get('name') != source.organization):
        raise PublisherChanged(f'Reviewed CSV publisher or license changed: {source.resource_id} '
                               f'(license {dataset.get("license_id")!r}, '
                               f'publisher {(dataset.get("organization") or {}).get("name")!r})')


def check_preview_type(resource, source):
    existing = resource.get('local_preview')
    if existing and existing.get('sourceFormat') != source.source_format:
        raise ValueError(f'Will not replace another preview type: {source.resource_id}')


def reviewed_resources(catalog, sources):
    """Strict (review) mode: the catalogue must list exactly the reviewed address and format."""
    selected = {}
    for source in sources:
        dataset = exactly_one(catalog['datasets'], 'id', source.dataset_id, 'CSV dataset')
        resource = exactly_one(dataset['resources'], 'id', source.resource_id, 'CSV resource')
        check_dataset(dataset, source)
        if resource.get('url') != source.url or resource.get('format') != (source.catalog_format or source.source_format):
            raise FormatChanged(f'Reviewed CSV source address or format changed: {source.resource_id}')
        check_preview_type(resource, source)
        selected[source.resource_id] = resource
    return selected


def file_stem(url):
    """'…/majdzivnieki_pa_novadiem_01092026.xlsx' -> 'majdzivnieki_pa_novadiem_#' (dates/numbers ignored)."""
    name = urllib.parse.unquote(str(url).rsplit('/', 1)[-1]).casefold()
    return re.sub(r'[0-9]+', '#', name.rsplit('.', 1)[0])


def format_matches(resource, source):
    """Catalogue format and file extension still say the reviewed format (case ignored)."""
    listed = (resource.get('format') or '').strip().casefold()
    expected = {source.source_format.casefold(), (source.catalog_format or source.source_format).casefold()}
    extension = str(resource.get('url') or '').rsplit('/', 1)[-1].rsplit('.', 1)[-1].casefold()
    return listed in expected and extension == source.source_format.casefold()


def locate(catalog, source, taken=frozenset()):
    """Find a reviewed source in today's data.gov.lv (CKAN) catalogue, following moves.

    The resource is looked up by its permanent id, wherever its file now lives. If the publisher
    replaced the resource with a new one, the single file in the same dataset with the same name
    pattern (numbers such as dates ignored) and format is used instead; resources that another
    reviewed source uses (`taken`) or that already have a preview are never picked.
    Returns (resolved source, dataset, resource, list of changes in plain words).
    """
    datasets = [d for d in catalog['datasets'] if isinstance(d, dict)]
    hits = [(d, r) for d in datasets for r in d.get('resources') or []
            if isinstance(r, dict) and r.get('id') == source.resource_id]
    changes = []
    if len(hits) > 1:
        raise SourceMissing(f'Resource {source.resource_id} is listed {len(hits)} times in the catalogue')
    if hits:
        dataset, resource = hits[0]
        if dataset.get('id') != source.dataset_id:
            changes.append(f'resurss pārvietots uz citu datu kopu: {source.dataset_id} → {dataset.get("id")}')
    else:
        owners = [d for d in datasets if d.get('id') == source.dataset_id]
        if len(owners) != 1:
            raise SourceMissing(f'Dataset {source.dataset_id} and resource {source.resource_id} '
                                'are no longer in the data.gov.lv catalogue')
        dataset = owners[0]
        stem = file_stem(source.slug)
        candidates = [r for r in dataset.get('resources') or [] if isinstance(r, dict)
                      and r.get('id') not in taken and not r.get('local_preview')
                      and file_stem(r.get('url') or '') == stem and format_matches(r, source)]
        if len(candidates) != 1:
            raise SourceMissing(f'Resource {source.resource_id} was removed from dataset {source.dataset_id}; '
                                f'{len(candidates)} files with a similar name ({stem}) found instead')
        resource = candidates[0]
        changes.append(f'resurss aizstāts ar jaunu: {source.resource_id} → {resource.get("id")}')
    check_dataset(dataset, source)
    if not format_matches(resource, source):
        raise FormatChanged(f'Resource {resource.get("id")} is now listed as {resource.get("format")!r} '
                            f'({resource.get("url")}); expected {source.source_format}')
    url = resource.get('url') or ''
    if not ALLOWED_URL.fullmatch(url) or f'/resource/{resource["id"]}/download/' not in url:
        raise SourceMissing(f'Resource {resource.get("id")} no longer points to a data.gov.lv file: {url!r}')
    if url != source.url:
        changes.append(f'adrese mainījusies: {source.url} → {url}')
    check_preview_type(resource, source)
    resolved = replace(source, dataset_id=dataset['id'], resource_id=resource['id'],
                       slug=url.rsplit('/', 1)[-1], resolved_url=url)
    return resolved, dataset, resource, changes


def preview_path(source):
    folder = 'csv' if source.source_format == 'CSV' else 'public-xlsx'
    return f'data/{folder}/{source.resource_id}-v1-{source.sha256}.json'


def provenance(source, converted_at):
    return {'sourceUrl': source.url, 'sourceFormat': source.source_format, 'sourceSha256': source.sha256,
            'convertedAt': converted_at, 'licenseId': 'CC0-1.0', 'publisher': source.publisher,
            **({'previewKind': 'public-reviewed-xlsx-v1'} if source.source_format == 'XLSX' else {})}


def plausible_rows(total, reviewed):
    """A new version may grow (new months) or shrink a little, but not collapse or explode."""
    return reviewed // 2 <= total <= max(reviewed * 3, reviewed + 50)


def accept_new_version(content, source):
    """New bytes, same table: same sheet, same column names in the same order, same column types."""
    if not source.auto_update:
        raise SourceChanged(f'Reviewed bytes changed and automatic updates are off: {source.resource_id}')
    if len(content) > MAX_SOURCE:
        raise SchemaChanged(f'New version exceeds the {MAX_SOURCE} byte limit: {source.resource_id}')
    try:
        if source.source_format == 'XLSX':
            sheet = parse_xlsx(content, source, exact_rows=False)
        else:
            sheet = parse_csv(content, source, pinned=False)
    except (ValueError, KeyError, zipfile.BadZipFile, ET.ParseError, csv.Error) as exc:
        raise SchemaChanged(f'New version does not match the reviewed table layout: {exc}') from exc
    if not plausible_rows(sheet['total'], source.row_count):
        raise SchemaChanged(f'Row count changed too much: reviewed {source.row_count}, now {sheet["total"]}')
    return replace(source, sha256=sha256(content), row_count=sheet['total'], table_sha256=None), sheet


def prepare(selected, source_dir, sources, *, whole_group=False, auto=False):
    """Build all candidate snapshots in memory before writing anything.

    auto=True (scheduled run): a new file version with exactly the reviewed columns is accepted.
    """
    prepared = []
    for source in sources:
        resource = selected[source.resource_id]
        if not whole_group and resource.get('datastore_active') and not resource.get('local_preview'):
            continue
        if source_dir is not None:
            with (source_dir / f'{source.resource_id}.{source.source_format.lower()}').open('rb') as handle:
                content = handle.read(MAX_SOURCE + 1)
        else:
            content = download(source)
        if auto and sha256(content) != source.sha256:
            source, sheet = accept_new_version(content, source)
        elif source.source_format == 'XLSX':
            if len(content) > MAX_SOURCE or sha256(content) != source.sha256:
                raise SourceChanged(f'Reviewed spreadsheet bytes changed; review required: {source.resource_id}')
            sheet = parse_xlsx(content, source)
            if not source.table_sha256 or sha256(json_bytes(sheet)) != source.table_sha256:
                raise ValueError('Reviewed spreadsheet table checksum differs')
        elif source.source_format == 'CSV':
            sheet = parse_csv(content, source)
        else:
            raise ValueError('Unknown reviewed source format')
        converted_at = datetime.now(timezone.utc).isoformat()
        path = preview_path(source)
        fields = provenance(source, converted_at)
        payload = {'schemaVersion': 1, 'resourceId': source.resource_id, **fields, 'sheets': [sheet]}
        if len(json_bytes(payload)) > MAX_PREVIEW:
            raise ValueError('CSV derived table exceeds its size limit')
        prepared.append((resource, path, payload, fields, sheet['total']))
    return prepared


def published_preview(catalog, resource_id):
    hits = [r for d in catalog.get('datasets') or [] if isinstance(d, dict)
            for r in d.get('resources') or [] if isinstance(r, dict) and r.get('id') == resource_id]
    return hits[0].get('local_preview') if len(hits) == 1 else None


def obtain_cached(selected, sources, previous=None):
    """The copies this site already published, each verified again before it is reused.

    A copy of the reviewed bytes must match the reviewed table checksum. A copy of a newer,
    automatically accepted version must have exactly the reviewed columns and an intact checksum.
    """
    if previous is None:
        previous = parse_json(fetch_pages('data/catalog.json', MAX_CATALOG))
    prior = {s.resource_id: published_preview(previous, s.resource_id) for s in sources}
    prior = {rid: p for rid, p in prior.items() if p}
    if not prior:
        if any(r.get('local_preview') for r in selected.values()):
            raise ValueError('Existing CSV previews cannot be verified in the published catalogue')
        return []  # First launch only: published catalogue demonstrably has neither preview.
    if set(prior) != set(selected):
        raise ValueError('Published CSV standby is incomplete; refusing partial preview coverage')
    prepared = []
    for source in sources:
        old = prior[source.resource_id]
        if not isinstance(old, dict):
            raise ValueError('Published CSV standby has an invalid entry')
        old_sha = require_digest(old.get('sourceSha256'))
        old_url = old.get('sourceUrl')
        if old_url != source.url and not ALLOWED_URL.fullmatch(old_url or ''):
            raise ValueError('Published CSV standby has an unexpected source address')
        reviewed = old_sha == source.sha256
        copy = replace(source, sha256=old_sha, resolved_url=old_url)
        path = preview_path(copy)
        total = old.get('total')
        if (old.get('path') != path or type(total) is not int or
                (total != source.row_count if reviewed else not plausible_rows(total, source.row_count))):
            raise ValueError('Published CSV standby has an invalid path or row count')
        timestamp(old.get('convertedAt'))
        fields = provenance(copy, old['convertedAt'])
        if any(old.get(k) != v for k, v in fields.items()):
            raise ValueError('Published CSV standby has unexpected provenance')
        digest = require_digest(old.get('sha256'))
        encoded = fetch_pages(path, MAX_PREVIEW)
        if sha256(encoded) != digest:
            raise ValueError('Published CSV standby has an invalid payload checksum')
        payload = parse_json(encoded)
        sheets = payload.get('sheets')
        if not isinstance(sheets, list) or len(sheets) != 1 or not isinstance(sheets[0], dict):
            raise ValueError('Published CSV standby does not match the independently reviewed table')
        if reviewed:
            table_ok = bool(source.table_sha256) and sha256(json_bytes(sheets[0])) == source.table_sha256
        else:
            sheet = sheets[0]
            table_ok = (isinstance(sheet.get('fields'), list) and isinstance(sheet.get('rows'), list) and
                        [f.get('id') if isinstance(f, dict) else None for f in sheet['fields']] == list(source.headers)
                        and sheet.get('total') == total == len(sheet['rows']))
        if not table_ok or json_bytes({'schemaVersion': 1, 'resourceId': source.resource_id, **fields,
                                       'sheets': sheets}) != encoded:
            raise ValueError('Published CSV standby does not match the independently reviewed table')
        prepared.append((selected[source.resource_id], path, payload, fields, total))
    return prepared


def _published_catalog_loader():
    """Fetch the currently published catalogue at most once per run."""
    cache = {}

    def load():
        if 'value' not in cache:
            cache['value'] = parse_json(fetch_pages('data/catalog.json', MAX_CATALOG))
        return cache['value']
    return load


def _cached_one(selected, source, published):
    """Previously published, verified copy of one source, or None when there is none."""
    found = obtain_cached(selected, (source,), published())
    return found[0] if found else None


def problem_kind(exc):
    """Which report entry an error becomes (see source_report.py)."""
    if isinstance(exc, SourceMissing):
        return 'not-found'
    if isinstance(exc, FormatChanged):
        return 'format-changed'
    if isinstance(exc, PublisherChanged):
        return 'publisher-changed'
    if isinstance(exc, urllib.error.HTTPError) and exc.code in (404, 410):
        return 'not-found'
    if isinstance(exc, OSError) or transient(exc):
        return 'unavailable'
    return 'schema-changed'


def prepare_each(catalog, sources):
    """Scheduled-run mode: every source succeeds or fails on its own.

    0. the resource is found in today's catalogue by id (or by name pattern), wherever it moved;
    1. fresh bytes from the official source: the reviewed ones, or a new version with the same columns;
    2. otherwise the copy this site already published (verified by checksum);
    3. otherwise the source is skipped with a warning — the other sources still publish.
    Every outcome is written to the run report, which can open or close a GitHub issue.
    """
    published = _published_catalog_loader()
    taken = frozenset(s.resource_id for s in sources)
    prepared = []
    for original in sources:
        key = original.resource_id
        try:
            source, dataset, resource, changes = locate(catalog, original, taken)
        except ValueError as exc:
            source_report.record(problem_kind(exc), key, original.slug, str(exc))
            print(f'::warning::Skipping reviewed source (catalogue entry changed): {exc}', flush=True)
            continue
        title = f'{dataset.get("title") or dataset.get("id")}: {resource.get("name") or source.slug}'
        if changes:
            source_report.record('moved', key, title, '; '.join(changes), url=source.url)
        selected = {source.resource_id: resource}
        try:
            fresh = prepare(selected, None, (source,), whole_group=True, auto=True)
        except (OSError, ValueError) as exc:
            kind = problem_kind(exc)
            reason = 'source-unavailable' if kind == 'unavailable' else 'source-changed'
            source_report.record(kind, key, title, str(exc), url=source.url)
            print(f'::warning::Reviewed CSV sources not updated ({reason}): {exc}', flush=True)
        else:
            for item in fresh:
                if item[2]['sourceSha256'] != original.sha256:
                    source_report.record('auto-updated', key, title,
                                         f'{item[4]} rindas (pārbaudītajā versijā {original.row_count}), '
                                         'kolonnas nemainītas', url=source.url)
            source_report.record('ok', key, title, url=source.url)
            prepared.extend((*item, None) for item in fresh)
            continue
        try:
            cached = _cached_one(selected, source, published)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f'::warning::No verified published copy for {source.resource_id}: {exc}', flush=True)
            continue
        if cached is None:
            print(f'::warning::No previously published preview for {source.resource_id}; skipped.', flush=True)
            continue
        prepared.append((*cached, reason))
    return prepared


def sync(root, source_dir=None, *, sources=SOURCES, allow_standby=False):
    public = root / 'public'
    catalog_path = public / 'data/catalog.json'
    catalog = json.loads(catalog_path.read_bytes())
    if allow_standby and source_dir is None:
        prepared = prepare_each(catalog, sources)
    else:
        # Strict/offline mode: the whole cohort must pass, nothing is written otherwise.
        selected = reviewed_resources(catalog, sources)
        prepared = [(*item, None) for item in prepare(selected, source_dir, sources, whole_group=allow_standby)]
    # Existing content-addressed targets with matching data keep their time stamp.
    # Refuse to overwrite an unexpected file identity or a manually corrupted copy.
    writes = []
    for resource, path, payload, fields, total, fallback_reason in prepared:
        target = public / path
        if target.exists():
            previous = json.loads(target.read_bytes())
            previous_time = previous.get('convertedAt')
            if not isinstance(previous_time, str) or not previous_time:
                raise ValueError(f'Existing CSV snapshot missing provenance: {resource["id"]}')
            if not fallback_reason:
                payload['convertedAt'] = fields['convertedAt'] = previous_time
            if previous != payload:
                raise ValueError(f'Existing CSV snapshot differs from reviewed contents: {resource["id"]}')
        else:
            writes.append((target, json_bytes(payload)))
        resource['local_preview'] = {'path': path, **fields, 'total': total, 'sha256': sha256(json_bytes(payload))}
        if fallback_reason:
            resource['local_preview']['snapshotFallback'] = True
            resource['local_preview']['snapshotFallbackReason'] = fallback_reason
    for target, content in writes:
        atomic_bytes(target, content)
    if prepared:
        atomic_bytes(catalog_path, json_bytes(catalog))
    return [(item[0]['id'], item[4]) for item in prepared]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--source-dir', type=Path, help='Use reviewed CSV files named RESOURCE_ID.csv')
    parser.add_argument('--allow-standby', action='store_true', help='Allow both verified published previews during an outage')
    args = parser.parse_args()
    for resource_id, rows in sync(ROOT, args.source_dir, allow_standby=args.allow_standby):
        print(f'{resource_id}: {rows} reviewed CSV rows', flush=True)


if __name__ == '__main__':
    main()
