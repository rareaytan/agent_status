#!/usr/bin/env python3
"""Collect loaded Codex sessions for the GNOME panel, without starting Codex."""

import argparse
from datetime import datetime, timezone
import fcntl
import json
import logging
import os
from pathlib import Path
import tempfile
import time

from app_server_client import AppServerClient
from orca_sessions import lineage, tree_order
from process_sessions import ProcessSessionMonitor, is_stdio_server
from claude_sessions import ClaudeSessionMonitor


STATE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "codex-session-panel"


def discover_endpoints(proc=Path("/proc")):
    """Find accessible local/container daemons via their open writer lock files."""
    found = {}

    def add(link, root, label):
        try:
            target = os.readlink(str(link)) if link.is_symlink() else str(link)
            path = root / target.lstrip("/") if target.startswith("/") else link.parent / target
            stat = path.stat()
            key = (stat.st_dev, stat.st_ino)
            found.setdefault(key, {"socket": str(path), "root": str(root), "label": label})
        except OSError:
            pass

    codex_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    add(codex_home / "app-server-control/app-server-control.sock", Path("/"), "本机")
    try:
        processes = list(proc.iterdir())
    except OSError:
        return found
    for process in processes:
        if not process.name.isdigit():
            continue
        try:
            if process.stat().st_uid != os.getuid():
                continue
            command = (process / "cmdline").read_bytes().split(b"\0")
            if not command or Path(os.fsdecode(command[0])).name != "codex" or b"app-server" not in command:
                continue
            if is_stdio_server(command):
                continue
            root = process / "root"
            for fd in (process / "fd").iterdir():
                try:
                    target = os.readlink(str(fd))
                except OSError:
                    continue
                if "/thread-writer-locks/" not in target:
                    continue
                home = Path(target).parent.parent
                link = root / str(home).lstrip("/") / "app-server-control/app-server-control.sock"
                host_file = Path(target)
                try:
                    same_root = (root / str(host_file).lstrip("/")).stat() == host_file.stat()
                except OSError:
                    same_root = False
                add(link, root, "本机" if same_root else "容器")
                break
        except OSError:
            continue
    return found


def completion_detail(path):
    """Read a bounded tail only when needed; never read the whole conversation."""
    if path is None:
        return {}
    try:
        with path.open("rb") as stream:
            stream.seek(0, 2)
            size = stream.tell()
            stream.seek(max(0, size - 256 * 1024))
            lines = stream.read().splitlines(keepends=True)
        for line in reversed(lines):
            if not line.endswith(b"\n"):
                continue
            try:
                record = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(record, dict) or record.get("type") != "event_msg":
                continue
            event = record.get("payload") or {}
            kind = event.get("type")
            if kind == "task_started":
                return {}
            if kind in ("task_complete", "turn_aborted"):
                return {
                    "outcome": "completed" if kind == "task_complete" else "interrupted",
                    "completed_at": record.get("timestamp"),
                    "summary": str(event.get("last_agent_message") or "")[:600],
                }
    except OSError:
        pass
    return {}


def make_row(thread, endpoint, detail=None):
    runtime = thread.get("status") or {}
    kind = runtime.get("type", "unknown")
    flags = runtime.get("activeFlags", [])
    status = "working" if kind == "active" else "completed" if kind == "idle" else "unknown"
    text = "工作中" if status == "working" else "工作完成" if status == "completed" else "状态待确认"
    if "waitingOnApproval" in flags:
        text += " · 等待审批"
    if "waitingOnUserInput" in flags:
        text += " · 等待输入"
    detail = detail or {}
    if status == "completed" and detail.get("outcome") == "interrupted":
        text = "本轮已结束 · 已中断"
    name = thread.get("name") or thread.get("preview") or thread.get("agentNickname") or thread["id"]
    name = " ".join(str(name).split())[:160]
    relation = lineage(thread.get('source'))
    relation.update({k: thread[k] for k in ('parent_id', 'root_id', 'agent_name', 'agent_path', 'depth') if k in thread})
    return {
        **relation, "client": thread.get("client", "unknown"),
        "id": thread["id"], "name": name,
        "status": status, "status_text": text, "runtime_status": kind,
        "flags": flags, "cwd": thread.get("cwd", ""),
        "model": thread.get("model") or "", "location": endpoint["label"],
        "updated_at": thread.get("updatedAt"),
        "completed_at": detail.get("completed_at"),
        "summary": detail.get("summary", "") if status == "completed" else "",
        "outcome": detail.get("outcome"),
        "status_source": "app_server", "provider": "codex",
    }


class Monitor:
    def __init__(self):
        self.connections = {}
        self.details = {}
        self.process_sessions = ProcessSessionMonitor()
        self.claude_sessions = ClaudeSessionMonitor()

    def snapshot(self):
        endpoints = discover_endpoints()
        for key in set(self.connections) - set(endpoints):
            self.connections.pop(key).close()
        sessions, errors = [], []
        for key, endpoint in endpoints.items():
            try:
                client = self.connections.get(key)
                if client is None:
                    client = AppServerClient(endpoint["socket"])
                    self.connections[key] = client
                cursor = None
                ids = []
                while True:
                    params = {"cursor": cursor} if cursor else {}
                    loaded = client.request("thread/loaded/list", params)
                    ids.extend(loaded.get("data", []))
                    cursor = loaded.get("nextCursor")
                    if not cursor:
                        break
                for session_id in ids:
                    thread = client.request("thread/read", {"threadId": session_id, "includeTurns": False})["thread"]
                    # Blank TUI sessions (including quota probes) have no task yet.
                    if not thread.get("name") and not thread.get("preview") and not thread.get("agentNickname"):
                        continue
                    detail = {}
                    if (thread.get("status") or {}).get("type") == "idle":
                        log_path = thread.get("path")
                        path = Path(endpoint["root"]) / log_path.lstrip("/") if log_path else None
                        try:
                            stat = path.stat() if path else None
                            fingerprint = (stat.st_mtime_ns, stat.st_size) if stat else None
                        except OSError:
                            fingerprint = None
                        cache_key = (key, session_id, thread.get("updatedAt"), fingerprint)
                        if cache_key not in self.details:
                            self.details[cache_key] = completion_detail(path)
                        detail = self.details[cache_key]
                    row = make_row(thread, endpoint, detail)
                    # UUID is globally unique; avoid duplicate daemon discovery entries.
                    if not any(r["id"] == row["id"] for r in sessions):
                        sessions.append(row)
            except (OSError, ValueError, RuntimeError, KeyError) as error:
                errors.append({"location": endpoint["label"], "message": str(error)[:250]})
                client = self.connections.pop(key, None)
                if client:
                    client.close()
        observed, process_errors = self.process_sessions.collect()
        errors.extend(process_errors)
        existing = {row['id'] for row in sessions}
        for thread, endpoint, detail in observed:
            if thread['id'] in existing:
                continue
            row = make_row(thread, endpoint, detail)
            row['status_source'] = 'orca_log' if thread.get('inferred_child') else 'process_log'
            row['runtime_status'] = 'log_derived'
            row['status_text'] += '（日志推断）'
            row['frontend_pid'] = endpoint['pid']
            sessions.append(row)
            existing.add(row['id'])
        claude_rows, claude_errors = self.claude_sessions.collect()
        sessions.extend(claude_rows)
        errors.extend(claude_errors)
        if len(self.details) > 512:
            self.details.clear()
        sessions = tree_order(sessions)
        return {"version": 1, "updated_at": datetime.now(timezone.utc).isoformat(),
                "sessions": sessions, "errors": errors, "daemon_count": len(endpoints)}

    def close(self):
        for client in self.connections.values():
            client.close()


def write_snapshot(path, snapshot):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".sessions-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(snapshot, stream, ensure_ascii=False)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="输出一次实时 JSON 快照后退出")
    parser.add_argument("--output", type=Path, default=STATE_DIR / "sessions.json")
    parser.add_argument("--interval", type=float, default=0.5)
    args = parser.parse_args()
    if args.interval < 0.5:
        parser.error("interval must be >= 0.5")
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    monitor = Monitor()
    try:
        if args.once:
            print(json.dumps(monitor.snapshot(), ensure_ascii=False, indent=2))
            return
        with (STATE_DIR / "monitor.lock").open("w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SystemExit("Monitor is already running")
            while True:
                try:
                    write_snapshot(args.output, monitor.snapshot())
                except Exception:
                    logging.exception("Failed to collect session status")
                time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    finally:
        monitor.close()


if __name__ == "__main__":
    main()
