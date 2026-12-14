"""GitHub issues for changed data sources: one per source, no duplicates, closed when fixed."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import report_issues
import source_report


def entry(kind, key='r1', detail='kolonna Summa', title='Mājdzīvnieki: 2026'):
    return {'kind': kind, 'key': key, 'title': title, 'detail': detail, 'script': 'sync_first_preview.py'}


class FakeGitHub:
    def __init__(self, issues=()):
        self.issues = {i['number']: i for i in issues}
        self.calls = []

    def open_issues(self):
        return {report_issues.MARKER.search(i['body']).group(1): i for i in self.issues.values()
                if i.get('state', 'open') == 'open'}

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == 'POST' and path == 'issues':
            number = len(self.issues) + 1
            self.issues[number] = {'number': number, **body}
        elif method == 'PATCH':
            self.issues[int(path.split('/')[1])].update(body)


class ReportIssuesTest(unittest.TestCase):
    def test_opens_one_issue_then_leaves_it_alone_then_closes_it(self):
        github = FakeGitHub()
        report = [entry('moved', detail='adrese mainījusies'), entry('schema-changed'), entry('ok', key='r2')]
        done = report_issues.sync_issues(report, github, 'https://run/1')
        self.assertEqual(len(github.issues), 1)
        issue = github.issues[1]
        self.assertEqual(issue['labels'], ['datu-avots'])
        self.assertIn('jaunā versija neatbilst', issue['title'])
        self.assertIn('lv/scripts/sync_first_preview.py', issue['body'])
        self.assertIn('adrese mainījusies', issue['body'])
        self.assertTrue(done[0].startswith('atvērt'))
        # The next day the same problem: no duplicate, no edit.
        github.calls.clear()
        report_issues.sync_issues(report, github, 'https://run/2')
        self.assertEqual(github.calls, [])
        # The problem changes: the text is updated and a comment explains it.
        report_issues.sync_issues([entry('schema-changed', detail='kolonna Cits')], github)
        self.assertIn('kolonna Cits', github.issues[1]['body'])
        self.assertEqual(len(github.issues), 1)
        # The source works again: comment and close.
        github.calls.clear()
        report_issues.sync_issues([entry('ok')], github)
        self.assertEqual(github.issues[1]['state'], 'closed')
        self.assertIn('Avots atkal', github.calls[0][2]['body'])

    def test_outage_alone_opens_and_closes_nothing(self):
        github = FakeGitHub()
        report_issues.sync_issues([entry('schema-changed')], github)
        github.calls.clear()
        self.assertEqual(report_issues.sync_issues([entry('unavailable')], github), [])
        self.assertEqual(github.calls, [])

    def test_dry_run_without_token_only_prints(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'report.json'
            path.write_text(json.dumps({'entries': [entry('not-found')]}))
            out = io.StringIO()
            with patch.dict('os.environ', {}, clear=True), patch.object(sys, 'argv', ['x', str(path)]), \
                    redirect_stdout(out), patch.object(report_issues.urllib.request, 'urlopen') as net:
                self.assertEqual(report_issues.main(), 0)
            net.assert_not_called()
            self.assertIn('[sausais palaidiens] atvērt: Datu avots', out.getvalue())

    def test_record_writes_journal_and_annotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / 'r.jsonl'
            out = io.StringIO()
            with patch.dict('os.environ', {'SYNC_REPORT': str(journal)}), redirect_stdout(out):
                source_report.record('schema-changed', 'r1', 'Avots', 'kolonna X')
                source_report.record('ok', 'r2', 'Cits')
            self.assertEqual([e['kind'] for e in source_report.read(journal)], ['schema-changed', 'ok'])
            self.assertIn('::warning title=', out.getvalue())
            with self.assertRaises(ValueError):
                source_report.record('nezināms', 'r', 't')


if __name__ == '__main__':
    unittest.main()
