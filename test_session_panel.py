import base64
import hashlib
import json
from pathlib import Path
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from app_server_client import AppServerClient
from session_monitor import Monitor, completion_detail, make_row, write_snapshot


def server_frame(data, opcode=1, final=True):
    if not isinstance(data, bytes):
        data = json.dumps(data).encode()
    length = len(data)
    head = bytes([(0x80 if final else 0) | opcode])
    if length < 126:
        return head + bytes([length]) + data
    return head + bytes([126]) + struct.pack('!H', length) + data


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.client_socket, self.server_socket = socket.socketpair()
        self.client = AppServerClient.__new__(AppServerClient)
        self.client.sock = self.client_socket
        self.client.buffer = b''
        self.client.timeout = 1
        self.client.next_id = 0

    def tearDown(self):
        self.client.close()
        self.server_socket.close()

    def test_fragmented_message_with_ping(self):
        self.server_socket.sendall(server_frame(b'{"a":', final=False) +
                                   server_frame(b'ping', opcode=9) +
                                   server_frame(b'123}', opcode=0))
        self.assertEqual(self.client._message(time.monotonic() + 1), {'a': 123})
        # The pong sent by a client must be masked.
        response = self.server_socket.recv(128)
        self.assertEqual(response[0], 0x8a)
        self.assertTrue(response[1] & 128)
        mask = response[2:6]
        self.assertEqual(bytes(v ^ mask[i % 4] for i, v in enumerate(response[6:])), b'ping')

    def test_ignore_notifications_and_match_response(self):
        self.server_socket.sendall(server_frame({'method': 'remoteControl/status/changed'}) +
                                   server_frame({'id': 1, 'result': {'data': ['thread-1']}}))
        self.assertEqual(self.client.request('thread/loaded/list'), {'data': ['thread-1']})

    def test_timeout_and_write_rpc_blocked(self):
        self.client.timeout = 0.02
        with self.assertRaises((TimeoutError, socket.timeout)):
            self.client.request('thread/read')
        with self.assertRaises(ValueError):
            self.client.request('turn/start')

    def test_handshake_accept_is_case_sensitive(self):
        with tempfile.TemporaryDirectory() as temp:
            path = str(Path(temp) / 'rpc.sock')
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(path)
            listener.listen(1)
            failures = []

            def serve():
                try:
                    connection, _ = listener.accept()
                    with connection:
                        connection.settimeout(2)
                        request = b''
                        while b'\r\n\r\n' not in request:
                            request += connection.recv(4096)
                        key = next(line.split(b': ', 1)[1] for line in request.split(b'\r\n')
                                   if line.startswith(b'Sec-WebSocket-Key:'))
                        accept = base64.b64encode(hashlib.sha1(key + b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest())
                        connection.sendall(b'HTTP/1.1 101 Switching Protocols\r\nSec-WebSocket-Accept: ' + accept + b'\r\n\r\n')
                        connection.recv(4096)
                        connection.sendall(server_frame({'id': 1, 'result': {'codexHome': '/example'}}))
                        connection.recv(4096)
                except Exception as error:
                    failures.append(error)

            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            try:
                client = AppServerClient(path)
                self.assertEqual(client.info['codexHome'], '/example')
                client.close()
                thread.join(3)
                self.assertFalse(thread.is_alive())
                self.assertFalse(failures, failures)
            finally:
                listener.close()


class StateTests(unittest.TestCase):
    def setUp(self):
        claude = patch('session_monitor.ClaudeSessionMonitor')
        claude.start().return_value.collect.return_value = ([], [])
        self.addCleanup(claude.stop)
        patcher = patch('session_monitor.ProcessSessionMonitor')
        self.process_monitor = patcher.start()
        self.process_monitor.return_value.collect.return_value = ([], [])
        self.addCleanup(patcher.stop)

    def test_runtime_status_and_real_name(self):
        thread = {'id': 'test', 'name': '真实名称', 'preview': '第一条问题',
                  'status': {'type': 'active', 'activeFlags': ['waitingOnApproval']}}
        row = make_row(thread, {'label': '容器'})
        self.assertEqual(row['name'], '真实名称')
        self.assertEqual(row['status'], 'working')
        self.assertIn('等待审批', row['status_text'])
        thread['status'] = {'type': 'idle'}
        row = make_row(thread, {'label': '本机'}, {'outcome': 'interrupted'})
        self.assertIn('已中断', row['status_text'])
        thread['status'] = {'type': 'systemError'}
        self.assertEqual(make_row(thread, {'label': '本机'})['status'], 'unknown')

    def test_completion_tail_and_restarted_turn(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'log.jsonl'
            completed = {'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': '测试通过'}}
            started = {'type': 'event_msg', 'payload': {'type': 'task_started'}}
            path.write_text('bad\n' + json.dumps(completed) + '\n{"partial":')
            self.assertEqual(completion_detail(path)['summary'], '测试通过')
            path.write_text(json.dumps(completed) + '\n' + json.dumps(started) + '\n')
            self.assertEqual(completion_detail(path), {})

    def test_atomic_private_snapshot(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'sessions.json'
            write_snapshot(path, {'sessions': [{'name': '测试'}]})
            self.assertEqual(json.loads(path.read_text())['sessions'][0]['name'], '测试')
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_disconnected_daemon_reports_error(self):
        with patch('session_monitor.discover_endpoints', return_value={1: {'socket': '/missing', 'label': '本机'}}):
            monitor = Monitor()
            result = monitor.snapshot()
            self.assertEqual(result['sessions'], [])
            self.assertEqual(len(result['errors']), 1)
            monitor.close()

    def test_loaded_session_lifecycle_and_blank_session_filter(self):
        class FakeClient:
            def __init__(self, path):
                self.kind = 'active'
                self.loaded = True

            def request(self, method, params):
                if method == 'thread/loaded/list':
                    return {'data': ['task', 'blank'] if self.loaded else []}
                identifier = params['threadId']
                return {'thread': {'id': identifier, 'name': '任务名称' if identifier == 'task' else None,
                                   'status': {'type': self.kind}, 'path': None}}

            def close(self):
                pass

        endpoint = {'socket': '/fake', 'root': '/', 'label': '本机'}
        with patch('session_monitor.discover_endpoints', return_value={1: endpoint}), \
                patch('session_monitor.AppServerClient', FakeClient):
            monitor = Monitor()
            result = monitor.snapshot()
            self.assertEqual(len(result['sessions']), 1)
            self.assertEqual(result['sessions'][0]['status'], 'working')
            monitor.connections[1].kind = 'idle'
            self.assertEqual(monitor.snapshot()['sessions'][0]['status'], 'completed')
            monitor.connections[1].kind = 'active'
            self.assertEqual(monitor.snapshot()['sessions'][0]['status'], 'working')
            monitor.connections[1].loaded = False
            self.assertEqual(monitor.snapshot()['sessions'], [])
            monitor.close()


if __name__ == '__main__':
    unittest.main()
