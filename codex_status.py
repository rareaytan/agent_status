#!/usr/bin/env python3
"""Read-only, best-effort status monitor for local Codex rollout logs."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time


LABELS = {
    "active": "执行中（日志推断）",
    "completed": "本轮已完成",
    "interrupted": "本轮已中断",
    "unknown": "状态未知",
    "stale": "本轮未结束，待确认",
    "unreadable": "日志无法读取",
}


def read_session(path, stale_seconds=120, now=None):
    """Replay lifecycle events, without printing conversation/tool contents."""
    result = {
        "session_id": path.stem[-36:], "cwd": None, "model": None,
        "status": "unknown", "turn_id": None, "last_event": None,
        "last_activity": None, "age_seconds": None, "tokens": None,
        "source": "local_rollout", "log_path": str(path),
        "malformed_lines": 0,
    }
    try:
        with path.open("rb") as stream:
            for line in stream:
                # A writer can be halfway through appending the final record.
                if not line.endswith(b"\n"):
                    continue
                try:
                    record = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    result["malformed_lines"] += 1
                    continue
                if not isinstance(record, dict):
                    continue
                payload = record.get("payload")
                if not isinstance(payload, dict):
                    continue
                kind = record.get("type")
                if record.get("timestamp"):
                    result["last_activity"] = record["timestamp"]
                if kind == "session_meta":
                    result["session_id"] = payload.get("id", result["session_id"])
                    result["cwd"] = payload.get("cwd")
                elif kind == "turn_context":
                    result["model"] = payload.get("model", result["model"])
                elif kind == "event_msg":
                    event = payload.get("type")
                    result["last_event"] = event
                    if event == "task_started":
                        result["status"] = "active"
                        result["turn_id"] = payload.get("turn_id")
                    elif event in ("task_complete", "turn_aborted"):
                        # Ignore a terminal event explicitly referring to an older turn.
                        turn = payload.get("turn_id")
                        if not turn or not result["turn_id"] or turn == result["turn_id"]:
                            result["status"] = (
                                "completed" if event == "task_complete" else "interrupted"
                            )
                    elif event == "token_count":
                        info = payload.get("info") or {}
                        result["tokens"] = info.get("total_token_usage", result["tokens"])
        timestamp = result["last_activity"]
        if isinstance(timestamp, str):
            try:
                updated = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                if updated.tzinfo is None:
                    updated = updated.replace(tzinfo=timezone.utc)
                current = time.time() if now is None else now
                result["age_seconds"] = max(0, int(current - updated.timestamp()))
            except ValueError:
                pass
        if result["status"] == "active" and (
            result["age_seconds"] is None or result["age_seconds"] > stale_seconds
        ):
            result["status"] = "stale"
    except OSError as error:
        result["status"] = "unreadable"
        result["error"] = str(error)
    return result


def find_sessions(home, limit, session_id=None):
    candidates = []
    for path in (home / "sessions").glob("**/*.jsonl"):
        if session_id and not path.stem.endswith(session_id):
            continue
        try:
            candidates.append((path.stat().st_mtime_ns, path))
        except OSError:
            continue  # A session may have been archived during discovery.
    candidates.sort(reverse=True)
    return [path for _, path in candidates[:limit]]


def positive_int(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("必须为正整数")
    return number


def terminal_text(value):
    # Paths and IDs originate outside the terminal; suppress control characters.
    return "".join(c if c.isprintable() else "?" for c in str(value))


def main():
    parser = argparse.ArgumentParser(description="只读查看本地 Codex 会话的日志状态")
    parser.add_argument("--home", type=Path, default=Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")), help="Codex 数据目录")
    parser.add_argument("--limit", type=positive_int, default=10, help="最近会话数量，默认 10")
    parser.add_argument("--session", help="仅查看指定会话 UUID")
    parser.add_argument("--json", action="store_true", help="输出 JSON；刷新模式每次输出一行 JSON")
    parser.add_argument("--watch", action="store_true", help="持续刷新，Ctrl+C 退出")
    parser.add_argument("--interval", type=positive_int, default=2, help="刷新间隔秒数，默认 2")
    parser.add_argument("--stale-seconds", type=positive_int, default=120, help="未结束且超过此秒数无日志时标记待确认")
    args = parser.parse_args()
    if not (args.home / "sessions").is_dir():
        parser.error("找不到会话目录: {}".format(args.home / "sessions"))
    try:
        while True:
            rows = [read_session(p, args.stale_seconds) for p in find_sessions(args.home, args.limit, args.session)]
            if args.json:
                print(json.dumps(rows, ensure_ascii=False), flush=True)
            else:
                if args.watch and sys.stdout.isatty():
                    print("\033[2J\033[H", end="")
                print("Codex 会话状态（日志推断）  " + datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
                for row in rows:
                    age = row["age_seconds"]
                    print("{}  {}  {}".format(terminal_text(row["session_id"]), LABELS[row["status"]], "{} 秒前".format(age) if age is not None else "时间未知"))
                    print("  {} | {}".format(terminal_text(row["cwd"] or "-"), terminal_text(row["model"] or "-")))
                if not rows:
                    print("未找到匹配的会话。")
                sys.stdout.flush()
            if not args.watch:
                return
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return


if __name__ == "__main__":
    main()
