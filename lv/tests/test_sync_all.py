import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import sync_all


class SyncAllTests(unittest.TestCase):
    def run_with(self, codes, catalog='{"datasets":[{"id":"x"}]}', strict=False):
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / 'catalog.json'
            cp.write_text(catalog)
            summary = Path(tmp) / 'summary.md'
            calls = []

            def call(cmd, cwd):
                calls.append(Path(cmd[1]).name)
                return codes[len(calls) - 1]

            steps = tuple((f'step{i}.py', (), f'Solis {i}') for i in range(len(codes)))
            argv = ['sync_all.py'] + (['--strict'] if strict else [])
            with patch.object(sync_all, 'STEPS', steps), patch.object(sync_all, 'CATALOG', cp), \
                    patch.object(sync_all.subprocess, 'call', side_effect=call), \
                    patch.dict('os.environ', {'GITHUB_STEP_SUMMARY': str(summary)}), \
                    patch.object(sys, 'argv', argv), redirect_stdout(io.StringIO()):
                code = sync_all.main()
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


if __name__ == '__main__':
    unittest.main()
