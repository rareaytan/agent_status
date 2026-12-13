import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from process_sessions import (ProcessSessionMonitor, RolloutState,
                              discover_stdio_sessions, is_stdio_server, session_metadata)
from session_monitor import Monitor


def event(kind, turn='current'):
    return {'type': 'event_msg', 'timestamp': '2026-11-04T07:00:00Z',
            'payload': {'type': kind, 'turn_id': turn}}


class ProcessSessionTests(unittest.TestCase):
    def test_stdio_transport_detection(self):
        base = [b'/extension/bin/codex', b'app-server']
        self.assertTrue(is_stdio_server(base + [b'--analytics-default-enabled']))
        self.assertTrue(is_stdio_server(base + [b'--listen', b'stdio://']))
        self.assertTrue(is_stdio_server(base + [b'--listen=stdio://']))
        self.assertFalse(is_stdio_server(base + [b'--listen', b'unix://']))
        self.assertFalse(is_stdio_server(base + [b'--listen=ws://127.0.0.1:1234']))
        self.assertFalse(is_stdio_server(base + [b'--managed-daemon']))
        self.assertFalse(is_stdio_server([b'codex', b'app-server', b'daemon', b'pid-update-loop']))

    def test_incremental_partial_records_turn_identity_and_truncation(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'rollout.jsonl'
            meta = {'type': 'session_meta', 'payload': {'id': 'original-id', 'cwd': '/project'}}
            path.write_text(json.dumps(meta) + '\n' + json.dumps(event('task_started')) + '\n')
            reader = RolloutState()
            reader.read(path)
            self.assertEqual(reader.id, 'original-id')
            self.assertEqual(reader.status, 'active')
            offset = reader.offset
            complete = json.dumps(event('task_complete'))
            with path.open('a') as stream:
                stream.write(complete[:20])
            reader.read(path)
            self.assertEqual(reader.offset, offset)
            self.assertEqual(reader.status, 'active')
            with path.open('a') as stream:
                stream.write(complete[20:] + '\n')
            reader.read(path)
            self.assertEqual(reader.status, 'idle')
            self.assertEqual(reader.detail['outcome'], 'completed')
            with path.open('a') as stream:
                stream.write(json.dumps(event('task_started', 'new')) + '\n')
                stream.write(json.dumps(event('task_complete', 'current')) + '\n')
            reader.read(path)
            self.assertEqual(reader.status, 'active')
            self.assertEqual(reader.detail, {})
            with path.open('a') as stream:
                stream.write('corrupt\n' + json.dumps(event('turn_aborted', 'new')) + '\n')
            reader.read(path)
            self.assertEqual(reader.detail['outcome'], 'interrupted')
            path.write_text(json.dumps(meta) + '\n')
            reader.read(path)
            self.assertEqual(reader.status, 'unknown')

    def test_discovery_only_tracks_live_stdio_rollout_descriptors(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            log = base / 'data/.codex/sessions/rollout-compound-id.jsonl'
            log.parent.mkdir(parents=True)
            log.write_text('{}\n')
            proc = base / 'proc'
            for pid, args in [('10', [b'codex', b'app-server']),
                              ('20', [b'codex', b'app-server', b'--listen', b'unix://'])]:
                process = proc / pid
                (process / 'fd').mkdir(parents=True)
                (process / 'cmdline').write_bytes(b'\0'.join(args))
                (process / 'stat').write_text(pid + ' (codex) ' + ' '.join(['S'] + ['0'] * 18 + ['123']))
                (process / 'root').symlink_to('/')
                (process / 'fd/48').symlink_to(log)
                (process / 'fd/0').symlink_to('socket:[123]')
            with patch('process_sessions.process_location', return_value='容器'):
                records = discover_stdio_sessions(proc)
            self.assertEqual(len(records), 1)
            record = next(iter(records.values()))
            self.assertEqual(record['pid'], 10)
            self.assertEqual(record['label'], '容器')
            (proc / '10/fd/48').unlink()
            self.assertEqual(discover_stdio_sessions(proc), {})

    def test_real_name_precedes_title_and_index_works_without_database(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            database = home / 'state_5.sqlite'
            connection = sqlite3.connect(str(database))
            connection.execute('create table threads(id text, name text, title text, model text)')
            connection.execute('insert into threads values(?,?,?,?)', ('id', '重命名后的会话', '原始提问', 'model'))
            connection.commit()
            connection.close()
            self.assertEqual(session_metadata(home, 'id')['name'], '重命名后的会话')
            database.unlink()
            (home / 'session_index.jsonl').write_text('\n'.join(json.dumps(r) for r in [
                {'id': 'id', 'thread_name': '旧名称'}, {'id': 'id', 'thread_name': '新名称'}]) + '\n')
            self.assertEqual(session_metadata(home, 'id')['name'], '新名称')

    def test_process_exit_removes_session_and_reader_cache(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'rollout.jsonl'
            path.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': 'id'}}) + '\n' +
                            json.dumps(event('task_complete')) + '\n')
            record = {'path': path, 'home': Path(temp), 'pid': 10, 'label': '容器', 'root': '/'}
            monitor = ProcessSessionMonitor()
            with patch('process_sessions.discover_stdio_sessions', return_value={('pid-start-inode',): record}):
                rows, errors = monitor.collect()
                self.assertEqual(rows[0][0]['id'], 'id')
                self.assertEqual(errors, [])
                offset = next(iter(monitor.readers.values())).offset
                monitor.collect()
                self.assertEqual(next(iter(monitor.readers.values())).offset, offset)
            with patch('process_sessions.discover_stdio_sessions', return_value={}):
                self.assertEqual(monitor.collect(), ([], []))
            self.assertEqual(monitor.readers, {})

    def test_snapshot_marks_inference_and_uses_original_metadata_id(self):
        thread = {'id': 'original-id', 'name': 'VS Code task', 'status': {'type': 'idle'}}
        endpoint = {'pid': 42, 'label': '容器'}
        with patch('session_monitor.discover_endpoints', return_value={}), \
                patch('session_monitor.ClaudeSessionMonitor') as claude_monitor, \
                patch('session_monitor.ProcessSessionMonitor') as process_monitor:
            claude_monitor.return_value.collect.return_value = ([], [])
            process_monitor.return_value.collect.return_value = ([(thread, endpoint, {})], [])
            monitor = Monitor()
            row = monitor.snapshot()['sessions'][0]
            self.assertEqual(row['id'], 'original-id')
            self.assertEqual(row['frontend_pid'], 42)
            self.assertEqual(row['status_source'], 'process_log')
            self.assertIn('日志推断', row['status_text'])
            self.assertEqual(row['status'], 'completed')
            monitor.close()


if __name__ == '__main__':
    unittest.main()
