#!/usr/bin/env python3
"""Install/update this checkout's user service and GNOME 3.36 extension."""

from datetime import datetime
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys


ROOT = Path(__file__).resolve().parent
UUID = "codex-sessions@local"


def run(*args):
    return subprocess.run(args, check=True, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.strip()


def main():
    if '3.36.' not in run('gnome-shell', '--version'):
        raise SystemExit('此扩展适配 GNOME Shell 3.36，请先确认桌面版本。')
    extension = Path.home() / '.local/share/gnome-shell/extensions' / UUID
    service = Path.home() / '.config/systemd/user/codex-session-panel.service'
    backup = ROOT / '.backups' / datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    backup.mkdir(parents=True)
    (backup / 'enabled-extensions.txt').write_text(run('gsettings', 'get', 'org.gnome.shell', 'enabled-extensions') + '\n')
    if extension.exists():
        shutil.copytree(str(extension), str(backup / UUID))
    if service.exists():
        shutil.copy2(str(service), str(backup / service.name))
    extension.mkdir(parents=True, exist_ok=True)
    changed = False
    for source in (ROOT / 'gnome-extension').iterdir():
        destination = extension / source.name
        content = source.read_bytes()
        changed = changed or not destination.exists() or destination.read_bytes() != content
        destination.write_bytes(content)
    # GJS caches extension.js across reloadExtension(). Import changed code under
    # a content-addressed name, then replace only this extension's cached entry.
    revision = 'revision_' + hashlib.sha256((ROOT / 'gnome-extension/extension.js').read_bytes()).hexdigest()[:16]
    shutil.copy2(str(ROOT / 'gnome-extension/extension.js'), str(extension / (revision + '.js')))
    service.parent.mkdir(parents=True, exist_ok=True)
    # systemd's ExecStart parser accepts double quoted paths; escape specifiers.
    script = str(ROOT / 'session_monitor.py').replace('%', '%%')
    service.write_text(
        '[Unit]\nDescription=Codex session top panel status collector\n'
        'After=graphical-session.target\n\n[Service]\nType=simple\n'
        'ExecStart=/usr/bin/python3 ' + json.dumps(script, ensure_ascii=False) + '\n'
        'Restart=on-failure\nRestartSec=3\nUMask=0077\n\n'
        '[Install]\nWantedBy=default.target\n'
    )
    run('systemctl', '--user', 'daemon-reload')
    run('systemctl', '--user', 'enable', 'codex-session-panel.service')
    run('systemctl', '--user', 'restart', 'codex-session-panel.service')
    # Load the newly installed extension in this running shell, avoiding logout.
    # enableExtension adds only this UUID and preserves all other extensions.
    code = '''(() => {
        const manager = imports.ui.main.extensionManager;
        const uuid = %s;
        const revision = %s;
        const existing = manager.lookup(uuid);
        if (existing && !imports.ui.main.sessionMode.allowExtensions &&
            existing.state === imports.misc.extensionUtils.ExtensionState.INITIALIZED) {
            // The locked shell defers init until unlock. Update only its cached module.
            imports.misc.extensionUtils.installImporter(existing);
            existing.imports.extension = existing.imports[revision];
            manager.enableExtension(uuid);
            return 'pending-unlock';
        }
        if (!existing) {
            const dir = imports.gi.Gio.File.new_for_path(%s);
            manager.loadExtension(manager.createExtensionObject(uuid, dir,
                imports.misc.extensionUtils.ExtensionType.PER_USER));
        } else if (%s) {
            existing.imports.extension = existing.imports[revision];
            manager.reloadExtension(manager.lookup(uuid));
        }
        manager.enableExtension(uuid);
        const extension = manager.lookup(uuid);
        return JSON.stringify({state: extension.state, error: extension.error});
    })()''' % (json.dumps(UUID), json.dumps(revision), json.dumps(str(extension)), 'true' if changed else 'false')
    result = run('gdbus', 'call', '--session', '--dest', 'org.gnome.Shell',
                 '--object-path', '/org/gnome/Shell', '--method', 'org.gnome.Shell.Eval', code)
    print(result)
    if not result.startswith('(true,'):
        raise SystemExit('GNOME 未能加载扩展，请检查 journalctl --user。后台采集已启动。')
    # Eval returning true means evaluation succeeded; separately verify enabled state.
    info = run('gnome-extensions', 'info', UUID)
    print(info)
    if 'pending-unlock' in result:
        print('桌面已锁定，扩展将在解锁时初始化。备份：' + str(backup))
        return
    if 'ENABLED' not in info:
        raise SystemExit('扩展尚未启用，请查看上述错误。')
    print('顶栏已启用；备份：' + str(backup))


if __name__ == '__main__':
    try:
        main()
    except subprocess.CalledProcessError as error:
        print(error.stderr or str(error), file=sys.stderr)
        raise SystemExit(error.returncode)
