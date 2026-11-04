#!/usr/bin/env bash
set -euo pipefail
gnome-extensions disable codex-sessions@local
systemctl --user disable --now codex-session-panel.service
