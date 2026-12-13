import json
import os
import pty
import select
from pathlib import Path
import signal
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from session_control import (IdeControlClient, TERMINAL_INPUT_RESET, exit_terminal,
                             interrupt_backend, shell_owns_terminal, terminal_cleanup,
                             terminal_clients)


def make_process(proc, cwd, pid='123', arguments=None, foreground=True):
    process = proc / pid
    (process / 'fd').mkdir(parents=True)
    (process / 'fd/0').symlink_to('/dev/pts/nonexistent-test')
    (process / 'root').symlink_to('/')
    (process / 'cwd').symlink_to(cwd)
    (process / 'cmdline').write_bytes(b'\0'.join(arguments or [b'codex', b'resume', b'--last']))
    fields = ['S'] + ['0'] * 19
    fields[2] = pid
    fields[5] = pid if foreground else '999'
    fields[19] = '100'
    (process / 'stat').write_text(pid + ' (codex) ' + ' '.join(fields))
    return process


def make_row(cwd, identifier='thread-1'):
    return {'id': identifier, 'cwd': str(cwd), 'status_source': 'app_server',
            'backend_root': '/', 'backend_socket': '/test.sock', 'status': 'completed'}


class TerminalControlTests(unittest.TestCase):
    def test_real_shell_reclaims_terminal_after_child_termination(self):
        pid, master = pty.fork()
        if pid == 0:
            os.execv('/bin/bash', ['bash', '--noprofile', '--norc', '-i'])
        child = None

        def read_until(marker):
            data = b''
            deadline = time.monotonic() + 3
            while marker not in data and time.monotonic() < deadline:
                if select.select([master], [], [], 0.05)[0]:
                    data += os.read(master, 8192)
            self.assertIn(marker, data)

        try:
            read_until(b'# ' if os.getuid() == 0 else b'$ ')
            os.write(master, b"python3 -c 'import time; print(\"\\x1b[?1003h\\x1b[?1006hREADY\", flush=True); time.sleep(30)'\n")
            read_until(b'\x1b[?1003h\x1b[?1006hREADY')
            children = Path('/proc/%d/task/%d/children' % (pid, pid)).read_text().split()
            self.assertEqual(len(children), 1)
            child = int(children[0])
            process = Path('/proc') / str(child)
            with terminal_cleanup(process, Path('/proc')):
                os.kill(child, signal.SIGTERM)
                deadline = time.monotonic() + 2
                while process.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertFalse(process.exists())
            read_until(TERMINAL_INPUT_RESET)
            os.write(master, b'echo SHELL_STILL_WORKS\n')
            read_until(b'\r\nSHELL_STILL_WORKS\r\n')
        finally:
            if child is not None:
                try:
                    os.kill(child, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            try:
                os.kill(pid, signal.SIGHUP)
            except ProcessLookupError:
                pass
            os.close(master)
            os.waitpid(pid, 0)

    def test_terminal_reset_sent_only_after_exit_and_shell_return(self):
        master, slave = pty.openpty()
        try:
            with tempfile.TemporaryDirectory() as temp:
                process = Path(temp) / '123'
                (process / 'fd').mkdir(parents=True)
                (process / 'fd/0').symlink_to(os.ttyname(slave))
                with patch('session_control.shell_owns_terminal', side_effect=[False, True]):
                    with terminal_cleanup(process, Path('/proc')):
                        self.assertFalse(select.select([master], [], [], 0)[0])
                self.assertTrue(select.select([master], [], [], 0.2)[0])
                self.assertEqual(os.read(master, 4096), TERMINAL_INPUT_RESET)
        finally:
            os.close(master)
            os.close(slave)

    def test_no_reset_on_failed_exit_or_another_foreground_program(self):
        master, slave = pty.openpty()
        try:
            with tempfile.TemporaryDirectory() as temp:
                process = Path(temp) / '123'
                (process / 'fd').mkdir(parents=True)
                (process / 'fd/0').symlink_to(os.ttyname(slave))
                with self.assertRaises(RuntimeError):
                    with terminal_cleanup(process, Path('/proc')):
                        raise RuntimeError('client still alive')
                with patch('session_control.shell_owns_terminal', return_value=False):
                    with terminal_cleanup(process, Path('/proc')):
                        pass
                self.assertFalse(select.select([master], [], [], 0)[0])
        finally:
            os.close(master)
            os.close(slave)

    def test_shell_must_own_the_same_terminal(self):
        master, slave = pty.openpty()
        try:
            with tempfile.TemporaryDirectory() as temp:
                proc = Path(temp)
                foreground = proc / '456'
                (foreground / 'fd').mkdir(parents=True)
                (foreground / 'exe').symlink_to('/bin/bash')
                (foreground / 'fd/0').symlink_to(os.ttyname(slave))
                with patch('session_control.process_identity', return_value={
                        'state': 'S', 'pgrp': '456', 'foreground': '456'}):
                    self.assertTrue(shell_owns_terminal(slave, proc))
                    with patch('session_control.process_identity', return_value={
                            'state': 'S', 'pgrp': '456', 'foreground': '789'}):
                        self.assertFalse(shell_owns_terminal(slave, proc))
                    (foreground / 'exe').unlink()
                    (foreground / 'exe').symlink_to('/usr/bin/python3')
                    self.assertFalse(shell_owns_terminal(slave, proc))
                    (foreground / 'exe').unlink()
                    (foreground / 'exe').symlink_to('/bin/bash')
                    (foreground / 'fd/0').unlink()
                    (foreground / 'fd/0').symlink_to('/dev/null')
                    self.assertFalse(shell_owns_terminal(slave, proc))
        finally:
            os.close(master)
            os.close(slave)

    def test_stopped_client_matches_and_receives_term_then_continue(self):
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            proc = cwd / 'proc'
            process = make_process(proc, cwd, foreground=False)
            stat = process / 'stat'
            stat.write_text(stat.read_text().replace('(codex) S ', '(codex) T '))
            row = make_row(cwd)
            self.assertEqual(terminal_clients([row], proc)[row['id']], [{'pid': 123, 'start': '100'}])
            sent = []

            def terminate(pid, sig):
                sent.append((pid, sig))
                if sig == signal.SIGCONT:
                    stat.unlink()

            with patch('session_control.os.kill', side_effect=terminate):
                self.assertEqual(exit_terminal(row, [row], proc)['action'], 'exited')
            self.assertEqual(sent, [(123, signal.SIGTERM), (123, signal.SIGCONT)])

    def test_debugger_stopped_client_is_not_selected(self):
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            proc = cwd / 'proc'
            process = make_process(proc, cwd)
            stat = process / 'stat'
            stat.write_text(stat.read_text().replace('(codex) S ', '(codex) t '))
            row = make_row(cwd)
            self.assertEqual(terminal_clients([row], proc)[row['id']], [])

    def test_unique_namespace_directory_foreground_matching(self):
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            proc = cwd / 'proc'
            make_process(proc, cwd)
            row = make_row(cwd)
            self.assertEqual(terminal_clients([row], proc)[row['id']], [{'pid': 123, 'start': '100'}])
            # Two sessions sharing a directory must not be guessed.
            self.assertEqual(terminal_clients([row, make_row(cwd, 'other')], proc)[row['id']], [])

    def test_background_server_and_noninteractive_clients_excluded(self):
        for args, foreground in [([b'codex', b'app-server'], True),
                                 ([b'codex', b'exec', b'task'], True),
                                 ([b'codex', b'resume', b'--last'], False)]:
            with tempfile.TemporaryDirectory() as temp:
                cwd = Path(temp)
                proc = cwd / 'proc'
                make_process(proc, cwd, arguments=args, foreground=foreground)
                row = make_row(cwd)
                self.assertEqual(terminal_clients([row], proc)[row['id']], [])

    def test_explicit_uuid_disambiguates_same_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            proc = cwd / 'proc'
            first = '00000000-0000-4000-8000-000000000001'
            second = '00000000-0000-4000-8000-000000000002'
            make_process(proc, cwd, arguments=[b'codex', b'resume', second.encode()])
            rows = [make_row(cwd, first), make_row(cwd, second)]
            result = terminal_clients(rows, proc)
            self.assertEqual(result[first], [])
            self.assertEqual(len(result[second]), 1)
            self.assertEqual(terminal_clients([rows[0]], proc)[first], [])

    def test_exit_only_selected_pid_after_interrupt(self):
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            proc = cwd / 'proc'
            process = make_process(proc, cwd)
            row = make_row(cwd)
            row['status'] = 'working'
            order = []

            def terminate(pid, sig):
                self.assertEqual((pid, sig), (123, signal.SIGTERM))
                order.append('terminate')
                (process / 'stat').unlink()

            with patch('session_control.interrupt_backend', side_effect=lambda r: order.append('interrupt')), \
                    patch('session_control.os.kill', side_effect=terminate):
                self.assertEqual(exit_terminal(row, [row], proc)['action'], 'exited')
            self.assertEqual(order, ['interrupt', 'terminate'])

    def test_multiple_clients_and_changed_pid_never_signalled(self):
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            proc = cwd / 'proc'
            make_process(proc, cwd)
            make_process(proc, cwd, pid='124')
            row = make_row(cwd)
            with patch('session_control.os.kill') as kill:
                with self.assertRaises(RuntimeError):
                    exit_terminal(row, [row], proc)
                kill.assert_not_called()
            candidate = {'pid': 123, 'start': '100'}
            with patch('session_control.terminal_clients', side_effect=[{row['id']: [candidate]}, {row['id']: []}]), \
                    patch('session_control.os.kill') as kill:
                with self.assertRaises(RuntimeError):
                    exit_terminal(row, [row], proc)
                kill.assert_not_called()

    def test_no_running_turn_never_sends_interrupt(self):
        with patch('session_control.InterruptClient') as client:
            client.return_value.request.return_value = {'thread': {'status': {'type': 'idle'}}}
            self.assertFalse(interrupt_backend({'id': 'thread', 'backend_socket': '/test'}))
            self.assertEqual(client.return_value.request.call_count, 1)


class IdeControlTests(unittest.TestCase):
    def test_owner_target_and_expected_turn_are_preserved(self):
        with tempfile.TemporaryDirectory() as temp:
            path = str(Path(temp) / 'ide.sock')
            listener = socket.socket(socket.AF_UNIX)
            listener.bind(path)
            listener.listen(1)
            messages, failures = [], []

            def serve():
                try:
                    connection, _ = listener.accept()
                    with connection:
                        connection.settimeout(2)
                        def read(count):
                            data = b''
                            while len(data) < count:
                                chunk = connection.recv(count - len(data))
                                if not chunk:
                                    raise EOFError()
                                data += chunk
                            return data
                        for index in range(3):
                            size = struct.unpack('<I', read(4))[0]
                            request = json.loads(read(size))
                            messages.append(request)
                            result = {'clientId': 'monitor'} if index == 0 else {} if index == 1 else {'ok': True, 'interruptedTurnId': 'turn-1'}
                            response = {'type': 'response', 'requestId': request['requestId'],
                                        'resultType': 'success', 'handledByClientId': 'owner', 'result': result}
                            data = json.dumps(response).encode()
                            connection.sendall(struct.pack('<I', len(data)) + data)
                except Exception as error:
                    failures.append(error)

            server = threading.Thread(target=serve, daemon=True)
            server.start()
            client = None
            try:
                client = IdeControlClient(path)
                client.interrupt('thread-1', 'turn-1')
                with self.assertRaises(ValueError):
                    client.request('thread/archive', {}, 0)
            finally:
                if client:
                    client.close()
                server.join(3)
                listener.close()
            self.assertFalse(server.is_alive())
            self.assertEqual(failures, [])
            request = messages[-1]
            self.assertEqual(request['targetClientId'], 'owner')
            self.assertEqual(request['version'], 4)
            self.assertEqual(request['params'], {'conversationId': 'thread-1', 'mode': 'user-stop', 'expectedTurnId': 'turn-1'})


if __name__ == '__main__':
    unittest.main()
