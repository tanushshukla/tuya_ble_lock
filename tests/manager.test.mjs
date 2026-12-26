import test from 'node:test';
import assert from 'node:assert/strict';
import { setImmediate } from 'node:timers/promises';

// Minimal text-only DOM. HTML insertion must never be needed for a label.
class Element {
  children = [];
  attrs = {};
  constructor(tag) { this.tag = tag; }
  set innerHTML(_) { throw Error('HTML injection'); }
  set textContent(value) { this.replaceChildren(String(value)); }
  get textContent() { return this.children.map(c => c.textContent ?? c).join(''); }
  setAttribute(key, value) { this.attrs[key] = String(value); }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  attachShadow() { return this.shadowRoot = new Element('shadow'); }
  focus() {}
  all(tag) {
    return [this, ...this.children.flatMap(c => c instanceof Element ? c.all() : [])]
      .filter(c => !tag || c.tag === tag);
  }
  button(label) {
    const button = this.all('button').find(b => b.textContent === label);
    assert.ok(button, label);
    return button;
  }
}
globalThis.HTMLElement = Element;
globalThis.document = { createElement: tag => new Element(tag) };
let Panel;
globalThis.customElements = { define(name, cls) {
  assert.equal(name, 'tuya-ble-lock-manager'); Panel = cls;
} };
const { canSubmit, credentialBadge } = await import('../custom_components/tuya_ble_lock/frontend/manager.mjs');
const label = '<img src=x onerror=alert(1)>';
const snapshot = {
  revision: 0, editable: true, members: [], assignments: [], activity: [],
  locks: [{ name: label, target: 'a', model: 'H01', available: false, coverage: 'partial',
    readings: { battery_percent: { value: 0, source: 'ble' }, motor_report: null },
    actions: { refresh: { supported: true } } }],
};
function mount() {
  const panel = new Panel(), events = {}, calls = [], subscriptions = [];
  let removed = 0;
  const connection = {
    connected: true,
    addEventListener(k, fn) { events[k] = fn; },
    removeEventListener(k) { delete events[k]; },
    async subscribeMessage(fn, msg, resubscribe) {
      subscriptions.push({fn, msg, resubscribe});
      return () => { removed++; };
    },
  };
  const hass = {connection, user: {is_admin: true, id: '1'}, async callWS(msg) {
    calls.push(msg); return snapshot;
  }};
  panel.panel = { config: { entry_ids: ['hub'] } };
  panel.hass = hass;
  panel.connectedCallback();
  subscriptions[0].fn(snapshot);
  return { panel, hass, events, calls, subscriptions, root: panel.shadowRoot, removed: () => removed };
}

test('stale edits and unsupported proof', () => {
  const staleView = { connected: true, editable: true, revision: 2, formRevision: 1 };
  assert.equal(canSubmit(staleView), false);
  for (const record of [null, { intended: true }, { stale: true, verified: true }])
    assert.doesNotMatch(credentialBadge(record), /verified/i);
});

test('navigation, literal labels, zero, missing readings and read-only refresh', async () => {
  const {root, calls, subscriptions} = mount();
  assert.deepEqual(subscriptions[0].msg, {type:'tuya_ble_lock/subscribe', entry_id:'hub'});
  assert.equal(subscriptions[0].resubscribe, false);
  assert.ok(root.all('h3').some(el => el.textContent === label));
  assert.match(root.textContent, /0%/);
  assert.match(root.textContent, /No report/);
  for (const action of ['Lock', 'Unlock']) assert.equal(root.button(action).disabled, true);
  await root.button('Refresh').onclick();
  assert.deepEqual(calls, [{type:'tuya_ble_lock/refresh', entry_id:'hub', target:'a'}]);
  for (const [tab, detail] of [['Credentials', /Fingerprint/], ['Activity', /partial/], ['Settings', /Bluetooth/]]) {
    root.button(tab).onclick();
    assert.match(root.textContent, detail);
  }
  assert.equal(root.all('a')[0].href, '/config/integrations/integration/tuya_ble_lock');
});

const submit = form => form.onsubmit({preventDefault() {}});
test('old forms and old subscriptions cannot submit across revisions, disconnect or unload', async () => {
  const {panel, root, calls, events, subscriptions, removed, hass} = mount();
  root.button('Members').onclick();
  const old = root.all('form')[0];
  old.all('input')[0].value = 'Ada';
  subscriptions[0].fn({...snapshot, revision: 1});
  submit(old);
  const form = root.all('form')[0];
  form.all('input')[0].value = 'Ada';
  events.disconnected();
  assert.equal(root.all('form').length, 0);
  events.ready();
  subscriptions[0].fn(snapshot);
  assert.equal(root.all('form').length, 0);
  subscriptions[1].fn({...snapshot, revision: 1});
  submit(form);
  assert.deepEqual(calls, []);
  const fresh = root.all('form')[0];
  fresh.all('input')[0].value = 'Ada';
  submit(fresh); submit(fresh);
  assert.deepEqual(calls, [{type:'tuya_ble_lock/edit', entry_id:'hub', revision:1, change:{op:'create', name:'Ada'}}]);
  panel.hass = {...hass, user:{is_admin:false}};
  assert.equal(root.all('form').length, 0);
  panel.disconnectedCallback();
  await setImmediate();
  assert.equal(removed(), 2);
  assert.deepEqual(events, {});
});

test('all directory operations use IDs; cancellation and orphan handling', async () => {
  const {root, hass, calls, subscriptions} = mount();
  let data = {...snapshot, members:[{name:label, member_id:'m'}]};
  const publish = fields => {
    data = {...data, ...fields, revision:data.revision + 1};
    subscriptions[0].fn(data);
  };
  hass.callWS = async msg => { calls.push(msg.change); return data; };
  publish({});
  root.button('Members').onclick();
  const rename = root.all('form')[1];
  assert.equal(rename.all('input')[0].value, label);
  rename.all('input')[0].value = 'Alex';
  subscriptions[0].fn({...data, activity:[{}]});
  assert.equal(root.all('form')[1], rename);
  await submit(rename);
  const link = root.all('form')[2];
  link.all('select')[0].value = 'a';
  await submit(link);
  publish({assignments:[{target:'a', member_id:'m', assignment_id:'row', orphaned:true}], locks:[]});
  assert.equal(root.button('Delete member').disabled, true);
  assert.match(root.textContent, /Registration removed/);
  globalThis.window = {confirm(text) {
    assert.ok(text.includes(label));
    assert.match(text, /does not revoke access/);
    return false;
  }};
  await root.button('Unlink').onclick();
  assert.equal(calls.length, 2);
  window.confirm = () => true;
  await root.button('Unlink').onclick();
  publish({assignments:[]});
  await root.button('Delete member').onclick();
  assert.deepEqual(calls, [{op:'rename',member_id:'m',name:'Alex'}, {op:'assign',member_id:'m',target:'a'},
    {op:'unlink',assignment_id:'row'}, {op:'delete',member_id:'m'}]);
  publish({editable:false});
  assert.equal(root.all('form').length, 0);
  assert.match(root.textContent, /Directory unavailable/);
});

test('conflict requires a new snapshot and hub reload invalidates old forms', async () => {
  const {panel, root, hass, subscriptions, calls} = mount();
  root.button('Members').onclick();
  hass.callWS = async msg => { calls.push(msg); throw Error('private'); };
  const form = root.all('form')[0];
  form.all('input')[0].value = 'Pat';
  await submit(form);
  assert.equal(root.all('form').length, 0);
  subscriptions[1].fn(snapshot);
  assert.doesNotMatch(root.textContent, /private/);
  assert.match(root.textContent, /Review the latest/);
  const prior = root.all('form')[0];
  prior.all('input')[0].value = 'Pat';
  panel.panel = {config:{entry_ids:['hub'], generation:'next'}};
  subscriptions[2].fn(snapshot);
  await submit(prior);
  assert.equal(calls.length, 1);
});

test('activity separates raw historical reports from outcomes without attribution', () => {
  const {root, subscriptions} = mount();
  subscriptions[0].fn({...snapshot, members:[{member_id:'b',name:'Someone'}], activity:[
    {kind:'motor', value:'locked', source:'developer', target:'a'},
    {kind:'access', value:'unlock_fingerprint', source:'developer', target:'a'},
    {kind:'command', value:'uncertain', source:'dispatcher', target:'a'},
  ]});
  root.button('Activity').onclick();
  assert.deepEqual(root.all('strong').map(e => e.textContent), ['0', 'unlock_fingerprint', 'uncertain']);
  assert.doesNotMatch(root.textContent, /Someone|locked/);
});

test('a missing motor reading is distinct from zero and stale UI is cleared on HA disconnect', () => {
  const {panel, root, hass, subscriptions} = mount();
  subscriptions[0].fn({...snapshot, locks:[{...snapshot.locks[0], readings:{motor_report:{value:0, source:'ble'}}}]});
  assert.match(root.textContent, /Raw motor · 0/);
  panel.hass = {...hass, connected:false};
  assert.match(root.textContent, /Disconnected/);
  assert.ok(!root.textContent.includes(label));
  panel.hass = {...hass, connected:true};
  assert.equal(subscriptions.length, 2);
});

test('a slow refresh cannot restore a removed target at the same directory revision', async () => {
  const {root, hass, subscriptions} = mount();
  let finish;
  hass.callWS = () => new Promise(resolve => { finish = resolve; });
  const pending = root.button('Refresh').onclick();
  subscriptions[0].fn({...snapshot, locks:[]});
  finish(snapshot);
  await pending;
  assert.equal(root.all('h3').length, 0);
});
