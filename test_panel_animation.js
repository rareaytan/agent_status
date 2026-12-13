'use strict';

const assert = require('assert');
const fs = require('fs');
const vm = require('vm');

// Drive the real status and timer methods with a deterministic GLib clock.
const timers = new Map();
const notices = [];
let nextTimer = 1;
const GLib = {
    PRIORITY_DEFAULT: 0, SOURCE_REMOVE: false, SOURCE_CONTINUE: true,
    timeout_add(priority, interval, callback) {
        assert.strictEqual(interval, 400);
        const id = nextTimer++;
        timers.set(id, callback);
        return id;
    },
    source_remove(id) { timers.delete(id); },
};
const context = vm.createContext({imports: {
    gi: {Clutter: {EVENT_STOP: true, EVENT_PROPAGATE: false}, Gio: {}, GLib, Pango: {}, St: {}}, byteArray: {}, ui: {main: {notify: (...args) => notices.push(args)}, panelMenu: {}},
}});
vm.runInContext(fs.readFileSync(__dirname + '/gnome-extension/extension.js', 'utf8'), context);
const Panel = vm.runInContext('SessionPanel', context);
const panel = Object.create(Panel.prototype);
panel.icons = {working: 'progress-ring', completed: 'circle-check', empty: 'circle-minus', unknown: 'circle-alert'};
const classes = new Set();
const item = {row: null, blinkTimer: 0, icon: {}, button: {
    add_style_class_name(name) { classes.add(name); },
    remove_style_class_name(name) { classes.delete(name); },
}};
const working = {status: 'working', name: 'Test', status_text: '工作中'};
const done = {status: 'completed', name: 'Test', status_text: '工作完成', outcome: 'completed'};
const flash = 'codex-session-complete-flash';

panel.updateStatus(item, done);
assert.strictEqual(timers.size, 0, 'Existing completed tasks must not flash on startup');
assert.strictEqual(notices.length, 0, 'Existing completed tasks must not notify on startup');
panel.updateStatus(item, working);
assert(classes.has('codex-session-working'));
panel.updateStatus(item, done);
assert(!classes.has('codex-session-working'));
assert.strictEqual(notices.length, 0, 'Completion notifications are temporarily disabled');
assert(classes.has(flash));
const id = item.blinkTimer;
panel.updateStatus(item, done);
assert.strictEqual(item.blinkTimer, id, 'Refresh must not restart animation');
assert.strictEqual(notices.length, 0, 'Refresh must not send completion notification');
let litPhases = 1;
for (let tick = 1; tick <= 16; tick++) {
    const callback = timers.get(id);
    assert(callback);
    if (!callback())
        timers.delete(id);
    if (classes.has(flash))
        litPhases++;
}
assert.strictEqual(litPhases, 8, 'Exactly eight lit phases over 6.4 seconds');
assert.strictEqual(item.blinkTimer, 0);
assert(!classes.has(flash));
assert.strictEqual(item.icon.gicon, panel.icons.completed);
panel.updateStatus(item, done);
assert.strictEqual(timers.size, 0, 'Completed refresh must not replay animation');

panel.updateStatus(item, working);
panel.updateStatus(item, done);
panel.updateStatus(item, working);
assert.strictEqual(timers.size, 0, 'Restarting work cancels flashing');
assert(classes.has('codex-session-working'));
assert(!classes.has(flash));
panel.updateStatus(item, done);
panel.updateStatus(item, {status: 'unknown'});
assert.strictEqual(timers.size, 0, 'Connection uncertainty cancels flashing');
panel.updateStatus(item, working);
panel.updateStatus(item, done);
panel.stopBlink(item);
assert.strictEqual(timers.size, 0, 'Removal/disable cleanup cancels timers');
assert(!classes.has(flash));
console.log('PASS: working highlight, 8 flashes over 6.4 seconds, startup/refresh suppression, restart/error/removal cleanup');

notices.length = 0;
panel.updateStatus(item, working);
panel.updateStatus(item, {...done, outcome: null});
assert.strictEqual(notices.length, 0, 'Wait for a confirmed completion');
panel.updateStatus(item, {...done, location: '容器'});
panel.updateStatus(item, done);
assert.strictEqual(notices.length, 0, 'Confirmed container completion must remain silent');
panel.updateStatus(item, working);
panel.updateStatus(item, {...done, outcome: 'interrupted'});
assert.strictEqual(notices.length, 0, 'Interrupted tasks must not notify as completed');
panel.updateStatus(item, working);
panel.updateStatus(item, {status: 'unknown'});
panel.updateStatus(item, done);
assert.strictEqual(notices.length, 0, 'Reconnect must not replay a completion');
panel.updateStatus(item, working);
item.controlPending = true;
panel.updateStatus(item, done);
item.controlPending = false;
panel.updateStatus(item, done);
assert.strictEqual(notices.length, 0, 'Manual stop must not notify as completed');
panel.stopBlink(item);
console.log('PASS: completion notifications disabled; delayed/interrupted/reconnect/manual completions remain silent');

const actions = [];
panel.requestExit = key => actions.push(key);
const click = (button, count) => ({get_button: () => button, get_click_count: () => count});
assert.strictEqual(panel.handleButtonPress('thread', click(1, 1)), false);
assert.strictEqual(panel.handleButtonPress('thread', click(3, 2)), false);
assert.strictEqual(panel.handleButtonPress('thread', click(1, 2)), true);
assert.deepStrictEqual(actions, ['thread']);
console.log('PASS: only primary-button double-click requests session exit');

notices.length = 0;
context.imports.ui.main.notify = (...args) => notices.push(args);
const gio = context.imports.gi.Gio;
gio.SubprocessFlags = {STDOUT_PIPE: 1, STDERR_PIPE: 2};
let launched = 0;
let complete;
const child = {
    communicate_utf8_async(input, cancel, callback) { complete = callback; },
    communicate_utf8_finish() { return [true, '{"ok":true,"message":"已退出"}', '']; },
    get_successful() { return true; },
};
gio.Subprocess = {new(args) {
    assert.strictEqual(args[0], '/usr/bin/python3');
    assert.strictEqual(args[2], 'thread');
    launched++;
    return child;
}};
panel.controlScript = '/test/session_control.py';
panel.buttons = new Map([['thread', item]]);
panel.tooltipKey = null;
item.row = {...working, status_source: 'app_server'};
item.controlPending = false;
Panel.prototype.requestExit.call(panel, 'thread');
Panel.prototype.requestExit.call(panel, 'thread');
assert.strictEqual(launched, 1, 'Pending action prevents duplicate subprocesses');
complete(child, {});
assert.strictEqual(item.controlPending, false);
assert.strictEqual(notices.length, 1);
item.row = {...done, status_source: 'process_log'};
Panel.prototype.requestExit.call(panel, 'thread');
assert.strictEqual(launched, 1, 'Idle IDE sessions must not launch a stop action');
console.log('PASS: asynchronous action, duplicate-click guard, completed IDE no-op');

for (const state of ['working', 'completed', 'unknown'])
    panel.icons['claude-' + state] = 'claude-diamond-' + state;
panel.updateStatus(item, {...working, provider: 'claude'});
assert.strictEqual(item.icon.gicon, 'claude-diamond-working');
assert(item.button.accessible_name.startsWith('Claude Code，'));
assert(classes.has('codex-session-working'));
panel.updateStatus(item, {...done, provider: 'claude', outcome: null});
assert.strictEqual(item.icon.gicon, 'claude-diamond-completed');
assert(classes.has(flash));
panel.stopBlink(item);
item.row = {...working, provider: 'claude', control_supported: false};
Panel.prototype.requestExit.call(panel, 'thread');
assert.strictEqual(launched, 1, 'Claude double-click must never invoke Codex controls');
panel.updateStatus(item, {...done, provider: 'claude', status: 'unknown'});
assert.strictEqual(item.icon.gicon, 'claude-diamond-unknown');
assert(!classes.has(flash));
console.log('PASS: Claude diamond icons, shared status colors/flashing, accessible provider, read-only controls');
