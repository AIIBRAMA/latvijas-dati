import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import sync_all


class SyncAllTests(unittest.TestCase):
    def run_with(self, codes, catalog='{"datasets":[{"id":"x"}]}', strict=False, journal=()):
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / 'catalog.json'
            cp.write_text(catalog)
            summary = Path(tmp) / 'summary.md'
            calls = []

            report = Path(tmp) / 'report.json'

            def call(cmd, cwd, env):
                calls.append(Path(cmd[1]).name)
                with open(env['SYNC_REPORT'], 'a', encoding='utf-8') as handle:
                    for item in journal[len(calls) - 1] if journal else ():
                        handle.write(json.dumps(item) + '\n')
                return codes[len(calls) - 1]

            steps = tuple((f'step{i}.py', (), f'Solis {i}') for i in range(len(codes)))
            argv = ['sync_all.py'] + (['--strict'] if strict else [])
            with patch.object(sync_all, 'STEPS', steps), patch.object(sync_all, 'CATALOG', cp), \
                    patch.object(sync_all, 'REPORT', report), \
                    patch.object(sync_all.subprocess, 'call', side_effect=call), \
                    patch.dict('os.environ', {'GITHUB_STEP_SUMMARY': str(summary), 'SYNC_REPORT': ''}), \
                    patch.object(sys, 'argv', argv), redirect_stdout(io.StringIO()):
                code = sync_all.main()
            self.entries = json.loads(report.read_text())['entries']
            return code, calls, summary.read_text(encoding='utf-8')

    def test_failed_step_does_not_stop_later_steps(self):
        code, calls, report = self.run_with([0, 1, 0])
        self.assertEqual(code, 0)
        self.assertEqual(calls, ['step0.py', 'step1.py', 'step2.py'])
        self.assertIn('| Solis 1 | ❌ kļūda |', report)
        self.assertIn('1 no 3 soļiem neizdevās', report)

    def test_strict_mode_and_broken_catalogue_fail(self):
        self.assertEqual(self.run_with([0, 1], strict=True)[0], 1)
        self.assertEqual(self.run_with([0], catalog='not json')[0], 1)

    def test_source_changes_reach_summary_and_report(self):
        moved = {'kind': 'moved', 'key': 'r1', 'title': 'Mājdzīvnieki', 'detail': 'adrese a | b'}
        broken = {'kind': 'schema-changed', 'key': 'r2', 'title': 'Bezdarbnieki', 'detail': 'kolonna X'}
        code, _, report = self.run_with([0, 1], journal=[[moved], [broken]])
        self.assertEqual(code, 0)
        self.assertIn('## Datu avotu izmaiņas', report)
        self.assertIn('| Bezdarbnieki | ⚠️ jaunā versija neatbilst', report)
        self.assertIn('adrese a \\| b', report)
        kinds = {(e['key'], e['kind']) for e in self.entries}
        self.assertIn(('step:step1.py', 'step-failed'), kinds)
        self.assertIn(('step:step0.py', 'ok'), kinds)
        self.assertIn(('r1', 'moved'), kinds)


if __name__ == '__main__':
    unittest.main()
