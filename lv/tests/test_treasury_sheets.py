import io
import json
import pathlib
import sys
import tempfile
import unittest
import zipfile
from datetime import date
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'scripts'))
import sync_treasury_sheets as treasury
from publish_budget_estimates import json_bytes

XML = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
REL = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
OPEN = next(rid for rid, v in treasury.SOURCES.items() if v[0] == '2026')
CLOSED = next(rid for rid, v in treasury.SOURCES.items() if v[0] == '2019')
NEW_RID = '11111111-2222-4333-8444-555555555555'


def col(i):
    name = ''
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        name = chr(65 + r) + name
    return name


def row(nr, values, numeric_last=False):
    cells = []
    for i, v in enumerate(values):
        if v is None:
            continue
        ref = f'{col(i)}{nr}'
        if numeric_last and i == len(values) - 1:
            cells.append(f'<c r="{ref}"><v>{v}</v></c>')
        else:
            cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{v}</t></is></c>')
    return f'<row r="{nr}">{"".join(cells)}</row>'


def revenue_workbook(year, months):
    data = [row(1, treasury.DATA_HEADERS)]
    for n, month in enumerate(months, 2):
        vals = [year, str(month)] + ['x'] * 28 + ['Euro', '12.5']
        data.append(row(n, vals, numeric_last=True))
    ekk = [row(1, treasury.EKK_HEADERS), row(2, ['01.00', '0010', 'Kods'])]
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w') as z:
        z.writestr('xl/workbook.xml', f'<workbook xmlns="{XML}" xmlns:r="{REL}"><sheets>'
                   '<sheet name="DATI" r:id="rId1"/><sheet name="EKK" r:id="rId2"/></sheets></workbook>')
        z.writestr('xl/_rels/workbook.xml.rels', '<Relationships>'
                   '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/>'
                   '<Relationship Id="rId2" Target="worksheets/sheet2.xml"/></Relationships>')
        z.writestr('xl/worksheets/sheet1.xml', f'<worksheet xmlns="{XML}"><sheetData>{"".join(data)}</sheetData></worksheet>')
        z.writestr('xl/worksheets/sheet2.xml', f'<worksheet xmlns="{XML}"><sheetData>{"".join(ekk)}</sheetData></worksheet>')
    return out.getvalue()


def catalog(extra=()):
    resources = [{'id': rid, 'url': treasury.source_url(rid), 'format': 'XLSX'} for rid in treasury.SOURCES]
    resources += list(extra)
    return {'datasets': [{'id': treasury.DATASET, 'license_id': 'CC0-1.0',
                          'organization': {'name': 'valsts-kase'}, 'resources': resources}]}


class TreasurySheetsTests(unittest.TestCase):
    def test_closed_year_changed_bytes_rejected_before_parser(self):
        with patch.object(treasury, 'download', return_value=b'wrong xlsx'), \
                patch.object(treasury, 'parse_workbook') as parser:
            with self.assertRaisesRegex(ValueError, 'independent review'):
                treasury.fresh(CLOSED, None)
            parser.assert_not_called()

    def test_open_year_accepts_new_month_structurally(self):
        content = revenue_workbook('2026', [1, 2, 11])
        with patch.object(treasury, 'download', return_value=content):
            preview, assets = treasury.fresh(OPEN, None, previous_months=['1', '2'])
        self.assertEqual(preview['reportMonths'], ['1', '2', '11'])
        self.assertEqual(preview['sourceSha256'], treasury.sha(content))
        self.assertEqual(preview['reportSheets'][0]['total'], 3)
        self.assertEqual(len(assets), 2)

    def test_open_year_never_drops_published_months(self):
        content = revenue_workbook('2026', [1, 2])
        with patch.object(treasury, 'download', return_value=content):
            with self.assertRaisesRegex(ValueError, 'dropped already published months'):
                treasury.fresh(OPEN, None, previous_months=['1', '2', '3'])

    def test_open_year_still_validates_year_and_currency(self):
        with patch.object(treasury, 'download', return_value=revenue_workbook('2025', [1])):
            with self.assertRaisesRegex(ValueError, 'year, month or currency'):
                treasury.fresh(OPEN, None)

    def test_new_year_resource_discovered_automatically(self):
        url = treasury.source_url(NEW_RID, '2027')
        with patch.object(treasury, 'datetime') as clock:
            clock.now.return_value.date.return_value = date(2027, 2, 1)
            found = treasury.discover(catalog([{'id': NEW_RID, 'url': url, 'format': 'XLSX'}]))
        self.assertEqual(found[NEW_RID][0], '2027')

    def test_one_failing_year_does_not_block_the_others(self):
        good = revenue_workbook('2026', [1, 2])

        def download(url):
            if '2026' in url:
                return good
            raise TimeoutError('read timeout')

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(treasury, 'download', side_effect=download), \
                patch.object(treasury, 'fetch_pages', return_value=json_bytes(catalog())):
            root = pathlib.Path(tmp)
            cp = root / 'public/data/catalog.json'
            cp.parent.mkdir(parents=True)
            cp.write_bytes(json_bytes(catalog()))
            result = treasury.sync(root=root, allow_standby=True)
            self.assertEqual(list(result), [OPEN])
            saved = json.loads(cp.read_bytes())['datasets'][0]['resources']
            self.assertEqual([r['id'] for r in saved if 'local_preview' in r], [OPEN])

    def test_closed_year_reused_from_published_site_without_download(self):
        content = revenue_workbook('2019', [1])
        with patch.object(treasury, 'download', return_value=content):
            preview, assets = treasury.fresh(NEW_RID, None, '2019')
        prior = catalog()
        res = next(r for r in prior['datasets'][0]['resources'] if r['id'] == CLOSED)
        # Re-key the converted copy to the closed resource as if it had been published earlier.
        fixed_assets = {}
        for path, blob in assets.items():
            value = json.loads(blob)
            value.update(treasury.identity(CLOSED, '2019', treasury.SOURCES[CLOSED][1]), resourceId=CLOSED)
            encoded = json_bytes(value)
            fixed_assets[treasury.asset_path(CLOSED, value['reportSheet'], treasury.sha(encoded))] = (value, encoded)
        pointers = [{'id': v['reportSheet'], 'name': v['sheets'][0]['name'], 'total': v['sheets'][0]['total'],
                     'sha256': treasury.sha(e), 'path': p} for p, (v, e) in fixed_assets.items()]
        res['local_preview'] = {**treasury.identity(CLOSED, '2019', treasury.SOURCES[CLOSED][1]),
                                'convertedAt': preview['convertedAt'], 'reportSheets': pointers,
                                'total': sum(p['total'] for p in pointers)}
        normalized = {v['reportSheet']: treasury.sha(json_bytes(v['sheets'][0])) for v, _ in fixed_assets.values()}

        def fetch(path, limit):
            return json_bytes(prior) if path == 'data/catalog.json' else fixed_assets[path][1]

        with patch.object(treasury, 'fetch_pages', side_effect=fetch), \
                patch.object(treasury, 'NORMALIZED', {**treasury.NORMALIZED, CLOSED: normalized}), \
                patch.object(treasury, 'download') as download:
            got = treasury.update_one(CLOSED, '2019', res, None)
            download.assert_not_called()
        self.assertNotIn('snapshotFallback', got[0])
        self.assertEqual(set(got[1]), set(fixed_assets))


if __name__ == '__main__':
    unittest.main()
