#!/usr/bin/env python3
"""Back up and set zero unload delay in already-running daemons' user configs.

This explicit setup command never restarts Codex or controls a conversation.
The long-running status monitor remains read-only.
"""

from datetime import datetime
import json
from pathlib import Path
import shutil
import time

from app_server_client import AppServerClient
from session_monitor import discover_endpoints


def config_request(client, method, params):
    if method not in ('config/read', 'config/batchWrite'):
        raise ValueError('Only configuration RPCs are permitted')
    client.next_id += 1
    request_id = client.next_id
    client._send_json({'id': request_id, 'method': method, 'params': params})
    deadline = time.monotonic() + client.timeout
    while True:
        message = client._message(deadline)
        if message.get('id') != request_id:
            continue
        if 'error' in message:
            raise RuntimeError(str(message['error']))
        return message.get('result', {})


def main():
    backup = Path(__file__).resolve().parent / '.backups' / datetime.now().strftime('%Y%m%d-%H%M%S-%f-fast-close-config')
    results = []
    endpoints = discover_endpoints()
    if not endpoints:
        raise SystemExit('没有发现可访问的 Codex 后台。')
    failed = False
    for index, endpoint in enumerate(endpoints.values(), 1):
        client = None
        try:
            client = AppServerClient(endpoint['socket'])
            home = client.info['codexHome']
            path = Path(endpoint['root']) / home.lstrip('/') / 'config.toml'
            current = config_request(client, 'config/read', {'includeLayers': False})
            if current.get('config', {}).get('thread_unload_delay_secs') == 0:
                results.append({'location': endpoint['label'], 'config': str(path), 'status': 'already_zero'})
                continue
            backup.mkdir(parents=True, exist_ok=True, mode=0o700)
            if path.exists():
                shutil.copy2(str(path), str(backup / ('config-%d.toml' % index)))
            result = config_request(client, 'config/batchWrite', {
                'edits': [{'keyPath': 'thread_unload_delay_secs', 'value': 0, 'mergeStrategy': 'upsert'}],
                'reloadUserConfig': False,
            })
            after = config_request(client, 'config/read', {'includeLayers': False})
            if after.get('config', {}).get('thread_unload_delay_secs') != 0:
                raise RuntimeError('Configuration value is overridden or could not be verified')
            results.append({'location': endpoint['label'], 'config': str(path),
                            'status': result.get('status'), 'effective_after_daemon_restart': True})
        except (OSError, ValueError, RuntimeError, KeyError) as error:
            failed = True
            results.append({'location': endpoint['label'], 'error': str(error)})
        finally:
            if client:
                client.close()
    if backup.exists():
        (backup / 'manifest.json').write_text(json.dumps(results, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps(results, ensure_ascii=False, indent=2))
    if backup.exists():
        print('备份：' + str(backup))
    print('未重启 Codex；零等待在相应后台下次启动后生效。')
    if failed:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
