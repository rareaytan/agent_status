#!/usr/bin/env python3
"""Explicit user action: exit one terminal client, or interrupt one IDE turn."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
import socket
import struct
import time
import uuid

from app_server_client import AppServerClient
from process_sessions import ProcessSessionMonitor


# DEC private mode resets: mouse events/encodings and focus reporting. These
# are terminal output, never injected keyboard input (TIOCSTI).
TERMINAL_INPUT_RESET = b''.join(
    ('\x1b[?%dl' % mode).encode('ascii')
    for mode in (1000, 1001, 1002, 1003, 1004, 1005, 1006, 1015, 1016)
)


def shell_owns_terminal(fd, proc):
    """Only clean up once an interactive shell has reclaimed this exact PTY."""
    tty = os.fstat(fd)
    # tcgetpgrp(slave) requires the caller to share the controlling session.
    # This controller runs from GNOME, so read the kernel's /proc stat instead.
    for foreground in proc.iterdir():
        if not foreground.name.isdigit():
            continue
        try:
            if foreground.stat().st_uid != os.getuid():
                continue
            if (foreground / 'exe').resolve(strict=True).name not in (
                    'bash', 'dash', 'sh', 'zsh', 'fish', 'ksh', 'mksh'):
                continue
            identity = process_identity(foreground)
            if identity['state'] in ('T', 't', 'Z') or identity['pgrp'] != identity['foreground']:
                continue
            shell_tty = (foreground / 'fd/0').stat()
            if (tty.st_dev, tty.st_ino) == (shell_tty.st_dev, shell_tty.st_ino):
                return True
        except (OSError, ValueError, IndexError):
            continue
    return False


@contextmanager
def terminal_cleanup(process, proc):
    # Pin the client's actual terminal before it disappears, including clients
    # in containers whose /dev/pts path differs from the host's mount namespace.
    try:
        fd = os.open(str(process / 'fd/0'), os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError:
        fd = None
    try:
        yield
        if fd is not None:
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                if shell_owns_terminal(fd, proc):
                    try:
                        os.write(fd, TERMINAL_INPUT_RESET)
                    except OSError:
                        pass  # The terminal may have closed after the check.
                    break
                time.sleep(0.02)
    finally:
        if fd is not None:
            os.close(fd)


def process_identity(process):
    fields = (process / 'stat').read_text().rsplit(')', 1)[1].split()
    return {'start': fields[19], 'state': fields[0], 'pgrp': fields[2], 'foreground': fields[5]}


def directory_identity(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino


def terminal_clients(rows, proc=Path('/proc')):
    """Conservative one-directory/one-session matching for interactive clients.

    An explicit resume UUID takes priority. Directory matching is accepted only
    for a foreground or job-control-stopped TUI with an unambiguous live session
    in the same mount namespace. Never match server, worker, exec, debugger-
    stopped, or non-interactive processes.
    """
    matches = {row['id']: [] for row in rows}
    for process in proc.iterdir():
        if not process.name.isdigit():
            continue
        try:
            if process.stat().st_uid != os.getuid():
                continue
            args = [os.fsdecode(arg) for arg in (process / 'cmdline').read_bytes().split(b'\0') if arg]
            if not args or Path(args[0]).name != 'codex':
                continue
            if any(arg in args for arg in ('app-server', 'exec', 'review', 'agents', 'mcp', 'login', 'logout', 'queue', 'archive', 'unarchive', 'delete', 'debug', 'doctor', 'completion', 'sandbox', 'update', 'features', 'cloud', 'remote-control', 'exec-server')):
                continue
            tty = os.readlink(str(process / 'fd/0'))
            if not tty.startswith('/dev/pts/'):
                continue
            identity = process_identity(process)
            if identity['state'] in ('Z', 't'):
                continue
            if identity['state'] != 'T' and identity['pgrp'] != identity['foreground']:
                continue
            root = process / 'root'
            explicit_ids = []
            if 'resume' in args:
                for arg in args[args.index('resume') + 1:]:
                    try:
                        explicit_ids.append(str(uuid.UUID(arg)))
                    except ValueError:
                        pass
            candidates = []
            for row in rows:
                if row.get('status_source') != 'app_server' or not row.get('backend_root'):
                    continue
                if directory_identity(root) != directory_identity(Path(row['backend_root'])):
                    continue
                if explicit_ids:
                    if row['id'] not in explicit_ids:
                        continue
                    candidates = [row]
                    break
                target = Path(row['backend_root']) / row.get('cwd', '').lstrip('/')
                if directory_identity(process / 'cwd') == directory_identity(target):
                    candidates.append(row)
            if len(candidates) == 1:
                matches[candidates[0]['id']].append({'pid': int(process.name), 'start': identity['start']})
        except (OSError, IndexError):
            continue
    return matches


class InterruptClient(AppServerClient):
    """Separate control client; the background monitor's RPCs stay read-only."""
    def request(self, method, params=None):
        if method not in ('initialize', 'thread/read', 'thread/turns/list', 'turn/interrupt'):
            raise ValueError('Only turn interruption is permitted')
        self.sock.settimeout(self.timeout)
        self.next_id += 1
        request_id = self.next_id
        self._send_json({'id': request_id, 'method': method, 'params': params or {}})
        deadline = time.monotonic() + self.timeout
        while True:
            message = self._message(deadline)
            if message.get('id') != request_id:
                continue
            if 'error' in message:
                raise RuntimeError(str(message['error']))
            return message.get('result', {})


def interrupt_backend(row):
    client = InterruptClient(row['backend_socket'])
    try:
        thread = client.request('thread/read', {'threadId': row['id'], 'includeTurns': False})['thread']
        if (thread.get('status') or {}).get('type') != 'active':
            return False
        page = client.request('thread/turns/list', {'threadId': row['id'], 'limit': 1,
                                                  'sortDirection': 'desc', 'itemsView': 'notLoaded'})
        turns = page.get('data', [])
        if not turns or turns[0].get('status') != 'inProgress':
            raise RuntimeError('无法确认当前执行轮次，未停止任务或退出客户端')
        client.request('turn/interrupt', {'threadId': row['id'], 'turnId': turns[0]['id']})
        return True
    finally:
        client.close()


class IdeControlClient:
    """Versioned, length-prefixed local IPC used by the installed IDE extension.

    This is independent of app-server stdio. Discovery is scoped to the exact
    conversation owner. Only owner discovery and a user-stop are allowed.
    """
    def __init__(self, path):
        self.socket = socket.socket(socket.AF_UNIX)
        self.socket.settimeout(5)
        self.client_id = 'initializing-client'
        try:
            self.socket.connect(str(path))
            self.client_id = self.request('initialize', {'clientType': 'codex-status-monitor'}, 0)['result']['clientId']
        except Exception:
            self.close()
            raise

    def _send(self, message):
        data = json.dumps(message).encode('utf-8')
        self.socket.sendall(struct.pack('<I', len(data)) + data)

    def _read(self, count):
        data = b''
        while len(data) < count:
            chunk = self.socket.recv(count - len(data))
            if not chunk:
                raise ConnectionError('VS Code 控制连接已关闭')
            data += chunk
        return data

    def request(self, method, params, version, target=None):
        if method not in ('initialize', 'thread-owner-discovery', 'thread-follower-interrupt-turn'):
            raise ValueError('IDE control only permits interruption')
        request_id = str(uuid.uuid4())
        message = {'type': 'request', 'requestId': request_id, 'sourceClientId': self.client_id,
                   'method': method, 'params': params, 'version': version, 'timeoutMs': 4000}
        if target:
            message['targetClientId'] = target
        self._send(message)
        deadline = time.monotonic() + 5
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('VS Code 停止请求超时')
            self.socket.settimeout(remaining)
            size = struct.unpack('<I', self._read(4))[0]
            if not 0 < size <= 16 * 1024 * 1024:
                raise ValueError('Invalid IDE IPC frame')
            response = json.loads(self._read(size))
            if response.get('type') == 'client-discovery-request':
                self._send({'type': 'client-discovery-response', 'requestId': response['requestId'],
                            'response': {'canHandle': False}})
            if response.get('type') == 'response' and response.get('requestId') == request_id:
                if response.get('resultType') != 'success':
                    raise RuntimeError('VS Code 控制失败：' + str(response.get('error')))
                return response

    def interrupt(self, thread_id, turn_id):
        owner = self.request('thread-owner-discovery', {'hostId': 'local', 'conversationId': thread_id}, 1)
        response = self.request('thread-follower-interrupt-turn', {
            'conversationId': thread_id, 'mode': 'user-stop', 'expectedTurnId': turn_id,
        }, 4, owner['handledByClientId'])
        if response.get('result', {}).get('ok') is not True:
            raise RuntimeError('VS Code 未确认停止请求')
        return response['result']

    def close(self):
        self.socket.close()


def interrupt_ide(session_id):
    observer = ProcessSessionMonitor()
    observed, _ = observer.collect()
    selected = [(thread, record) for thread, record, _ in observed if thread['id'] == session_id]
    if len(selected) != 1:
        raise RuntimeError('VS Code 会话目标已变化或不唯一，未停止')
    thread, record = selected[0]
    if thread['status']['type'] != 'active':
        return {'action': 'idle', 'message': '此会话当前没有正在执行的任务'}
    matching = [reader for reader in observer.readers.values() if reader.id == session_id]
    if len(matching) != 1 or not matching[0].turn_id:
        raise RuntimeError('无法确认 VS Code 当前轮次，未停止')
    client = IdeControlClient(record['home'] / 'ipc/ipc.sock')
    try:
        client.interrupt(session_id, matching[0].turn_id)
        return {'action': 'interrupted', 'message': '已请求停止 VS Code 当前任务，会话和历史保留'}
    finally:
        client.close()


def exit_terminal(row, rows, proc=Path('/proc')):
    candidates = terminal_clients(rows, proc).get(row['id'], [])
    if len(candidates) != 1:
        raise RuntimeError('无法唯一对应终端客户端，请在对应终端手动退出；未结束任何进程')
    candidate = candidates[0]
    process = proc / str(candidate['pid'])
    # Interrupt only this thread before its frontend disconnects.
    if row['status'] == 'working':
        interrupt_backend(row)
    # Rediscover after the RPC: cwd/foreground/session selection may have changed.
    verified = terminal_clients(rows, proc).get(row['id'], [])
    identity = process_identity(process)
    if verified != [candidate] or identity['start'] != candidate['start']:
        raise RuntimeError('客户端已变化，未发送退出信号')
    with terminal_cleanup(process, proc):
        os.kill(candidate['pid'], signal.SIGTERM)
        if identity['state'] == 'T':
            # A stopped job cannot handle a pending SIGTERM until continued.
            try:
                if process_identity(process)['start'] == candidate['start']:
                    os.kill(candidate['pid'], signal.SIGCONT)
            except FileNotFoundError:
                pass
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                identity = process_identity(process)
                if identity['start'] != candidate['start'] or identity['state'] == 'Z':
                    break
            except FileNotFoundError:
                break
            time.sleep(0.05)
        else:
            raise RuntimeError('已发送退出信号，但客户端尚未退出；未强杀后台')
    return {'action': 'exited', 'message': '对应终端 Codex 客户端已退出，会话历史保留'}


def perform(session_id):
    # Re-resolve from live sources; never trust a PID or socket supplied by UI.
    from session_monitor import Monitor
    monitor = Monitor()
    try:
        snapshot = monitor.snapshot()
    finally:
        monitor.close()
    matches = [row for row in snapshot['sessions'] if row['id'] == session_id]
    if len(matches) != 1:
        raise RuntimeError('会话已经关闭或目标不唯一')
    row = matches[0]
    if row.get('provider') == 'claude' or row.get('control_supported') is False:
        raise RuntimeError('Claude Code 当前仅支持状态监控，请在原会话中停止任务')
    if row['status_source'] == 'process_log':
        return interrupt_ide(session_id)
    return exit_terminal(row, snapshot['sessions'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('session_id', type=lambda value: str(uuid.UUID(value)))
    args = parser.parse_args()
    try:
        result = perform(args.session_id)
        print(json.dumps(dict(result, ok=True), ensure_ascii=False))
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        print(json.dumps({'ok': False, 'message': str(error)}, ensure_ascii=False))
        raise SystemExit(1)


if __name__ == '__main__':
    main()
