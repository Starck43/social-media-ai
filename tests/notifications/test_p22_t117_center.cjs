// Real shell state, intercepted HTTP only.
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const sandbox = { URLSearchParams, document: {documentElement: {dataset: {}, style: {setProperty(){}}}, addEventListener(){}} };
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync('app/static/js/shell.js', 'utf8') + '\nthis.pref = AttentionPreferences;', sandbox);
const prefs = sandbox.pref, bell = sandbox.notificationsBell('fixture', 7, 101);
const previous = {...prefs.defaults(), connections:false, tasks:false};
const upgraded = prefs.upgrade(previous);
assert.equal(upgraded.categories.delivery, 'off');
assert.equal(upgraded.categories.connections, 'off');
assert.equal(upgraded.popup, false);
assert.equal(prefs.valid(JSON.parse(JSON.stringify(upgraded, Object.keys(upgraded)))), false);
const item = (id, category, group_key = null) => ({key:'notification:user:101:'+id, id, read_id:id,
    workspace_id:7, kind:'notification', category, group_key, title:'Synthetic', message:'Private fixture'});
bell.preferences = {...upgraded, popup:true};
bell.preferencesReady = true;
bell.complete = true;
const refresh = (...items) => {bell.items = items; bell.considerPopup(); return bell.showPopup();};
const old = item(1,'approvals'), result = item(2,'results'), error = item(3,'errors','one'), repeat = item(4,'errors','one');
assert.equal(refresh(old), false);
assert.equal(refresh(result, old), false);
assert.equal(refresh(error, result, old), true);
assert.ok(!bell.popupText.includes('Private'));
assert.equal(refresh(repeat, error, result, old), false);
assert.equal(bell.rows().length, 3);
assert.equal(bell.rows()[0].repeats, 1);
bell.filter = 'action';
assert.equal(bell.rows().length, 2);
bell.expanded.add(bell.rows()[0].group);
assert.equal(bell.rows().length, 3);
bell.expanded.clear();
bell.$refs = {}; bell.$nextTick = fn => fn();
let submitted;
sandbox.fetch = async (url, options) => {
    if (options.method === 'POST') submitted = options.body.getAll('ids');
    return {ok:true, json:async()=>({context:{workspace_id:7,user_id:101}, marked:2, notifications:[], count:0, has_more:false, complete:true, task_events_authorized:false})};
};
bell.readAll().then(() => {
    assert.deepEqual(submitted,['4','1']);
    assert.equal(bell.contextChanged,false);
    assert.equal(refresh(old),false);
    assert.equal(refresh(item(5,'reminders')),true);
    bell.preferences.popup=false;
    assert.equal(refresh(item(6,'errors')),false);
    console.log('T117 alert policy, privacy, grouping and scoped acknowledgement passed');
}).catch(error=>{console.error(error);process.exitCode=1;});
