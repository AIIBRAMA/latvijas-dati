"""Exercise reviewed CSV import through its local publication entry point."""
import csv
import hashlib
import io
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from contextlib import redirect_stdout
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import sync_csv_preview as m

DATASET = 'a0000000-0000-0000-0000-000000000001'
RESOURCE = 'b0000000-0000-0000-0000-000000000001'


def encode(rows):
    target = io.StringIO(newline='')
    csv.writer(target, delimiter=';', lineterminator='\r\n').writerows(rows)
    return target.getvalue().encode('utf-8-sig')


def fixture(data, *, headers=('Gads', 'Kods', 'Vērtība'), pad=1, count=1,
            dataset=DATASET, resource=RESOURCE):
    return m.ReviewedSource(dataset, resource, 'fixture.csv',
                            hashlib.sha256(data).hexdigest(), headers, pad, count)


def decoded(sheet):
    return [[sheet['fields'][i]['dictionary'][value] if value is not None else ''
             for i, value in enumerate(row)] for row in sheet['rows']]


class ParserTest(unittest.TestCase):
    def test_preserves_quoted_semicolon_multiline_blank_zero_and_leading_zero(self):
        row = ['2024', '001', 'a; "<tag>"\r\nb']
        other = ['', '0', '']
        data = encode([['Gads', 'Kods', 'Vērtība', ''], [*row, ''], [*other, ''], ['', '', '', '']])
        parsed = m.parse_csv(data, fixture(data, count=2))
        self.assertEqual(decoded(parsed), [row, other])

    def test_source_bytes_change_requires_review(self):
        data = encode([['Gads', 'Kods', 'Vērtība', ''], ['2024', '001', 'a', '']])
        with self.assertRaisesRegex(ValueError, 'bytes changed'):
            m.parse_csv(data + b'\r\n', fixture(data))

    def test_rejects_layout_type_and_size_failures(self):
        header = ['Gads', 'Kods', 'Vērtība', '']
        cases = [
            (encode([header, ['2024', '001', 'a']]), 'width', {}),
            (encode([header, ['2024', '001', 'a', '000']]), 'unlabelled', {}),
            (encode([header, ['2024', '001', '\u202eabc', '']]), 'control', {}),
            (encode([header, ['2024', '001', 'a' * 257, '']]), 'limit', {}),
            (encode([header, ['2024', '001', 'a', '']]), 'count changed', {'count': 2}),
            (encode([['Gads', 'ｇａｄｓ', 'Vērtība', ''], ['2024', '001', 'a', '']]), 'unique after', {'headers': ('Gads', 'ｇａｄｓ', 'Vērtība')}),
            (b'<html>error page</html>', 'header layout', {}),
            (b'a' * (m.MAX_SOURCE + 1), 'byte limit', {}),
        ]
        for data, message, params in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                m.parse_csv(data, fixture(data, **params))

    def test_record_limit_counts_blank_source_rows(self):
        data = encode([['Gads', 'Kods', 'Vērtība', ''], ['', '', '', ''],
                       ['', '', '', ''], ['2024', '001', 'a', '']])
        with patch.object(m, 'MAX_ROWS', 2), self.assertRaisesRegex(ValueError, 'record limit'):
            m.parse_csv(data, fixture(data))


class PublicationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.inbox = self.root / 'sources'
        self.inbox.mkdir()
        self.catalog_path = self.root / 'public/data/catalog.json'
        self.data = encode([['Gads', 'Kods', 'Vērtība', ''], ['2024', '001', 'a', '']])
        self.sources = [fixture(self.data), fixture(self.data, resource='b0000000-0000-0000-0000-000000000002')]
        self.sources = [replace(s, table_sha256=m.sha256(m.json_bytes(m.parse_csv(self.data, s)))) for s in self.sources]
        self.previous_pointer = {'sourceFormat': 'XLSX', 'path': 'old-verified-preview.json'}
        self.datasets = [{'id': DATASET, 'organization': {'name': 'iub'}, 'license_id': 'CC0-1.0',
                          'resources': [{'id': s.resource_id, 'url': s.url, 'format': 'CSV'} for s in self.sources]
                          + [{'id': 'other', 'local_preview': self.previous_pointer}]}]
        self.catalog_path.parent.mkdir(parents=True)
        self.save_catalog()
        for source in self.sources:
            (self.inbox / f'{source.resource_id}.csv').write_bytes(self.data)

    def save_catalog(self):
        self.catalog_path.write_text(json.dumps({'datasets': self.datasets}))

    def do_sync(self):
        return m.sync(self.root, self.inbox, sources=self.sources)

    def test_success_replay_and_unrelated_preview_unchanged(self):
        self.assertEqual(len(self.do_sync()), 2)
        published = self.catalog_path.read_bytes()
        target = json.loads(published)['datasets'][0]['resources']
        self.assertEqual(target[2]['local_preview'], self.previous_pointer)
        for source, record in zip(self.sources, target):
            preview = record['local_preview']
            self.assertEqual(preview['sourceFormat'], 'CSV')
            self.assertEqual(preview['licenseId'], 'CC0-1.0')
            payload = json.loads((self.root / 'public' / preview['path']).read_bytes())
            self.assertEqual(payload['sourceUrl'], source.url)
            self.assertEqual(payload['sourceSha256'], source.sha256)
            self.assertEqual(payload['convertedAt'], preview['convertedAt'])
            self.assertEqual(decoded(payload['sheets'][0]), [['2024', '001', 'a']])
        self.do_sync()
        self.assertEqual(self.catalog_path.read_bytes(), published)

    def test_failed_last_source_preserves_all_previously_published_bytes(self):
        self.do_sync()
        before = {p: p.read_bytes() for p in (self.root / 'public').rglob('*.json')}
        (self.inbox / f'{self.sources[-1].resource_id}.csv').write_bytes(b'wrong upstream')
        with self.assertRaisesRegex(ValueError, 'bytes changed'):
            self.do_sync()
        self.assertEqual({p: p.read_bytes() for p in (self.root / 'public').rglob('*.json')}, before)

    def test_changed_source_url_license_or_other_preview_writes_nothing(self):
        dataset = self.datasets[0]
        original = dataset['resources'][0].copy()
        for changed, message in [
            ({'url': 'https://other.example/fixture.csv'}, 'address or format'),
            ({'format': 'HTML'}, 'address or format'),
            ({'local_preview': self.previous_pointer}, 'another preview type'),
        ]:
            dataset['resources'][0] = {**original, **changed}
            self.save_catalog()
            before = self.catalog_path.read_bytes()
            with self.assertRaisesRegex(ValueError, message):
                self.do_sync()
            self.assertEqual(self.catalog_path.read_bytes(), before)
            self.assertFalse((self.root / 'public/data/csv').exists())
        dataset['resources'][0] = original
        dataset['license_id'] = 'other'
        self.save_catalog()
        with self.assertRaisesRegex(ValueError, 'publisher or license'):
            self.do_sync()

    def test_valid_datastore_candidate_is_not_replaced(self):
        self.datasets[0]['resources'][0]['datastore_active'] = True
        self.save_catalog()
        self.assertEqual(self.do_sync(), [(self.sources[1].resource_id, 1)])
        target = json.loads(self.catalog_path.read_bytes())['datasets'][0]['resources']
        self.assertNotIn('local_preview', target[0])

    def make_published(self):
        self.do_sync()
        manifest = json.loads(self.catalog_path.read_bytes())
        previews = [r['local_preview'] for r in manifest['datasets'][0]['resources'][:2]]
        encoded = {p['path']: (self.root / 'public' / p['path']).read_bytes() for p in previews}
        self.save_catalog()  # A fresh run has just rebuilt the base catalogue.
        return manifest, previews, encoded

    def run_standby(self, manifest, files):
        with patch.object(m, 'download', side_effect=TimeoutError('read timeout')), \
             patch.object(m, 'fetch_pages', side_effect=lambda path, limit: m.json_bytes(manifest) if path == 'data/catalog.json' else files[path]):
            return m.sync(self.root, sources=self.sources, allow_standby=True)

    def test_timeout_first_launch_is_only_allowed_if_published_catalogue_proves_absence(self):
        clean = self.catalog_path.read_bytes()
        self.assertEqual(self.run_standby(json.loads(clean), {}), [])
        self.assertEqual(self.catalog_path.read_bytes(), clean)
        # Even when neither the source nor the published site answers, the run continues
        # without these previews instead of failing the whole publication.
        with patch.object(m, 'download', side_effect=TimeoutError), patch.object(m, 'fetch_pages', side_effect=OSError):
            self.assertEqual(m.sync(self.root, sources=self.sources, allow_standby=True), [])
        self.assertEqual(self.catalog_path.read_bytes(), clean)

    def test_standby_retains_both_exact_files_and_marks_catalogue(self):
        manifest, _, files = self.make_published()
        self.assertEqual(len(self.run_standby(manifest, files)), 2)
        for resource in json.loads(self.catalog_path.read_bytes())['datasets'][0]['resources'][:2]:
            prev = resource['local_preview']
            self.assertTrue(prev['snapshotFallback'])
            self.assertEqual(prev['snapshotFallbackReason'], 'source-unavailable')
            self.assertEqual((self.root / 'public' / prev['path']).read_bytes(), files[prev['path']])

    def test_standby_partial_or_forged_fails_closed(self):
        manifest, previews, files = self.make_published()
        clean = self.catalog_path.read_bytes()
        missing = manifest['datasets'][0]['resources'][1].pop('local_preview')
        # One source without a published copy no longer blocks the other one.
        self.assertEqual(self.run_standby(manifest, files), [(self.sources[0].resource_id, 1)])
        self.save_catalog()
        clean = self.catalog_path.read_bytes()
        manifest['datasets'][0]['resources'][1]['local_preview'] = missing
        p = previews[0]
        body = json.loads(files[p['path']])
        body['sheets'][0]['fields'][1]['dictionary'][0] = '002'
        files[p['path']] = m.json_bytes(body)
        # A forged copy is rejected (checksum), only the intact source is restored.
        self.assertEqual(self.run_standby(manifest, files), [(self.sources[1].resource_id, 1)])
        target = json.loads(self.catalog_path.read_bytes())['datasets'][0]['resources']
        self.assertNotIn('local_preview', target[0])
        self.save_catalog()
        p['sha256'] = m.sha256(files[p['path']])
        self.assertEqual(self.run_standby(manifest, files), [(self.sources[1].resource_id, 1)])
        self.save_catalog()
        self.assertEqual(self.catalog_path.read_bytes(), clean)

    def test_changed_catalogue_address_skips_only_that_source(self):
        """Regression: a renamed upstream file used to stop the whole sync. An address that is not a
        data.gov.lv file of this resource is never followed; only that source is skipped."""
        manifest, _, files = self.make_published()
        self.datasets[0]['resources'][0]['url'] = 'https://other.example/dati/dataset/x/resource/y/download/new.csv'
        self.save_catalog()
        with patch.object(m, 'download', return_value=self.data), \
             patch.object(m, 'fetch_pages', side_effect=lambda path, limit: m.json_bytes(manifest) if path == 'data/catalog.json' else files[path]):
            result = m.sync(self.root, sources=self.sources, allow_standby=True)
        self.assertEqual(result, [(self.sources[1].resource_id, 1)])
        target = json.loads(self.catalog_path.read_bytes())['datasets'][0]['resources']
        self.assertNotIn('local_preview', target[0])
        self.assertNotIn('snapshotFallback', target[1]['local_preview'])

    def test_content_review_failure_blocks_strict_run(self):
        with patch.object(m, 'download', return_value=b'new, unreviewed source'), patch.object(m, 'fetch_pages') as fetch:
            with self.assertRaisesRegex(ValueError, 'bytes changed'):
                m.sync(self.root, sources=self.sources)
            fetch.assert_not_called()

    def test_changed_bytes_skip_first_launch_or_restore_both_with_review_flag(self):
        initial = json.loads(self.catalog_path.read_bytes())
        with patch.object(m, 'download', return_value=b'new, unreviewed source'), \
             patch.object(m, 'fetch_pages', return_value=m.json_bytes(initial)):
            self.assertEqual(m.sync(self.root, sources=self.sources, allow_standby=True), [])
        manifest, _, files = self.make_published()
        with patch.object(m, 'download', return_value=b'new, unreviewed source'), \
             patch.object(m, 'fetch_pages', side_effect=lambda path, limit: m.json_bytes(manifest) if path == 'data/catalog.json' else files[path]):
            self.assertEqual(len(m.sync(self.root, sources=self.sources, allow_standby=True)), 2)
        for resource in json.loads(self.catalog_path.read_bytes())['datasets'][0]['resources'][:2]:
            preview = resource['local_preview']
            self.assertEqual(preview['snapshotFallbackReason'], 'source-changed')
            self.assertEqual((self.root / 'public' / preview['path']).read_bytes(), files[preview['path']])


class AutomaticSourceTest(PublicationTest):
    """Scheduled run: moved files are found in the catalogue, same-shaped new versions are accepted,
    and everything that needs a person is written to the run report."""

    def setUp(self):
        super().setUp()
        self.report = self.root / 'report.jsonl'
        patcher = patch.dict('os.environ', {'SYNC_REPORT': str(self.report)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def entries(self):
        return m.source_report.read(self.report)

    def kinds(self, resource=RESOURCE):
        return [e['kind'] for e in self.entries() if e['key'] == resource]

    def run_auto(self, download, manifest=None, files=None):
        manifest = manifest or json.loads(self.catalog_path.read_bytes())
        files = files or {}
        calls = []

        def fake_download(source):
            calls.append(source.url)
            return download(source) if callable(download) else download
        with patch.object(m, 'download', side_effect=fake_download), \
             patch.object(m, 'fetch_pages', side_effect=lambda path, limit: m.json_bytes(manifest) if path == 'data/catalog.json' else files[path]), \
             redirect_stdout(io.StringIO()):
            result = m.sync(self.root, sources=self.sources, allow_standby=True)
        return result, calls

    def preview(self, index=0):
        return json.loads(self.catalog_path.read_bytes())['datasets'][0]['resources'][index]['local_preview']

    def test_moved_file_is_found_through_the_catalogue(self):
        new_url = f'https://data.gov.lv/dati/lv/dataset/{DATASET}/resource/{RESOURCE}/download/fixture-2026.csv'
        self.datasets[0]['resources'][0]['url'] = new_url
        self.save_catalog()
        result, calls = self.run_auto(self.data)
        self.assertEqual(len(result), 2)
        self.assertIn(new_url, calls)
        self.assertEqual(self.preview()['sourceUrl'], new_url)
        self.assertNotIn('snapshotFallback', self.preview())
        self.assertEqual(self.kinds(), ['moved', 'ok'])

    def test_replaced_resource_is_found_by_name_pattern(self):
        new_id = 'c0000000-0000-0000-0000-000000000009'
        old = self.datasets[0]['resources'][0]
        old.update(id=new_id, url=f'https://data.gov.lv/dati/dataset/{DATASET}/resource/{new_id}/download/Fixture.CSV')
        self.save_catalog()
        result, _ = self.run_auto(self.data)
        self.assertIn((new_id, 1), result)
        self.assertTrue(self.preview()['path'].startswith(f'data/csv/{new_id}-v1-'))
        payload = json.loads((self.root / 'public' / self.preview()['path']).read_bytes())
        self.assertEqual(payload['resourceId'], new_id)
        self.assertEqual(self.kinds(), ['moved', 'ok'])

    def test_removed_resource_without_a_clear_replacement_is_reported(self):
        self.datasets[0]['resources'][0]['id'] = 'c0000000-0000-0000-0000-000000000009'
        self.datasets[0]['resources'][0]['url'] = 'https://data.gov.lv/dati/dataset/x/resource/y/download/other-name.csv'
        self.save_catalog()
        result, _ = self.run_auto(self.data)
        self.assertEqual(result, [(self.sources[1].resource_id, 1)])
        self.assertEqual(self.kinds(), ['not-found'])

    def test_new_version_with_same_columns_is_published_automatically(self):
        newer = encode([['Gads', 'Kods', 'Vērtība', ''], ['2024', '001', 'a', ''], ['2025', '002', 'b', '']])
        result, _ = self.run_auto(newer)
        self.assertEqual(result, [(RESOURCE, 2), (self.sources[1].resource_id, 2)])
        preview = self.preview()
        self.assertEqual(preview['sourceSha256'], m.sha256(newer))
        self.assertEqual(preview['path'], f'data/csv/{RESOURCE}-v1-{m.sha256(newer)}.json')
        self.assertNotIn('snapshotFallback', preview)
        payload = json.loads((self.root / 'public' / preview['path']).read_bytes())
        self.assertEqual(decoded(payload['sheets'][0]), [['2024', '001', 'a'], ['2025', '002', 'b']])
        self.assertEqual(self.kinds(), ['auto-updated', 'ok'])

    def test_changed_columns_keep_last_copy_and_are_reported(self):
        manifest, _, files = self.make_published()
        renamed = encode([['Gads', 'Kods', 'Summa', ''], ['2024', '001', 'a', '']])
        result, _ = self.run_auto(renamed, manifest, files)
        self.assertEqual(len(result), 2)
        self.assertEqual(self.preview()['snapshotFallbackReason'], 'source-changed')
        problem = [e for e in self.entries() if e['key'] == RESOURCE][0]
        self.assertEqual(problem['kind'], 'schema-changed')
        self.assertIn('Summa', problem['detail'])

    def test_wild_row_count_change_needs_a_person(self):
        many = encode([['Gads', 'Kods', 'Vērtība', '']] + [['2024', str(i), 'a', ''] for i in range(60)])
        result, _ = self.run_auto(many)
        self.assertEqual(result, [])
        self.assertEqual(self.kinds(), ['schema-changed'])
        self.assertIn('Row count', self.entries()[0]['detail'])

    def test_automatically_accepted_copy_is_reused_during_an_outage(self):
        newer = encode([['Gads', 'Kods', 'Vērtība', ''], ['2024', '001', 'a', ''], ['2025', '002', 'b', '']])
        self.run_auto(newer)
        manifest = json.loads(self.catalog_path.read_bytes())
        files = {r['local_preview']['path']: (self.root / 'public' / r['local_preview']['path']).read_bytes()
                 for r in manifest['datasets'][0]['resources'][:2]}
        self.save_catalog()

        def down(source):
            raise TimeoutError('read timeout')
        result, _ = self.run_auto(down, manifest, files)
        self.assertEqual(len(result), 2)
        self.assertEqual(self.preview()['sourceSha256'], m.sha256(newer))
        self.assertEqual(self.preview()['snapshotFallbackReason'], 'source-unavailable')
        # A forged copy with other columns is refused even though its checksum is consistent.
        self.save_catalog()
        path = manifest['datasets'][0]['resources'][0]['local_preview']['path']
        body = json.loads(files[path])
        body['sheets'][0]['fields'][2]['id'] = 'Cits'
        files[path] = m.json_bytes(body)
        manifest['datasets'][0]['resources'][0]['local_preview']['sha256'] = m.sha256(files[path])
        result, _ = self.run_auto(down, manifest, files)
        self.assertEqual(result, [(self.sources[1].resource_id, 2)])

    def test_publisher_or_format_change_is_reported(self):
        self.datasets[0]['resources'][1]['format'] = 'XLSX'
        self.save_catalog()
        self.run_auto(self.data)
        self.assertEqual(self.kinds(self.sources[1].resource_id), ['format-changed'])
        self.datasets[0]['resources'][1]['format'] = 'csv'
        self.datasets[0]['license_id'] = 'other'
        self.save_catalog()
        self.report.unlink()
        self.assertEqual(self.run_auto(self.data)[0], [])
        self.assertEqual({e['kind'] for e in self.entries()}, {'publisher-changed'})


if __name__ == '__main__':
    unittest.main()
