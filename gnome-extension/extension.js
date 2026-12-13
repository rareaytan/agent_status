'use strict';

const {Clutter, Gio, GLib, Pango, St} = imports.gi;
const ByteArray = imports.byteArray;
const Main = imports.ui.main;
const PanelMenu = imports.ui.panelMenu;
const COMPLETION_NOTIFICATIONS_ENABLED = false;

let controller = null;

function plain(value, limit = 600) {
    return String(value || '').replace(/[\x00-\x08\x0b-\x1f\x7f]/g, '').slice(0, limit);
}

function localTime(value) {
    if (!value)
        return '—';
    const date = typeof value === 'number' ? new Date(value * 1000) : new Date(value);
    return isNaN(date.getTime()) ? '—' : date.toLocaleString();
}

function sessionLayout(rows) {
    const local = rows.filter(row => row.location === '本机');
    const containers = rows.filter(row => row.location === '容器');
    const other = rows.filter(row => row.location !== '本机' && row.location !== '容器');
    return {rows: local.concat(containers, other),
        separatorIndex: local.length && containers.length ? local.length : -1};
}

class SessionPanel {
    constructor() {
        this.destroyed = false;
        const extension = imports.misc.extensionUtils.getCurrentExtension();
        this.controlScript = extension.metadata['control-script'];
        // Local SVGs keep the same geometry across desktop icon themes.
        this.icons = {};
        for (const state of ['working', 'completed', 'empty', 'unknown'])
            this.icons[state] = new Gio.FileIcon({
                file: extension.dir.get_child('status-' + state + '-symbolic.svg'),
            });
        for (const state of ['working', 'completed', 'empty', 'unknown'])
            this.icons['claude-' + state] = new Gio.FileIcon({
                file: extension.dir.get_child('claude-' + state + '-symbolic.svg'),
            });
        this.buttons = new Map();
        this.hoverTimer = 0;
        this.hoverKey = null;
        this.tooltipKey = null;
        this.indicator = new PanelMenu.Button(0.0, 'Codex / Claude Code 会话', true);
        this.box = new St.BoxLayout({style_class: 'codex-sessions-box'});
        this.separator = new St.Widget({style_class: 'codex-group-separator',
            y_align: Clutter.ActorAlign.CENTER, visible: false, reactive: false});
        this.box.add_child(this.separator);
        this.indicator.add_child(this.box);
        Main.panel.addToStatusArea('codexSessions', this.indicator, 0, 'right');

        this.tooltip = new St.BoxLayout({
            vertical: true, reactive: false, visible: false,
            style_class: 'codex-session-tooltip',
        });
        this.title = this.makeLabel('codex-tooltip-title');
        this.state = this.makeLabel('codex-tooltip-state');
        this.detail = this.makeLabel('codex-tooltip-detail');
        this.summary = this.makeLabel('codex-tooltip-summary');
        Main.layoutManager.addChrome(this.tooltip);
        this.path = GLib.build_filenamev([GLib.get_user_cache_dir(), 'codex-session-panel', 'sessions.json']);
        // GNOME 3.36/GJS can abort on GInotifyFileMonitor toggle notifications
        // while the collector atomically replaces its snapshot. Poll on the
        // Shell's main loop instead; the existing timer also checks staleness.
        this.refresh();
        this.timer = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 1, () => {
            this.refresh();
            return GLib.SOURCE_CONTINUE;
        });
    }

    makeLabel(style) {
        const label = new St.Label({style_class: style, x_expand: true});
        label.clutter_text.set_line_wrap(true);
        label.clutter_text.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR);
        label.clutter_text.set_ellipsize(Pango.EllipsizeMode.NONE);
        this.tooltip.add_child(label);
        return label;
    }

    createButton(key) {
        const button = new St.Button({
            style_class: 'panel-button codex-session-button',
            reactive: true, can_focus: true, track_hover: true,
        });
        const content = new St.BoxLayout({style_class: 'codex-session-content',
            x_align: Clutter.ActorAlign.CENTER, y_align: Clutter.ActorAlign.CENTER});
        const icon = new St.Icon({icon_size: 16, width: 16, height: 16,
            style_class: 'codex-session-icon',
            x_align: Clutter.ActorAlign.CENTER, y_align: Clutter.ActorAlign.CENTER});
        content.add_child(icon);
        button.set_child(content);
        button.connect('notify::hover', () => {
            if (button.hover) {
                this.hoverKey = key;
                this.cancelHoverTimer();
                this.hoverTimer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 220, () => {
                    this.hoverTimer = 0;
                    this.showTooltip(key);
                    return GLib.SOURCE_REMOVE;
                });
            } else if (this.hoverKey === key) {
                this.hideTooltip();
            }
        });
        button.connect('clicked', () => this.showTooltip(key));
        button.connect('button-press-event', (actor, event) => this.handleButtonPress(key, event));
        button.connect('key-focus-in', () => this.showTooltip(key));
        button.connect('key-focus-out', () => this.hideTooltip());
        this.box.add_child(button);
        const item = {button, icon, row: null, blinkTimer: 0, controlPending: false};
        this.buttons.set(key, item);
        return item;
    }

    handleButtonPress(key, event) {
        if (event.get_button() === 1 && event.get_click_count() === 2) {
            this.requestExit(key);
            return Clutter.EVENT_STOP;
        }
        return Clutter.EVENT_PROPAGATE;
    }

    requestExit(key) {
        const item = this.buttons.get(key);
        if (!item || !item.row || key === '__health__' || item.controlPending)
            return;
        if (!this.controlScript) {
            Main.notify('无法执行会话操作', '请运行 start.sh 更新安装。');
            return;
        }
        const row = item.row;
        if (row.provider === 'claude' || row.control_supported === false) {
            Main.notify('Claude Code 状态监控', '请在原 Claude Code 会话中停止任务。');
            return;
        }
        if (row.status_source === 'process_log' && row.status !== 'working') {
            Main.notify(row.name, '此 VS Code 会话当前没有正在执行的任务。');
            return;
        }
        item.controlPending = true;
        try {
            const process = Gio.Subprocess.new(['/usr/bin/python3', this.controlScript, key],
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE);
            process.communicate_utf8_async(null, null, (child, result) => {
                if (this.destroyed)
                    return;
                try {
                    const [ok, output, errors] = child.communicate_utf8_finish(result);
                    const response = JSON.parse(output || '{}');
                    if (!ok || !child.get_successful() || !response.ok)
                        throw new Error(response.message || errors || '会话操作失败');
                    Main.notify(row.name, plain(response.message, 250));
                } catch (error) {
                    Main.notify('会话操作未完成', plain(error.message, 250));
                } finally {
                    item.controlPending = false;
                    if (this.tooltipKey === key && this.buttons.has(key))
                        this.updateTooltip(key);
                }
            });
        } catch (error) {
            item.controlPending = false;
            Main.notify('会话操作未完成', plain(error.message, 250));
        }
    }

    cancelHoverTimer() {
        if (this.hoverTimer) {
            GLib.source_remove(this.hoverTimer);
            this.hoverTimer = 0;
        }
    }

    stopBlink(item) {
        if (item.blinkTimer) {
            GLib.source_remove(item.blinkTimer);
            item.blinkTimer = 0;
        }
        item.button.remove_style_class_name('codex-session-complete-flash');
    }

    startBlink(item) {
        this.stopBlink(item);
        let phase = 0;
        item.button.add_style_class_name('codex-session-complete-flash');
        item.blinkTimer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 400, () => {
            phase++;
            if (phase >= 16) {
                item.blinkTimer = 0;
                item.button.remove_style_class_name('codex-session-complete-flash');
                return GLib.SOURCE_REMOVE;
            }
            if (phase % 2 === 0)
                item.button.add_style_class_name('codex-session-complete-flash');
            else
                item.button.remove_style_class_name('codex-session-complete-flash');
            return GLib.SOURCE_CONTINUE;
        });
    }

    updateStatus(item, row) {
        const previous = item.row ? item.row.status : null;
        item.row = row;
        const working = row.status === 'working';
        const done = row.status === 'completed';
        const empty = row.status === 'empty';
        const state = working ? 'working' : done ? 'completed' : empty ? 'empty' : 'unknown';
        item.icon.gicon = this.icons[(row.provider === 'claude' ? 'claude-' : '') + state];
        item.icon.style = 'color: ' + (working ? '#40bdff' : done ? '#46ed83' : empty ? '#a4acb5' : '#e5bc78') + ';';
        if (working)
            item.button.add_style_class_name('codex-session-working');
        else
            item.button.remove_style_class_name('codex-session-working');
        if (!done)
            this.stopBlink(item);
        else if (previous === 'working')
            this.startBlink(item);
        // Arm only after observing active work. Completion detail can arrive
        // one snapshot after the runtime first becomes idle.
        if (working)
            item.completionPending = true;
        else if (!done || row.outcome === 'interrupted' || item.controlPending)
            item.completionPending = false;
        else if (item.completionPending && row.outcome === 'completed') {
            item.completionPending = false;
            if (COMPLETION_NOTIFICATIONS_ENABLED) {
                const location = row.location ? '（' + plain(row.location, 30) + '）' : '';
                Main.notify('Codex 任务完成', plain(row.name, 160) + location);
            }
        }
        item.button.accessible_name = (row.provider === 'claude' ? 'Claude Code，' : 'Codex，') + plain(row.name, 160) + '，' + plain(row.status_text);
    }

    refresh() {
        // Tray extensions can reorder existing actors without adding one.
        const panelBox = this.indicator.container.get_parent();
        if (panelBox && panelBox.get_children()[0] !== this.indicator.container)
            panelBox.set_child_at_index(this.indicator.container, 0);
        let data;
        let stale = false;
        try {
            const [ok, bytes] = GLib.file_get_contents(this.path);
            if (!ok)
                throw new Error('读取失败');
            data = JSON.parse(ByteArray.toString(bytes));
            if (!Array.isArray(data.sessions))
                throw new Error('数据格式不正确');
            const age = (Date.now() - Date.parse(data.updated_at)) / 1000;
            stale = !Number.isFinite(age) || age > 15;
        } catch (error) {
            data = {sessions: [], errors: [{message: '采集服务未运行，请执行 codex_status/start.sh'}]};
        }
        const rows = data.sessions.map(row => Object.assign({}, row));
        if (stale) {
            rows.forEach(row => {
                row.status = 'unknown';
                row.status_text = '连接中断 · 状态待确认';
                row.summary = '';
            });
        }
        if (!rows.length || (data.errors || []).length) {
            const errors = (data.errors || []).map(error => plain(error.message, 180)).join('\n');
            rows.push({id: '__health__', name: 'AI 会话', status: errors || stale ? 'unknown' : 'empty',
                status_text: errors ? '采集异常' : stale ? '采集服务未更新' : '暂无打开的会话',
                summary: errors, cwd: '', model: ''});
        }
        const keys = new Set(rows.map(row => row.id));
        for (const [key, item] of this.buttons) {
            if (!keys.has(key)) {
                if (this.tooltipKey === key || this.hoverKey === key)
                    this.hideTooltip();
                this.stopBlink(item);
                item.button.destroy();
                this.buttons.delete(key);
            }
        }
        const layout = sessionLayout(rows);
        this.separator.visible = layout.separatorIndex >= 0;
        layout.rows.forEach((row, index) => {
            const item = this.buttons.get(row.id) || this.createButton(row.id);
            this.updateStatus(item, row);
            const offset = layout.separatorIndex >= 0 && index >= layout.separatorIndex ? 1 : 0;
            this.box.set_child_at_index(item.button, index + offset);
        });
        this.box.set_child_at_index(this.separator,
            layout.separatorIndex >= 0 ? layout.separatorIndex : rows.length);
        if (this.tooltipKey)
            this.updateTooltip(this.tooltipKey);
    }

    updateTooltip(key) {
        const item = this.buttons.get(key);
        if (!item || !item.row)
            return;
        const row = item.row;
        this.title.text = plain(row.name, 160);
        this.state.text = item.controlPending ? '正在处理会话退出请求…' : plain(row.status_text);
        this.state.style = 'color: ' + (row.status === 'working' ? '#74c0fc' : row.status === 'completed' ? '#8ce99a' : '#ffd43b') + ';';
        const details = [];
        if (key !== '__health__')
            details.push(row.provider === 'claude' ? 'Claude Code' : 'Codex');
        if (row.location)
            details.push(row.location + (row.model ? ' · ' + row.model : ''));
        if (row.cwd)
            details.push(plain(row.cwd, 300));
        if (row.status_source === 'process_log')
            details.push('来源：VS Code 独立会话');
        if (row.provider === 'claude')
            details.push('来源：Claude Code 运行状态 · PID ' + row.frontend_pid);
        if (row.completed_at && row.status === 'completed')
            details.push('结束时间：' + localTime(row.completed_at));
        else if (row.updated_at)
            details.push('最近更新：' + localTime(row.updated_at));
        if (row.provider === 'claude')
            details.push('仅监控；请在原会话中停止任务');
        else if (key !== '__health__')
            details.push(row.status_source === 'process_log' ? '双击：停止当前任务，保留 VS Code 会话' : '双击：退出对应终端 Codex 客户端');
        if (key !== '__health__')
            details.push('会话：' + plain(row.session_id || row.id, 80));
        this.detail.text = details.join('\n');
        this.detail.visible = details.length > 0;
        this.summary.text = key === '__health__' ? plain(row.summary) : '';
        this.summary.visible = key === '__health__' && Boolean(row.summary);
        this.positionTooltip(item.button);
    }

    positionTooltip(button) {
        const monitor = Main.layoutManager.findMonitorForActor(button) || Main.layoutManager.primaryMonitor;
        const [x, y] = button.get_transformed_position();
        const [, width] = this.tooltip.get_preferred_width(-1);
        const left = Math.max(monitor.x + 8, Math.min(x + button.width / 2 - width / 2, monitor.x + monitor.width - width - 8));
        this.tooltip.set_position(Math.round(left), Math.round(y + button.height + 8));
    }

    showTooltip(key) {
        if (!this.buttons.has(key))
            return;
        this.cancelHoverTimer();
        this.tooltipKey = key;
        this.tooltip.show();
        this.updateTooltip(key);
        this.tooltip.get_parent().set_child_above_sibling(this.tooltip, null);
    }

    hideTooltip() {
        this.cancelHoverTimer();
        this.tooltipKey = null;
        this.hoverKey = null;
        this.tooltip.hide();
    }

    destroy() {
        this.destroyed = true;
        if (this.timer)
            GLib.source_remove(this.timer);
        this.cancelHoverTimer();
        for (const item of this.buttons.values())
            this.stopBlink(item);
        Main.layoutManager.removeChrome(this.tooltip);
        this.tooltip.destroy();
        this.indicator.destroy();
        this.buttons.clear();
    }
}

function init() {}
function enable() { controller = new SessionPanel(); }
function disable() {
    if (controller) {
        controller.destroy();
        controller = null;
    }
}
