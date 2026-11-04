'use strict';

const assert = require('assert');
const fs = require('fs');
const vm = require('vm');

// Drive the real status and timer methods with a deterministic GLib clock.
const timers = new Map();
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
    gi: {GLib, Pango: {}, St: {}}, byteArray: {}, ui: {main: {}, panelMenu: {}},
}});
vm.runInContext(fs.readFileSync(__dirname + '/gnome-extension/extension.js', 'utf8'), context);
const Panel = vm.runInContext('SessionPanel', context);
const panel = Object.create(Panel.prototype);
const classes = new Set();
const item = {row: null, blinkTimer: 0, icon: {}, button: {
    add_style_class_name(name) { classes.add(name); },
    remove_style_class_name(name) { classes.delete(name); },
}};
const working = {status: 'working', name: 'Test', status_text: '工作中'};
const done = {status: 'completed', name: 'Test', status_text: '工作完成'};
const flash = 'codex-session-complete-flash';

panel.updateStatus(item, done);
assert.strictEqual(timers.size, 0, 'Existing completed tasks must not flash on startup');
panel.updateStatus(item, working);
assert(classes.has('codex-session-working'));
panel.updateStatus(item, done);
assert(!classes.has('codex-session-working'));
assert(classes.has(flash));
const id = item.blinkTimer;
panel.updateStatus(item, done);
assert.strictEqual(item.blinkTimer, id, 'Refresh must not restart animation');
let litPhases = 1;
for (let tick = 1; tick <= 6; tick++) {
    const callback = timers.get(id);
    assert(callback);
    if (!callback())
        timers.delete(id);
    if (classes.has(flash))
        litPhases++;
}
assert.strictEqual(litPhases, 3, 'Exactly three lit phases');
assert.strictEqual(item.blinkTimer, 0);
assert(!classes.has(flash));
assert.strictEqual(item.icon.icon_name, 'emblem-ok-symbolic');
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
console.log('PASS: working highlight, 3 flashes, startup/refresh suppression, restart/error/removal cleanup');
