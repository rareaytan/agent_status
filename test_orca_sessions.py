from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from orca_sessions import tree_order
from process_sessions import RolloutState
from session_monitor import Monitor


def stamp(seconds=0):
    return datetime.fromtimestamp(time.time() + seconds, timezone.utc).isoformat()


def record(kind, **payload):
    return json.dumps({'type': kind, 'timestamp': stamp(), 'payload': payload}) + '\n'


def event(kind, turn='own', **attrs):
    return record('event_msg', type=kind, turn_id=turn, **attrs)


class OrcaTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / 'home/desay/.codex'
        (self.home / 'sessions').mkdir(parents=True)
        self.db = sqlite3.connect(str(self.home / 'state_5.sqlite'))
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE threads(id TEXT PRIMARY KEY, source TEXT, rollout_path TEXT, archived INTEGER, model TEXT);
            CREATE TABLE thread_spawn_edges(parent_thread_id TEXT, child_thread_id TEXT PRIMARY KEY, status TEXT);
        """)
        self.path = self.home / 'sessions/rollout-root.jsonl'
        self.path.write_text(record('session_meta', id='root', originator='orca_desktop', cwd='/root') +
                             event('task_started', 'parent'))
        self.endpoint = {'root': str(self.root), 'home': self.home, 'path': self.path,
                         'pid': 100, 'label': '容器'}
        self.records = {1: self.endpoint}
        for mock in [patch('session_monitor.discover_endpoints', return_value={}),
                     patch('process_sessions.discover_stdio_sessions', return_value=self.records),
                     patch('session_monitor.ClaudeSessionMonitor.collect', return_value=([], []))]:
            mock.start()
            self.addCleanup(mock.stop)
        self.monitor = Monitor()
        self.addCleanup(self.monitor.close)

    def spawn(self, key, parent='root', tail=''):
        path = self.home / 'sessions' / ('rollout-' + key + '.jsonl')
        source = {'subagent': {'thread_spawn': {'parent_thread_id': parent, 'agent_nickname': key,
                                               'agent_path': '/root/' + key}}}
        self.db.execute('insert into threads values(?,?,?,0,?)',
                        (key, json.dumps(source), '/' + str(path.relative_to(self.root)), 'test'))
        self.db.execute("insert into thread_spawn_edges values(?,?,'open')", (parent, key))
        self.db.commit()
        path.write_text(record('session_meta', id=key, cwd='/child', source=source, originator='orca_desktop') +
                        record('session_meta', id=parent, cwd='/parent') +
                        event('task_started', 'parent') + event('task_complete', 'parent') +
                        event('thread_settings_applied', thread_id=key) + event('task_started') + tail)
        return path

    def rows(self):
        snapshot = self.monitor.snapshot()
        self.assertEqual(snapshot['errors'], [])
        return snapshot['sessions']

    def test_real_fork_shape_and_dedup(self):
        path = self.spawn('a')
        self.records[2] = dict(self.endpoint, path=path)
        rows = self.rows()
        self.assertEqual([r['id'] for r in rows], ['root', 'a'])
        child = rows[1]
        self.assertEqual((child['cwd'], child['client'], child['status']), ('/child', 'orca', 'working'))
        self.assertEqual(child['parent_id'], 'root')
        self.assertEqual(child['status_source'], 'process_log')
        del self.records[2]
        self.assertEqual(self.rows()[1]['status_source'], 'orca_log')
        self.records.clear()
        self.assertEqual(self.rows(), [])

    def test_historical_events_cannot_complete_new_child(self):
        path = self.spawn('a')
        path.write_text(''.join(path.read_text().splitlines(True)[:4]))
        reader = RolloutState()
        reader.read(path)
        self.assertEqual((reader.id, reader.status, reader.detail), ('a', 'unknown', {}))

    def test_short_task_expiry_reactivation_and_interruption(self):
        self.rows()
        path = self.spawn('b', tail=event('task_complete'))
        self.assertEqual(self.rows()[1]['outcome'], 'completed')
        with patch('orca_sessions.time.time', return_value=time.time() + 12):
            self.assertEqual(len(self.rows()), 1)
        with path.open('a') as f:
            f.write(event('task_started', 'again') + event('task_complete', 'old'))
        self.assertEqual(self.rows()[1]['status'], 'working')
        with path.open('a') as f:
            f.write(event('turn_aborted', 'again'))
        self.assertEqual(self.rows()[1]['outcome'], 'interrupted')

    def test_tree_and_database_fallback(self):
        self.spawn('b')
        self.spawn('a', 'b')
        self.spawn('c')
        self.spawn('foreign', 'missing')
        self.db.execute('drop table thread_spawn_edges')
        self.db.commit()
        rows = self.rows()
        self.assertEqual([r['id'] for r in rows], ['root', 'b', 'a', 'c'])
        self.assertEqual(rows[2]['depth'], 2)
        self.assertEqual(rows[2]['parent_name'], 'b')
        self.assertEqual(rows[2]['root_name'], rows[0]['name'])
        self.assertTrue(all(r['location'] == '容器' for r in rows))

    def test_history_archive_wrong_identity_and_closed_root(self):
        self.spawn('old', tail=event('task_complete'))
        self.monitor.process_sessions.children.started = time.time() + 1
        self.spawn('archived')
        self.db.execute("update threads set archived=1 where id='archived'")
        self.db.commit()
        self.spawn('wrong').write_text(record('session_meta', id='another') + event('task_started'))
        self.assertEqual(len(self.rows()), 1)
        self.records.clear()
        self.assertEqual(self.rows(), [])

    def test_non_orca_and_adopted_session(self):
        self.path.write_text(record('session_meta', id='root', originator='T3 Code'))
        self.spawn('a')
        self.assertEqual(len(self.rows()), 1)
        self.endpoint['orca'] = True
        self.assertEqual(len(self.rows()), 2)

    def test_idle_open_child_expires_but_grandchild_stays_grouped(self):
        path = self.spawn('b', tail=event('task_complete'))
        self.records[2] = dict(self.endpoint, path=path)
        self.spawn('a', 'b')
        with patch('orca_sessions.time.time', return_value=time.time() + 15):
            rows = self.rows()
            self.assertEqual([r['id'] for r in rows], ['root', 'a'])
            self.assertEqual(rows[1]['depth'], 2)
            self.assertEqual(rows[1]['parent_id'], 'b')
            self.assertEqual(rows[1]['root_name'], rows[0]['name'])
        with path.open('a') as stream:
            stream.write(event('task_started', 'again'))
        self.assertEqual(self.rows()[1]['status'], 'working')

    def test_cycle_does_not_hide_rows(self):
        rows = [dict(id=k, parent_id=p, name=k, location='本机') for k, p in [('a', 'b'), ('b', 'a')]]
        self.assertEqual([r['id'] for r in tree_order(rows)], ['a', 'b'])
