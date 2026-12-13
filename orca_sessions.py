"""Resolve Codex child threads only under live Orca sessions."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import time


COMPLETION_WINDOW = 10
LOG_FRESHNESS = 120


def lineage(source):
    if isinstance(source, str):
        if not source.startswith('{'):
            return {}
        try:
            source = json.loads(source)
        except ValueError:
            return {}
    if not isinstance(source, dict):
        return {}
    agent = source.get('subagent') or source.get('subAgent')
    if not isinstance(agent, dict):
        return {}
    spawn = agent.get('thread_spawn') or agent.get('threadSpawn')
    if not isinstance(spawn, dict):
        return {}
    parent = spawn.get('parent_thread_id') or spawn.get('parentThreadId')
    if not isinstance(parent, str) or not parent:
        return {}
    depth = spawn.get('depth')
    return {'parent_id': parent,
            'depth': depth if isinstance(depth, int) and depth > 0 else 1,
            'agent_name': spawn.get('agent_nickname') or spawn.get('agentNickname'),
            'agent_path': spawn.get('agent_path') or spawn.get('agentPath')}


def descendants(home, roots):
    """Follow indexed edges, including inactive intermediates, without reading prompts."""
    for database in sorted(home.glob('state_*.sqlite'), reverse=True):
        try:
            with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=.05)) as db:
                columns = {r[1] for r in db.execute('pragma table_info(threads)')}
                if not {'id', 'source', 'rollout_path'} <= columns:
                    continue
                fields = ['id', 'source', 'rollout_path'] + [
                    name for name in ('agent_nickname', 'model', 'archived') if name in columns]
                edges = db.execute('pragma table_info(thread_spawn_edges)').fetchall()
                db.row_factory = sqlite3.Row
                if edges:
                    sql = """WITH RECURSIVE children(id) AS (
                        SELECT child_thread_id FROM thread_spawn_edges WHERE parent_thread_id=?
                        UNION SELECT e.child_thread_id FROM thread_spawn_edges e
                        JOIN children c ON e.parent_thread_id=c.id)
                        SELECT e.parent_thread_id, %s FROM threads t
                        JOIN children c ON c.id=t.id JOIN thread_spawn_edges e ON e.child_thread_id=t.id
                    """ % ','.join('t.' + name for name in fields)
                    records = [dict(r) for root in roots for r in db.execute(sql, (root,))]
                else:
                    sql = "SELECT %s FROM threads WHERE source LIKE '%%thread_spawn%%'" % ','.join(fields)
                    records = [dict(r) for r in db.execute(sql)]
        except (sqlite3.Error, OSError):
            continue
        children = defaultdict(list)
        for row in records:
            info = lineage(row['source'])
            parent = row.get('parent_thread_id') or info.get('parent_id')
            children[parent].append((row, info))
        pending = [(root, 0) for root in roots]
        seen = set(roots)
        while pending:
            parent, depth = pending.pop()
            for row, info in children[parent]:
                key = row['id']
                if key in seen:
                    continue
                seen.add(key)
                pending.append((key, depth + 1))
                info.update(parent_id=parent, depth=depth + 1)
                if not row.get('archived'):
                    yield row, info
        return


def ended_at(detail):
    try:
        return datetime.fromisoformat(detail['completed_at'].replace('Z', '+00:00')).timestamp()
    except (AttributeError, KeyError, ValueError, OSError, OverflowError):
        return 0


class OrcaChildren:
    def __init__(self):
        self.started = time.time()
        self.readers = {}

    def supplement(self, sessions, reader_type):
        now = time.time()
        groups = defaultdict(dict)
        present = {thread['id']: thread for thread, _, _ in sessions}
        for thread, endpoint, _ in sessions:
            if thread.get('client') == 'orca' and not thread.get('parent_id'):
                groups[endpoint['home']][thread['id']] = endpoint
        keep = {}
        for home, roots in groups.items():
            owners = {key: key for key in roots}
            for row, info in descendants(home, roots):
                key = row['id']
                root_id = owners[key] = owners[info['parent_id']]
                endpoint = roots[root_id]
                info['root_id'] = root_id
                if key in present:
                    present[key].update(info, client='orca')
                    continue
                if not isinstance(row['rollout_path'], str):
                    continue
                # Map container absolute paths via the owning app-server's mount namespace.
                path = Path(endpoint['root']) / row['rollout_path'].lstrip('/')
                try:
                    if not path.name.startswith('rollout-') or path.suffix != '.jsonl':
                        continue
                    path.resolve().relative_to((home / 'sessions').resolve())
                    stat = path.stat()
                    if not path.is_file() or now - stat.st_mtime > LOG_FRESHNESS:
                        continue
                    identity = (key, stat.st_dev, stat.st_ino)
                    reader = self.readers.get(identity) or reader_type()
                    reader.read(path)
                    keep[identity] = reader
                except (OSError, RuntimeError, ValueError):
                    continue
                if reader.id != key:
                    continue
                if reader.status == 'idle':
                    end = ended_at(reader.detail)
                    if not self.started <= end <= now + 1 or now - end > COMPLETION_WINDOW:
                        continue
                elif reader.status != 'active' or reader.updated_at is None or now - reader.updated_at > LOG_FRESHNESS:
                    continue
                info['agent_name'] = info.get('agent_name') or row.get('agent_nickname')
                thread = reader.thread({'model': row.get('model')}, endpoint)
                thread.update(info, client='orca', inferred_child=True)
                thread['name'] = thread.get('agent_name') or thread.get('agent_path') or key
                sessions.append((thread, endpoint, reader.detail))
                present[key] = thread
        # Orca may retain an idle child's file descriptor for the entire parent lifetime.
        sessions[:] = [(thread, endpoint, detail) for thread, endpoint, detail in sessions
                       if not (thread.get('client') == 'orca' and thread.get('parent_id')
                               and thread['status']['type'] == 'idle'
                               and ended_at(detail) < now - COMPLETION_WINDOW)]
        self.readers = keep


def tree_order(rows):
    """Stable preorder. Missing parents and malformed cycles never hide live rows."""
    rows.sort(key=lambda r: (r['location'], r.get('provider', 'codex'), r['id']))
    by_id = {r['id']: r for r in rows}
    children = defaultdict(list)
    roots = []
    for row in rows:
        parent = by_id.get(row.get('parent_id')) or by_id.get(row.get('root_id'))
        if parent and parent['location'] == row['location']:
            children[parent['id']].append(row)
        else:
            roots.append(row)
    ordered, seen = [], set()
    for root in roots + rows:
        stack = [root]
        while stack:
            row = stack.pop()
            if row['id'] in seen:
                continue
            seen.add(row['id'])
            ordered.append(row)
            for child in reversed(children[row['id']]):
                if child['id'] not in seen:
                    if child.get('parent_id') == row['id']:
                        child['depth'] = row.get('depth', 0) + 1
                        child['parent_name'] = row['name']
                    child['root_name'] = root['name']
                    stack.append(child)
    return ordered
