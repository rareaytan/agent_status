# Codex 会话顶栏

在 Ubuntu GNOME 顶栏显示当前已加载的 Codex 会话。顶栏仅显示每个会话的状态图标，鼠标悬停查看完整名称和详情。

| 图标 | 含义 |
| --- | --- |
| 蓝色背景＋循环箭头 | 工作中；等待审批、等待输入也归入工作中，悬停会注明 |
| 绿色勾号 | 从工作中变为完成时，绿色背景闪烁 3 次（约 2.4 秒），随后恢复普通完成图标；再次发起任务后恢复蓝色高亮 |
| 黄色提示 | 连接中断或采集异常，当前状态无法确认 |

完成卡片显示会话名称、状态、本机或容器、模型、工作目录、日志中可用的结束时间，最后一行为会话 ID。中断会注明“已中断”，避免把中断当成成功。卡片不显示最后回复摘要。

启动或重载顶栏时，已经完成的会话不会重复闪烁。再次开始工作、连接异常或移除会话时会立即停止闪烁。

## 启动与停止

当前实现适配本机 **GNOME Shell 3.36 / Ubuntu 20.04**，采集端仅依赖 Python 3 标准库，不需要安装额外依赖。

```bash
cd /home/user/app/codex_status
./start.sh
```

`start.sh` 安装并启用用户级采集服务与 GNOME 扩展，立即显示顶栏，并在后续登录时自动启动。重新执行会更新当前代码。无需 sudo，无需重启桌面。

```bash
./stop.sh
```

停止命令隐藏顶栏并停用采集服务的自动启动；重新执行 `start.sh` 即可恢复。

安装或更新前的原服务、原扩展和启用列表保存在本目录 `.backups/<时间>/`。安装只添加 `codex-sessions@local`，保留其他已启用扩展。

## 会话范围和判断依据

- 直接连接**已经运行**的 Codex App Server，通过 `thread/loaded/list` 和 `thread/read` 读取真实名称与实时状态；不启动新 Codex，不发送提示词，不执行会话操作。
- 展示后台当前加载、且已有名称或任务内容的会话；包含工作中与已经结束但仍加载的会话。空白会话、历史未加载会话不显示。关闭后会在后台卸载该会话时移除，可能有短暂延迟。
- 自动发现当前 Linux 用户可访问的本机后台服务，以及可通过 `/proc/<pid>/root` 访问的容器服务。容器无需另装插件；不自动启动容器。其他用户、远端机器、没有可访问控制 socket 的旧版 Codex 不在此范围。
- 正常每 2 秒采集，顶栏每秒读取快照。超过 15 秒未更新时会显示状态待确认，避免继续展示过期的完成状态。
- “工作完成”表示本轮结束并进入空闲，具体结果请看悬停详情；不代表用户的整个项目目标已完成。普通命令报错、模型自行修复期间仍属工作中。
- 结束时间和中断结果来自本地日志末尾，最多读取 256 KiB；采集端也保留摘要供 JSON 查询，但顶栏卡片不显示。后台接口和内部日志可能随 Codex 版本变化。

接口依据：[官方 Codex App Server 文档](https://learn.chatgpt.com/docs/app-server)。本机验证版本为 Codex 0.166.0。

## 实时 JSON 与排查

```bash
python3 session_monitor.py --once
systemctl --user status codex-session-panel.service
journalctl --user -u codex-session-panel.service -n 30
gnome-extensions info codex-sessions@local
```

实时快照位于 `~/.cache/codex-session-panel/sessions.json`，文件权限为 `0600`。采集端仅允许初始化和上述两个只读 RPC；不读取登录凭证、不调用模型、不开放网络监听端口。

保留原来的日志查询工具，适用于离线检查：

```bash
python3 codex_status.py
python3 codex_status.py --watch
python3 codex_status.py --json
python3 codex_status.py --session <会话UUID> --json
```

此工具默认读取 `~/.codex/sessions` 最近 10 个日志，状态属于日志推断，与顶栏的实时服务状态来源不同。

## 验证

```bash
python3 -m unittest -v test_session_panel.py
node --check gnome-extension/extension.js
node test_panel_animation.js
```

测试覆盖 WebSocket 握手、通知过滤、分片和心跳、超时、只读方法限制、任务开始/结束/再次开始/移除、空白会话过滤、摘要读取、私有快照及断线错误。已在本机 GNOME 3.36 实际启用扩展，并通过鼠标悬停和截图验证会话卡片。
