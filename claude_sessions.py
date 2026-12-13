"""Read live Claude Code process registries, without hooks or IPC writes.

The registry format is internal and version-dependent. Unknown/missing status
is deliberately not treated as completion. Never read credentials or stdio.
"""

import json
import math
import os
from pathlib import Path

from process_sessions import process_location


def is_claude(command, executable=''):
    words = [os.fsdecode(value) for value in command if value]
    if not words:
        return False
    name = Path(words[0]).name
    node = name in ('node', 'nodejs') and len(words) > 1 and (
        words[1].endswith('/@anthropic-ai/claude-code/cli.js') or
        words[1].endswith('/claude-code/cli.js'))
    native = name in ('claude', 'claude-code') or (
        '/claude/versions/' in executable and name not in ('bash', 'sh', 'python3'))
    if not (native or node):
        return False
    args = words[2:] if node else words[1:]
    # Management/help processes are not conversations.
    if any(flag in args for flag in ('--help', '-h', '--version', '-v')):
        return False
    return not args or args[0] not in (
        'agents', 'auth', 'mcp', 'plugin', 'plugins', 'install', 'update',
        'doctor', 'setup-token', 'logs', 'stop', 'rm', 'attach')


def small_json(path):
    if not path.is_file() or path.stat().st_size > 64 * 1024:
        return None
    with path.open('rb') as stream:
        value = json.loads(stream.read(64 * 1024 + 1))
    return value if isinstance(value, dict) else None


def claude_state(record):
    status = record.get('status')
    if status == 'busy':
        return 'working', '工作中'
    if status == 'waiting':
        reason = record.get('waitingFor')
        reason = reason if isinstance(reason, str) else ''
        if 'permission' in reason:
            text = '等待审批'
        elif reason == 'input needed':
            text = '等待输入'
        elif reason == 'dialog open':
            text = '对话框已打开'
        else:
            text = '等待处理' + (' · ' + reason[:80] if reason else '')
        return 'working', text
    if status == 'idle':
        # Idle means the turn is over, not that the user's goal succeeded.
        return 'completed', '空闲 · 本轮未运行'
    if status == 'shell':
        return 'working', '后台命令仍在运行'
    return 'unknown', '状态待确认'


def _seconds(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value):
            return None
        return value / 1000 if value > 10 ** 11 else value
    return None


class ClaudeSessionMonitor:
    def __init__(self, proc=Path('/proc')):
        self.proc = proc

    def collect(self):
        rows, errors = [], []
        try:
            processes = list(self.proc.iterdir())
        except OSError:
            return rows, errors
        for process in processes:
            if not process.name.isdigit():
                continue
            try:
                if process.stat().st_uid != os.getuid():
                    continue
                command = (process / 'cmdline').read_bytes().split(b'\0')
                if not is_claude(command, os.readlink(str(process / 'exe'))):
                    continue
                fields = (process / 'stat').read_text().rsplit(')', 1)[1].split()
                if fields[0] in ('Z', 'X'):
                    continue
                start = fields[19]
                ns_pids = [int(process.name)]
                for line in (process / 'status').read_text().splitlines():
                    if line.startswith('NSpid:'):
                        ns_pids = [int(pid) for pid in line.split()[1:]]
                env = dict(item.split(b'=', 1) for item in
                           (process / 'environ').read_bytes().split(b'\0') if b'=' in item)
                home = Path(os.fsdecode(env.get(b'CLAUDE_CONFIG_DIR') or
                                        env.get(b'HOME', b'/nonexistent') + b'/.claude'))
                if not home.is_absolute() or '..' in home.parts:
                    continue
                root = process / 'root'
                config = root / str(home).lstrip('/')
                record = None
                for pid in reversed(ns_pids):
                    path = config / 'sessions' / (str(pid) + '.json')
                    try:
                        candidate = small_json(path)
                    except (OSError, ValueError, TypeError):
                        continue
                    if not candidate or candidate.get('pid') != pid:
                        continue
                    # Current Claude records kernel start ticks. Reject PID reuse.
                    if str(candidate.get('procStart', '')) != start:
                        continue
                    record = candidate
                    break
                if record is None:
                    record = {}  # Older releases / registries unavailable.
                cwd = record.get('cwd') or os.readlink(str(process / 'cwd'))
                name = record.get('name') or Path(cwd).name or 'Claude Code'
                state, text = claude_state(record)
                if fields[0] in ('T', 't'):
                    state, text = 'unknown', '进程已暂停'
                # A read racing an exit or PID reuse must not produce a stale row.
                if (process / 'stat').read_text().rsplit(')', 1)[1].split()[19] != start:
                    continue
                updated = _seconds(record.get('updatedAt'))
                rows.append({
                    'id': 'claude:{}:{}'.format(process.name, start),
                    'session_id': record.get('sessionId') or '',
                    'name': ' '.join(str(name).split())[:160],
                    'provider': 'claude', 'status': state, 'status_text': text,
                    'runtime_status': record.get('status') or 'unknown',
                    'flags': [], 'cwd': str(cwd), 'model': '',
                    'location': process_location(process), 'updated_at': updated,
                    'completed_at': None, 'outcome': None, 'summary': '',
                    'status_source': 'claude_registry', 'frontend_pid': int(process.name),
                    'control_supported': False,
                })
            except (OSError, ValueError, TypeError, IndexError):
                # Exits and unreadable process namespaces are normal discovery races.
                continue
        return rows, errors
