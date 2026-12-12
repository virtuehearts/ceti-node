"""Kit-preview compatibility: the 10 preview tests against the
SQLite-backed hub.autonomy (job.json is now a mirror)."""
import json
import os
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hub import autonomy as a


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def job(self, limit=4):
        return a.create(self.root, 'audit', 'http://localhost:8080/v1', 'mock', max_calls=limit)

    def call(self, name, args):
        return {'content': None, 'tool_calls': [{'id': 'call_1', 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(args)}}]}

    def test_loop(self):
        jid = self.job()
        responses = iter([(self.call('write_file', {'path': 'audit.md', 'content': 'hello'}), {'total_tokens': 10}), ({'content': 'Report written'}, {'total_tokens': 5})])
        result = a.run(self.root, jid, lambda _: next(responses))
        self.assertEqual(result['status'], 'reported')
        self.assertEqual(result['usage']['total_tokens'], 15)
        self.assertEqual((self.root / jid / 'reports/audit.md').read_text(), 'hello')

    def test_budget(self):
        jid = self.job(1)
        result = a.run(self.root, jid, lambda _: (self.call('list_files', {}), {}))
        self.assertEqual(result['status'], 'budget_exhausted')
        self.assertEqual(len(result['pending']), 0)

    def test_resume(self):
        jid = self.job()
        result = a.run(self.root, jid, lambda _: (_ for _ in ()).throw(TimeoutError()))
        self.assertEqual(result['status'], 'interrupted')
        result = a.run(self.root, jid, lambda _: ({'content': 'resumed'}, {}))
        self.assertEqual(result['calls'], 2)
        self.assertEqual(result['status'], 'reported')

    def test_pending_replay(self):
        jid = self.job()
        p = self.root / jid / 'job.json'
        job = json.loads(p.read_text())
        msg = self.call('write_file', {'path': 'report.md', 'content': 'replayed'})
        job['messages'].append({'role': 'assistant', **msg})
        job['pending'] = msg['tool_calls']
        a.atomic(p, job)
        result = a.run(self.root, jid, lambda _: ({'content': 'done'}, {}))
        self.assertEqual(result['status'], 'reported')
        self.assertEqual((p.parent / 'reports/report.md').read_text(), 'replayed')

    def test_host_gate(self):
        with self.assertRaises(PermissionError):
            a.execute(self.root, 'diagnose', {'check': 'gpu'}, False)

    def test_path(self):
        for path in ('../x.md', '/tmp/x.md', 'C:/x.md', 'x.py'):
            with self.assertRaises(ValueError):
                a.safe_file(self.root, path)

    def test_unknown_diagnostic(self):
        with self.assertRaises(ValueError):
            a.diagnostic('flash')

    def test_serial_injection(self):
        with self.assertRaises(ValueError):
            a.diagnostic('cpu', '; reboot')

    def test_symlink(self):
        outside = self.root / 'outside.md'
        outside.write_text('secret')
        sub = self.root / 'sub'
        sub.mkdir()
        (sub / 'link.md').symlink_to(outside)
        with self.assertRaises(ValueError):
            a.safe_file(sub, 'link.md')

    def test_fixed_argv(self):
        with patch('hub.autonomy.shutil.which', return_value='/usr/bin/adb'), patch('hub.autonomy.subprocess.run') as mock:
            mock.return_value.returncode = 0
            mock.return_value.stdout = 'cpu'
            mock.return_value.stderr = ''
            a.diagnostic('cpu', 'serial123')
            self.assertEqual(mock.call_args.args[0], ['/usr/bin/adb', '-s', 'serial123', 'shell', 'cat', '/proc/cpuinfo'])
            self.assertFalse(mock.call_args.kwargs['shell'])

    def test_sqlite_is_primary(self):
        jid = self.job()
        self.assertTrue((self.root / 'jobs.db').exists())
        self.assertTrue((self.root / 'workspaces').is_dir())
        self.assertTrue((self.root / 'checkpoints').is_dir())
        self.assertTrue((self.root / 'receipts').is_dir())
        result = a.run(self.root, jid, lambda _: ({'content': 'done'}, {'total_tokens': 3}))
        for key in ('id', 'status', 'calls', 'usage', 'report', 'error',
                    'pending', 'messages', 'events'):
            self.assertIn(key, result)


if __name__ == '__main__':
    unittest.main()
