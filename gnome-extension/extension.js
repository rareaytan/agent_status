'use strict';

const {Clutter, GLib, Pango, St} = imports.gi;
const ByteArray = imports.byteArray;
const Main = imports.ui.main;
const PanelMenu = imports.ui.panelMenu;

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

class SessionPanel {
    constructor() {
        this.buttons = new Map();
        this.hoverTimer = 0;
        this.hoverKey = null;
        this.tooltipKey = null;
        this.indicator = new PanelMenu.Button(0.0, 'Codex 会话', true);
        this.box = new St.BoxLayout({style_class: 'codex-sessions-box'});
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
        button.connect('key-focus-in', () => this.showTooltip(key));
        button.connect('key-focus-out', () => this.hideTooltip());
        this.box.add_child(button);
        const item = {button, icon, row: null, blinkTimer: 0};
        this.buttons.set(key, item);
        return item;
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
            if (phase >= 6) {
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
        item.icon.icon_name = working ? 'view-refresh-symbolic' : done ? 'emblem-ok-symbolic' : empty ? 'utilities-terminal-symbolic' : 'dialog-warning-symbolic';
        item.icon.style = 'color: ' + (working ? '#c5e8ff' : done ? '#8ce99a' : empty ? '#adb5bd' : '#ffd43b') + ';';
        if (working)
            item.button.add_style_class_name('codex-session-working');
        else
            item.button.remove_style_class_name('codex-session-working');
        if (!done)
            this.stopBlink(item);
        else if (previous === 'working')
            this.startBlink(item);
        item.button.accessible_name = plain(row.name, 160) + '，' + plain(row.status_text);
    }

    refresh() {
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
            rows.push({id: '__health__', name: 'Codex', status: errors || stale ? 'unknown' : 'empty',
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
        rows.forEach((row, index) => {
            const item = this.buttons.get(row.id) || this.createButton(row.id);
            this.updateStatus(item, row);
            this.box.set_child_at_index(item.button, index);
        });
        if (this.tooltipKey)
            this.updateTooltip(this.tooltipKey);
    }

    updateTooltip(key) {
        const item = this.buttons.get(key);
        if (!item || !item.row)
            return;
        const row = item.row;
        this.title.text = plain(row.name, 160);
        this.state.text = plain(row.status_text);
        this.state.style = 'color: ' + (row.status === 'working' ? '#74c0fc' : row.status === 'completed' ? '#8ce99a' : '#ffd43b') + ';';
        const details = [];
        if (row.location)
            details.push(row.location + (row.model ? ' · ' + row.model : ''));
        if (row.cwd)
            details.push(plain(row.cwd, 300));
        if (row.completed_at && row.status === 'completed')
            details.push('结束时间：' + localTime(row.completed_at));
        else if (row.updated_at)
            details.push('最近更新：' + localTime(row.updated_at));
        if (key !== '__health__')
            details.push('会话：' + plain(row.id, 50));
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
