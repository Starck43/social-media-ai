const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const root = path.resolve(__dirname, '..', '..');

test('P23-T54 scenarios template uses canonical custom UI controls and preserves existing hub structure', () => {
  const html = fs.readFileSync(path.join(root, 'app/web/templates/web/scenarios.html'), 'utf8');
  assert.ok(html.includes('data-nl-scenario-builder'), 'NL builder container missing');
  assert.ok(html.includes('data-nl-step-preview'), '5-step vertical preview missing');
  assert.ok(html.includes('data-role-template-gallery'), '10 role templates gallery missing');
  assert.ok(html.includes('popover_select('), 'popover_select macro missing');
  assert.ok(html.includes('choice_check()'), 'choice_check macro missing');
  assert.ok(html.includes('switch_toggle('), 'switch_toggle macro missing');
  assert.ok(html.includes('ui-segments scenario-hub-segments'), 'Existing segmented tabs must remain intact');
  assert.ok(html.includes('data-page-dock-context'), 'Floating dock page context missing');
  assert.ok(!html.split('data-role-template-gallery')[0].includes('data-scenario-group='), 'NL section must not interfere with data-scenario-group selectors');
});

test('P23-T54 JS avoids unsafe innerHTML and enforces HITL lock on external write actions', () => {
  const nlJs = fs.readFileSync(path.join(root, 'app/static/js/scenario-nl-builder.js'), 'utf8');
  const ctxJs = fs.readFileSync(path.join(root, 'app/static/js/context_panel.js'), 'utf8');
  assert.ok(nlJs.includes('EXTERNAL_WRITE_ACTIONS') && nlJs.includes('enforceHitlLock'));
  assert.ok(nlJs.includes('chat-dock:update-sidebar'));
  assert.ok(!nlJs.includes('innerHTML'), 'scenario-nl-builder.js must not use innerHTML');
  assert.ok(!ctxJs.includes('innerHTML'), 'context_panel.js must not use innerHTML');
});
