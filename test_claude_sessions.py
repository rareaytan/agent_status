import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from claude_sessions import ClaudeSessionMonitor, claude_state, is_claude
from session_monitor import Monitor
from session_control import perform


class ClaudeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.proc = self.base / 'proc'
        self.process = self.proc / '123'
        self.process.mkdir(parents=True)
        self.root = self.base / 'container'
        self.registry = self.root / 'home/desay/.claude/sessions/7.json'
        self.registry.parent.mkdir(parents=True)
        (self.process / 'root').symlink_to(self.root)
        (self.process / 'cwd').symlink_to('/project')
        (self.process / 'exe').symlink_to('/home/desay/.local/share/claude/versions/2.1.337')
        (self.process / 'cmdline').write_bytes(b'claude\0--resume\0example\0')
        (self.process / 'environ').write_bytes(b'HOME=/home/desay\0')
        (self.process / 'status').write_text('NSpid:\t123\t7\n')
        self.stat('S', '100')
        self.record = {'pid': 7, 'procStart': '100', 'sessionId': 'example',
                       'cwd': '/project', 'name': 'Claude test', 'status': 'busy',
                       'updatedAt': 1796780454944}
        self.write()

    def stat(self, state, start):
        fields = [state] + ['0'] * 19
        fields[19] = start
        (self.process / 'stat').write_text('123 (claude with spaces) ' + ' '.join(fields))

    def write(self):
        self.registry.write_text(json.dumps(self.record))

    def collect(self):
        with patch('claude_sessions.process_location', return_value='容器'):
            return ClaudeSessionMonitor(self.proc).collect()[0]

    def test_recognition_ignores_management_and_shell_strings(self):
        self.assertTrue(is_claude([b'claude', b'--resume', b'id']))
        self.assertTrue(is_claude([b'node', b'/x/@anthropic-ai/claude-code/cli.js']))
        self.assertFalse(is_claude([b'bash', b'-c', b'claude /cli.js']))
        self.assertFalse(is_claude([b'node', b'/tmp/claude.js']))
        for args in [[b'claude', b'--version'], [b'claude', b'agents', b'--json']]:
            self.assertFalse(is_claude(args))

    def test_runtime_statuses_and_unknown_are_not_success_claims(self):
        for status, expected in [('busy', 'working'), ('idle', 'completed'),
                                 ('waiting', 'working'), ('shell', 'working'),
                                 ('future-status', 'unknown'), (None, 'unknown')]:
            self.assertEqual(claude_state({'status': status})[0], expected)
        self.assertIn('等待审批', claude_state({'status': 'waiting', 'waitingFor': 'permission prompt'})[1])
        self.assertIn('等待输入', claude_state({'status': 'waiting', 'waitingFor': 'input needed'})[1])
        self.assertIn('对话框', claude_state({'status': 'waiting', 'waitingFor': 'dialog open'})[1])

    def test_container_pid_mapping_and_process_identity(self):
        row = self.collect()[0]
        self.assertEqual(row['id'], 'claude:123:100')
        self.assertEqual(row['frontend_pid'], 123)
        self.assertEqual(row['name'], 'Claude test')
        self.assertEqual(row['provider'], 'claude')
        self.assertEqual(row['location'], '容器')
        self.assertFalse(row['control_supported'])
        self.assertAlmostEqual(row['updated_at'], 1796780454.944)

    def test_lifecycle_clear_and_exit(self):
        self.assertEqual(self.collect()[0]['status'], 'working')
        key = self.collect()[0]['id']
        self.record.update(status='idle', sessionId='new-after-clear')
        self.write()
        row = self.collect()[0]
        self.assertEqual(row['id'], key)
        self.assertEqual(row['session_id'], 'new-after-clear')
        self.assertEqual(row['status'], 'completed')
        self.assertIsNone(row['outcome'])
        shutil.rmtree(self.process)
        self.assertEqual(self.collect(), [])  # Stale registry alone isn't a session.

    def test_stale_pid_registry_is_not_trusted(self):
        self.record.update(procStart='99', name='Wrong old session', status='idle')
        self.write()
        row = self.collect()[0]
        self.assertEqual(row['status'], 'unknown')
        self.assertNotEqual(row['name'], 'Wrong old session')

    def test_invalid_or_absent_registry_and_stopped_process(self):
        for value in ['{partial', '[]', 'x' * 65537]:
            self.registry.write_text(value)
            self.assertEqual(self.collect()[0]['status'], 'unknown')
        self.registry.unlink()
        self.assertEqual(self.collect()[0]['status'], 'unknown')
        self.write()
        self.stat('T', '100')
        self.assertIn('暂停', self.collect()[0]['status_text'])
        self.stat('Z', '100')
        self.assertEqual(self.collect(), [])

    def test_custom_config_directory(self):
        new = self.root / 'custom/claude/sessions/7.json'
        new.parent.mkdir(parents=True)
        self.registry.rename(new)
        (self.process / 'environ').write_bytes(b'HOME=/home/desay\0CLAUDE_CONFIG_DIR=/custom/claude\0')
        self.assertEqual(self.collect()[0]['status'], 'working')

    def test_snapshot_merges_and_control_rejects_claude(self):
        row = self.collect()[0]
        with patch('session_monitor.discover_endpoints', return_value={}), \
                patch('session_monitor.ProcessSessionMonitor') as codex, \
                patch('session_monitor.ClaudeSessionMonitor') as claude:
            codex.return_value.collect.return_value = ([], [])
            claude.return_value.collect.return_value = ([row], [])
            monitor = Monitor()
            self.assertEqual(monitor.snapshot()['sessions'], [row])
            with self.assertRaisesRegex(RuntimeError, '仅支持状态监控'):
                perform(row['id'])
            monitor.close()


if __name__ == '__main__':
    unittest.main()
