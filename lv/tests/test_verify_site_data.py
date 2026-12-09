"""Pārbaudes salīdzināšanas skriptam ar fiktīviem (izdomātiem) datiem — bez tīkla."""
import hashlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import verify_site_data as v

try:
    import openpyxl
except ImportError:  # pragma: no cover - CI instalē openpyxl
    openpyxl = None

HEADERS = ['Gads', 'Menesis_Atslega', 'Iestade', 'Summa']
DATA = [['2025', '1', 'A', '10.50'], ['2025', '1', 'B', '4.25'],
        ['2025', '2', 'A', '-3'], ['2026', '1', 'A', '100']]


def sheet(name, rows, decimal='decimal'):
    """Vietnes formāta darblapa: teksts glabāts vārdnīcās, rindās tikai indeksi."""
    fields = [{'id': h, 'type': decimal if h == 'Summa' else 'text', 'dictionary': []} for h in HEADERS]
    encoded = []
    for row in rows:
        out = []
        for f, value in zip(fields, row):
            if value not in f['dictionary']:
                f['dictionary'].append(value)
            out.append(f['dictionary'].index(value))
        encoded.append(out)
    return {'name': name, 'fields': fields, 'rows': encoded, 'total': len(rows)}


class Fixture:
    def __init__(self, tmp):
        self.root = Path(tmp)
        self.site = self.root / 'site'
        (self.site / 'data/x').mkdir(parents=True)
        self.sources = {}
        self.resources = []

    def add(self, rid, fmt, source_bytes, site_sheets, sha=None):
        url = f'https://data.gov.lv/{rid}.{fmt.lower()}'
        self.sources[url] = source_bytes
        paths = []
        for i, s in enumerate(site_sheets):
            path = f'data/x/{rid}-{i}.json'
            (self.site / path).write_text(json.dumps({'schemaVersion': 1, 'sheets': [s]}), encoding='utf-8')
            paths.append({'id': str(i), 'path': path})
        preview = {'sourceUrl': url, 'sourceFormat': fmt, 'reportSheets': paths,
                   'sourceSha256': sha or hashlib.sha256(source_bytes).hexdigest()}
        self.resources.append({'id': rid, 'name': rid, 'local_preview': preview})

    def download(self, url, target):
        Path(target).write_bytes(self.sources[url])
        return hashlib.sha256(self.sources[url]).hexdigest()

    def run(self):
        catalog = {'fetchedAt': '2026-12-09T04:30:00+00:00',
                   'datasets': [{'title': 'Testa kopa', 'resources': self.resources}]}
        (self.site / 'data/catalog.json').write_text(json.dumps(catalog), encoding='utf-8')
        summary = self.root / 'summary.md'
        with patch.dict('os.environ', {'GITHUB_STEP_SUMMARY': str(summary)}), redirect_stdout(io.StringIO()):
            code = v.main(['--site', str(self.site)], downloader=self.download)
        return code, summary.read_text(encoding='utf-8')


def xlsx(rows, caption=True, footer=True, sheet_name='DATI'):
    book = openpyxl.Workbook()
    ws = book.active
    ws.title = sheet_name
    if caption:
        ws.append(['Valsts kases pārskats (izdomāts)'])
        ws.append([])
    ws.append(HEADERS)
    for g, m, iestade, summa in rows:
        ws.append([int(g), int(m), iestade, float(summa)])
    if footer:
        ws.append([None, None, 'Kopā', sum(float(r[3]) for r in rows)])
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def csv_bytes(rows, encoding='cp1257'):
    lines = [';'.join(HEADERS)] + [';'.join(r) for r in rows]
    return ('\r\n'.join(lines) + '\r\n').encode(encoding)


class HelperTests(unittest.TestCase):
    def test_values_are_normalised(self):
        self.assertEqual(v.norm_key(2025.0), '2025')
        self.assertEqual(v.norm_key('2025.0'), '2025')
        self.assertEqual(v.to_decimal(0.1), Decimal('0.1'))
        self.assertEqual(v.to_decimal('1 234,50'), Decimal('1234.50'))
        self.assertIsNone(v.to_decimal('nav'))
        self.assertEqual(v.norm_name('  Menesis_Atslega '), 'menesis_atslega')

    def test_asset_paths_reject_outside_paths(self):
        preview = {'path': 'data/a.json', 'partitions': [{'path': '../x'}], 'reportSheets': [{'path': 'data/b.json'}]}
        self.assertEqual(v.asset_paths(preview), ['data/a.json', 'data/b.json'])


class VerifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.fx = Fixture(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_matching_csv_passes(self):
        self.fx.add('csv-ok', 'CSV', csv_bytes(DATA), [sheet('', DATA)])
        code, text = self.fx.run()
        self.assertEqual(code, 0)
        self.assertIn('| Testa kopa — csv-ok | ✅ sakrīt | 4 / 4 |', text)

    def test_json_envelope_and_partitions(self):
        records = [dict(zip(['gads', 'menesis', 'iestade', 'vertiba'], r)) for r in DATA]
        body = json.dumps({'api': 'x', 'dati': records}).encode()
        site_fields = lambda rows: {**sheet('T', rows), 'fields': [  # noqa: E731
            {**f, 'sourceId': s} for f, s in zip(sheet('T', rows)['fields'], ['gads', 'menesis', 'iestade', 'vertiba'])]}
        # vietnē dati sadalīti pa gadiem (divi faili), avotā viens saraksts
        self.fx.add('json-ok', 'JSON', body, [site_fields(DATA[:3]), site_fields(DATA[3:])])
        code, text = self.fx.run()
        self.assertEqual(code, 0, text)
        self.assertIn('✅ sakrīt | 4 / 4', text)

    @unittest.skipUnless(openpyxl, 'openpyxl nav instalēts')
    def test_xlsx_with_caption_and_total_row_passes(self):
        self.fx.add('xlsx-ok', 'XLSX', xlsx(DATA), [sheet('DATI', DATA)])
        code, text = self.fx.run()
        self.assertEqual(code, 0, text)
        self.assertIn('✅ sakrīt | 4 / 4', text)

    @unittest.skipUnless(openpyxl, 'openpyxl nav instalēts')
    def test_wrong_amount_fails_and_names_month(self):
        wrong = [r[:] for r in DATA]
        wrong[2][3] = '-4'  # vietnē 2025. gada 2. mēnesī summa par 1 lielāka
        self.fx.add('xlsx-bad', 'XLSX', xlsx(DATA), [sheet('DATI', wrong)])
        code, text = self.fx.run()
        self.assertEqual(code, 1)
        self.assertIn('❌ nesakrīt', text)
        self.assertIn('2025/2 Summa: vietnē -4, avotā -3', text)

    def test_missing_row_fails(self):
        self.fx.add('csv-missing', 'CSV', csv_bytes(DATA), [sheet('', DATA[:3])])
        code, text = self.fx.run()
        self.assertEqual(code, 1)
        self.assertIn('2026/1: rindas vietnē 0, avotā 1', text)

    def test_updated_source_is_a_warning_not_a_failure(self):
        self.fx.add('csv-new', 'CSV', csv_bytes(DATA + [['2026', '2', 'B', '7']]),
                    [sheet('', DATA)], sha='0' * 64)
        code, text = self.fx.run()
        self.assertEqual(code, 0)
        self.assertIn('🔄 avots atjaunots', text)

    def test_download_error_is_reported_and_others_continue(self):
        self.fx.add('csv-ok', 'CSV', csv_bytes(DATA), [sheet('', DATA)])
        self.fx.add('broken', 'CSV', b'', [sheet('', DATA)])
        self.fx.sources.pop('https://data.gov.lv/broken.csv')
        code, text = self.fx.run()
        self.assertEqual(code, 0)
        self.assertIn('⚠️ nepārbaudīts', text)
        self.assertIn('✅ sakrīt', text)

    def test_unreadable_catalog_fails(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(v.main(['--site', self.tmp]), 1)


if __name__ == '__main__':
    unittest.main()
