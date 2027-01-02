const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const root = path.resolve(__dirname, '..', '..');

test('P23-T53 dashboard template uses canonical custom components and preserves Today section order', () => {
  const html = fs.readFileSync(path.join(root, 'app/web/templates/web/dashboard.html'), 'utf8');
  assert.ok(html.includes('data-morning-brief-priorities'), 'Morning brief top-3 container missing');
  assert.ok(html.includes('data-today-memory-panel'), 'Workspace memory panel missing');
  assert.ok(html.includes('class="ui-segments"'), 'Memory visibility segmented control missing');
  assert.ok(html.includes('popover_select('), 'Category popover_select macro missing');
  assert.ok(html.includes('switch_toggle('), 'Active switch_toggle macro missing');
  assert.ok(html.includes('ui-button-danger-quiet') && html.includes('data-confirm='), 'ui-confirm destructive delete missing');
  assert.ok(html.includes('data-decision-draft-input') && html.includes('data-decision-diff'), 'Inline HITL editor/diff missing');
  assert.ok(html.indexOf('data-today-section="brief"') < html.indexOf('data-today-section="today_plan"'));
});

test('P23-T53 chat dock and memory handlers avoid unsafe innerHTML', () => {
  const dockHtml = fs.readFileSync(path.join(root, 'app/web/templates/web/_chat_dock.html'), 'utf8');
  const ctxJs = fs.readFileSync(path.join(root, 'app/static/js/context_panel.js'), 'utf8');
  const todayJs = fs.readFileSync(path.join(root, 'app/static/js/today-actions.js'), 'utf8');
  const p23Chunk = todayJs.slice(todayJs.indexOf('// P23-T53:'));
  assert.ok(dockHtml.includes('data-dock-context-sidebar'), 'Dock contextual sidebar missing');
  assert.ok(dockHtml.includes('data-dock-sidebar-toggle'), 'Dock sidebar toggle missing');
  assert.ok(ctxJs.includes('renderDockSidebar') && ctxJs.includes('is-sidebar-open'), 'Dock sidebar renderer missing');
  assert.ok(!ctxJs.includes('innerHTML'), 'context_panel.js must not use innerHTML');
  assert.ok(p23Chunk.length > 0 && !p23Chunk.includes('innerHTML'), 'P23-T53 JS handlers must not use innerHTML');
});
