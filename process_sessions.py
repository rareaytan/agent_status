"""Observe live stdio-only Codex app servers via their open rollout files.

Never read, duplicate, or write the process's stdio communication descriptors.
Only regular rollout files are opened, with an independent read offset.
"""

from datetime import datetime
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3

from orca_sessions import OrcaChildren, lineage


def is_stdio_server(command):
    if not command or Path(os.fsdecode(command[0])).name != 'codex' or b'app-server' not in command:
        return False
    if b'--managed-daemon' in command or b'daemon' in command:
        return False
    for index, argument in enumerate(command):
        if argument == b'--listen':
            return index + 1 < len(command) and command[index + 1] == b'stdio://'
        if argument.startswith(b'--listen='):
            return argument == b'--listen=stdio://'
    return True  # Default app-server transport, used by the VS Code extension.


def process_location(process):
    try:
        return '本机' if os.readlink(str(process / 'ns/mnt')) == os.readlink('/proc/self/ns/mnt') else '容器'
    except OSError:
        try:
            group = (process / 'cgroup').read_text()
            return '容器' if any(word in group for word in ('docker', 'containerd', 'lxc')) else '本机'
        except OSError:
            return '本机'


def discover_stdio_sessions(proc=Path('/proc')):
    records = {}
    for process in proc.iterdir():
        if not process.name.isdigit():
            continue
        try:
            if process.stat().st_uid != os.getuid():
                continue
            command = (process / 'cmdline').read_bytes().split(b'\0')
            if not is_stdio_server(command):
                continue
            # Distinguish a reused PID from the original frontend instance.
            fields = (process / 'stat').read_text().rsplit(')', 1)[1].split()
            started = fields[19]
            try:
                orca = (proc / fields[1] / 'comm').read_text().strip().startswith('orca-provider')
            except OSError:
                orca = False
            label = process_location(process)
            root = process / 'root'
            for fd in (process / 'fd').iterdir():
                try:
                    target = os.readlink(str(fd))
                    if '/sessions/' not in target or not Path(target).name.startswith('rollout-') or not target.endswith('.jsonl'):
                        continue
                    stat = fd.stat()
                    key = (int(process.name), started, stat.st_dev, stat.st_ino)
                    home = target.split('/sessions/', 1)[0]
                    records[key] = {'path': fd, 'home': root / home.lstrip('/'),
                                    'pid': int(process.name), 'orca': orca, 'label': label, 'root': str(root)}
                except OSError:
                    continue
        except (OSError, IndexError):
            continue
    return records


class RolloutState:
    def __init__(self):
        self.offset = 0
        self.id = None
        self.cwd = ''
        self.model = ''
        self.preview = ''
        self.originator = None
        self.lineage = {}
        self.inherited = False
        self.turn_id = None
        self.status = 'unknown'
        self.updated_at = None
        self.detail = {}

    def read(self, path):
        if path.stat().st_size < self.offset:
            self.__init__()
        with path.open('rb') as stream:
            stream.seek(self.offset)
            while True:
                line = stream.readline()
                if not line or not line.endswith(b'\n'):
                    break  # Revisit a partly appended record on the next refresh.
                self.offset = stream.tell()
                try:
                    record = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(record, dict) or not isinstance(record.get('payload'), dict):
                    continue
                payload = record['payload']
                timestamp = record.get('timestamp')
                if isinstance(timestamp, str):
                    try:
                        self.updated_at = int(datetime.fromisoformat(timestamp.replace('Z', '+00:00')).timestamp())
                    except ValueError:
                        pass
                kind = record.get('type')
                if kind == 'session_meta':
                    # Forked rollouts contain a copy of the parent's session_meta
                    # and old turns. The first header owns the file.
                    if self.id:
                        self.inherited = payload.get('id') != self.id
                        continue
                    self.id = payload.get('id')
                    self.originator = payload.get('originator')
                    self.lineage = lineage(payload.get('source'))
                    self.cwd = payload.get('cwd') or ''
                elif self.inherited:
                    if kind == 'event_msg' and payload.get('thread_id') == self.id:
                        self.inherited = False
                    continue
                elif kind == 'turn_context':
                    self.model = payload.get('model') or self.model
                    self.cwd = payload.get('cwd') or self.cwd
                elif kind == 'response_item' and payload.get('type') == 'message' and payload.get('role') == 'user' and not self.preview:
                    text = ' '.join(str(item.get('text', '')) for item in payload.get('content', []) if isinstance(item, dict))
                    self.preview = ' '.join(text.split())[:160]
                elif kind == 'event_msg':
                    event = payload.get('type')
                    if event == 'task_started':
                        self.status = 'active'
                        self.turn_id = payload.get('turn_id')
                        self.detail = {}
                    elif event in ('task_complete', 'turn_aborted'):
                        turn = payload.get('turn_id')
                        if turn and self.turn_id and turn != self.turn_id:
                            continue
                        self.status = 'idle'
                        self.detail = {'outcome': 'completed' if event == 'task_complete' else 'interrupted',
                                       'completed_at': timestamp,
                                       'summary': str(payload.get('last_agent_message') or '')[:600]}

    def thread(self, metadata, endpoint):
        client = {'orca_desktop': 'orca', 'codex_vscode': 'vscode'}.get(self.originator, 'unknown')
        if endpoint.get('orca'):
            client = 'orca'
        name = self.lineage.get('agent_name') or self.lineage.get('agent_path') or metadata.get('name')
        return {'id': self.id, 'name': name or self.preview or Path(self.cwd).name or self.id,
                'client': client, 'cwd': self.cwd, 'model': metadata.get('model') or self.model,
                'updatedAt': self.updated_at, 'status': {'type': self.status}, **self.lineage}


def session_metadata(home, session_id):
    # mode=ro neither repairs the DB nor writes to VS Code's session metadata.
    for database in sorted(home.glob('state_*.sqlite'), reverse=True):
        try:
            with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=0.05)) as connection:
                columns = {row[1] for row in connection.execute('pragma table_info(threads)')}
                fields = [key for key in ('name', 'title', 'model') if key in columns]
                if not fields:
                    continue
                row = connection.execute('select ' + ','.join(fields) + ' from threads where id=?', (session_id,)).fetchone()
                if row:
                    result = dict(zip(fields, row))
                    result['name'] = result.get('name') or result.get('title')
                    return result
        except (sqlite3.Error, OSError):
            continue
    try:
        name = None
        with (home / 'session_index.jsonl').open('rb') as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if isinstance(record, dict) and record.get('id') == session_id:
                    name = record.get('thread_name') or name
        return {'name': name}
    except OSError:
        return {}


class ProcessSessionMonitor:
    def __init__(self):
        self.readers = {}
        self.children = OrcaChildren()

    def collect(self):
        records = discover_stdio_sessions()
        self.readers = {key: reader for key, reader in self.readers.items() if key in records}
        sessions, errors = [], []
        for key, record in records.items():
            try:
                reader = self.readers.setdefault(key, RolloutState())
                reader.read(record['path'])
                if not reader.id:
                    continue
                metadata = session_metadata(record['home'], reader.id)
                thread = reader.thread(metadata, record)
                sessions.append((thread, record, reader.detail))
            except FileNotFoundError:
                # Normal close/unload race: the next discovery removes this item.
                continue
            except OSError as error:
                errors.append({'location': record['label'], 'message': 'Codex 会话日志：' + str(error)[:180]})
        self.children.supplement(sessions, RolloutState)
        return sessions, errors
