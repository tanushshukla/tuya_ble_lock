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
  append(...nodes) {
    for (const node of nodes) if (node instanceof Element) node.parent = this;
    this.children.push(...nodes);
  }
  replaceChildren(...nodes) {
    const root = this.getRootNode();
    if (root.activeElement !== this && this.all().includes(root.activeElement)) root.activeElement = null;
    this.children = [];
    this.append(...nodes);
  }
  getRootNode() { return this.parent?.getRootNode() ?? this; }
  attachShadow() { return this.shadowRoot = new Element('shadow'); }
  focus() { if (!this.disabled) this.getRootNode().activeElement = this; }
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
function mount(onRelease) {
  const panel = new Panel(), events = {}, calls = [], subscriptions = [];
  let removed = 0;
  const connection = {
    connected: true,
    addEventListener(k, fn) { events[k] = fn; },
    removeEventListener(k) { delete events[k]; },
    async subscribeMessage(fn, msg, resubscribe) {
      subscriptions.push({fn, msg, resubscribe});
      return () => { removed++; onRelease?.(); };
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
const monitored = {...snapshot, locks:[{...snapshot.locks[0], can_check_availability:true, monitor_generation:'first'}]};
test('availability survives telemetry during and after a check, until monitor replacement', async () => {
  const {root, subscriptions, hass} = mount();
  const update = subscriptions[0].fn;
  update(monitored);
  let finish;
  hass.callWS = () => new Promise(resolve => { finish = resolve; });
  const pending = root.button('Check Tuya availability').onclick();
  const lock = monitored.locks[0];
  update({...snapshot, locks:[{...lock, available:true}, {...lock, target:'b'}]});
  finish({remote:'disabled', users:'empty'});
  await pending;
  assert.match(root.textContent, /Remote unlocking: disabled/);
  update({...snapshot, locks:[{...lock, target:'b', monitor_generation:'other'}, lock]});
  assert.match(root.textContent, /Last check.*Remote unlocking: disabled/);
  update({...snapshot, locks:[{...lock, monitor_generation:'replacement'}]});
  assert.doesNotMatch(root.textContent, /Remote unlocking: disabled/);
});
test('availability distinguishes failed prerequisite and endpoint subscription denial', async () => {
  const {root, subscriptions, hass} = mount();
  subscriptions[0].fn(monitored);
  hass.callWS = async () => ({prerequisite:'plan', remote:'not_checked', users:'not_checked'});
  await root.button('Check Tuya availability').onclick();
  assert.match(root.textContent, /Prerequisite: unsupported by subscription/);
  assert.match(root.textContent, /Remote unlocking: not checked. Device user list: not checked/);
  hass.callWS = async () => ({remote:'plan', users:'empty'});
  await root.button('Check Tuya availability').onclick();
  assert.match(root.textContent, /Remote unlocking: unsupported by subscription. Device user list: empty/);
  assert.doesNotMatch(root.textContent, /Prerequisite:/);
});
test('completed availability clears on lost eligibility and disconnect', async () => {
  const {root, subscriptions, hass, events} = mount();
  hass.callWS = async () => ({remote:'disabled', users:'empty'});
  subscriptions[0].fn(monitored);
  for (const loss of ['eligibility', 'disconnect']) {
    await root.button('Check Tuya availability').onclick();
    assert.match(root.textContent, /Remote unlocking: disabled/);
    if (loss === 'eligibility') subscriptions[0].fn(snapshot);
    else { events.disconnected(); events.ready(); }
    subscriptions.at(-1).fn(monitored);
    assert.doesNotMatch(root.textContent, /Remote unlocking: disabled/);
  }
});
test('availability separates enabled methods, cloud status and no returned users', async () => {
  const {root, subscriptions, hass} = mount();
  subscriptions[0].fn(monitored);
  hass.callWS = async () => ({cloud:'offline', remote:'without_password', users:'empty'});
  await root.button('Check Tuya availability').onclick();
  assert.match(root.textContent, /Tuya cloud: offline/);
  assert.match(root.textContent, /Remote unlocking: enabled without password/);
  assert.match(root.textContent, /Device user list: empty/);
  assert.equal(root.button('Lock').disabled, true);
  assert.equal(root.button('Unlock').disabled, true);
});
test('availability is manual, minimized and never enables controls', async () => {
  const {root, subscriptions, calls, hass} = mount();
  assert.equal(root.button('Check Tuya availability').disabled, true);
  subscriptions[0].fn(monitored);
  hass.callWS = async msg => { calls.push(msg); return {remote:'disabled', users:'empty', extra:'discard'}; };
  assert.deepEqual(calls, []);
  await root.button('Check Tuya availability').onclick();
  assert.deepEqual(calls, [{type:'tuya_ble_lock/availability', entry_id:'hub', target:'a', monitor_generation:'first'}]);
  assert.match(root.textContent, /Remote unlocking: disabled/);
  assert.doesNotMatch(root.textContent, /discard/);
  assert.equal(root.button('Unlock').disabled, true);
  root.button('Credentials').onclick();
  assert.match(root.textContent, /Device user list: empty/);
  assert.match(root.textContent, /no re-enrollment/i);
  assert.equal(root.button('Enroll').disabled, true);
});

for (const loss of ['connection','target','monitor','eligibility','hub','session']) test(`discard late availability after ${loss} change`, async () => {
  const {root, subscriptions, hass, events, panel} = mount();
  subscriptions[0].fn(monitored);
  let finish;
  hass.callWS = () => new Promise(resolve => { finish = resolve; });
  const pending = root.button('Check Tuya availability').onclick();
  if (loss === 'connection') { events.disconnected(); events.ready(); }
  else if (loss === 'monitor') subscriptions[0].fn({...snapshot, locks:[{...monitored.locks[0], monitor_generation:'new'}]});
  else if (loss === 'eligibility') subscriptions[0].fn(snapshot);
  else if (loss === 'hub') panel.panel = {config:{entry_ids:['other']}};
  else if (loss === 'session') panel.hass = {...hass, connection:{...hass.connection}};
  else subscriptions[0].fn({...snapshot, locks:[]});
  subscriptions.at(-1).fn(monitored);
  finish({remote:'disabled', users:'empty'});
  await pending;
  assert.doesNotMatch(root.textContent, /Remote unlocking: disabled/);
  assert.equal(root.button('Check Tuya availability').disabled, false);
});
test('enrollment guidance separates local intent and asks for no secrets', () => {
  const {root, subscriptions, calls} = mount();
  subscriptions[0].fn({...snapshot, members:[{member_id:'m',name:'Jo'}],
    assignments:[{member_id:'m',target:'a'}]});
  root.button('Credentials').onclick();
  assert.match(root.textContent, /Smart Life/);
  assert.match(root.textContent, /at the lock/);
  assert.match(root.textContent, /verification pending/i);
  assert.match(root.textContent, /Intended members: Jo/);
  assert.equal(root.all('input').length, 0);
  for (const action of ['Read slots','Enroll','Revoke']) assert.equal(root.button(action).disabled, true);
  assert.deepEqual(calls, []);
});
test('trusted named actions confirm separately and never infer physical state', async () => {
  const {root,hass,calls,subscriptions} = mount();
  const lock = {...snapshot.locks[0], name:'Hall', actions:{lock:{supported:true},unlock:{supported:true}}};
  const data = {...snapshot, locks:[lock]};
  subscriptions[0].fn(data);
  hass.callWS = async msg => {
    calls.push(msg);
    return msg.type.endsWith('/confirm') ? {token:'once'} : {...data,outcome:'accepted'};
  };
  for (const label of ['Lock','Unlock']) {
    let asked = 0;
    globalThis.window = {confirm(text) { asked++; assert.match(text,new RegExp(`${label} Hall.*H01.*a`)); return true; }};
    await root.button(label).onclick({isTrusted:false});
    assert.equal(calls.length,0);
    await root.button(label).onclick({isTrusted:true});
    const fields = {entry_id:'hub',target:'a',revision:0,action:label.toLowerCase()};
    assert.deepEqual(calls.splice(0), [{type:'tuya_ble_lock/confirm',...fields},
      {type:'tuya_ble_lock/command',...fields,token:'once'}]);
    assert.equal(asked, label === 'Unlock' ? 1 : 0);
    assert.ok(root.textContent.includes(`${label}ed.`));
    assert.match(root.textContent,/Handle engagement · Unknown/);
    assert.match(root.textContent,/Door position · Unknown/);
  }
  window.confirm = () => false;
  await root.button('Unlock').onclick({isTrusted:true});
  assert.equal(calls.length,0);
  hass.callWS = async msg => msg.type.endsWith('/confirm') ? {token:'once'} :
    {...data,outcome:'uncertain',reason:'Check the door first'};
  await root.button('Lock').onclick({isTrusted:true});
  assert.match(root.textContent,/No confirmation from the lock\. Check the door first/);
  assert.doesNotMatch(root.textContent,/Locked\./);
});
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

test('disconnect while fetching a confirmation cannot send a command', async () => {
  const {root,hass,calls,subscriptions,events} = mount();
  const lock = {...snapshot.locks[0], actions:{unlock:{supported:true}}};
  subscriptions[0].fn({...snapshot,locks:[lock]});
  globalThis.window = {confirm:() => true};
  hass.callWS = async msg => { calls.push(msg); events.disconnected(); return {token:'once'}; };
  await root.button('Unlock').onclick({isTrusted:true});
  assert.deepEqual(calls.map(m => m.type),['tuya_ble_lock/confirm']);
  assert.doesNotMatch(root.textContent,/once/);
});

test('unmapped door values are unknown even with fresh handle evidence', () => {
  const {root,subscriptions} = mount();
  subscriptions[0].fn({...snapshot,locks:[{...snapshot.locks[0],handle:true,door:true}]});
  assert.match(root.textContent,/Handle engagement · Engaged/);
  assert.match(root.textContent,/Door position · Unknown/);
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

test('both models interpret reconciled reports and individual motor receipts', () => {
  for (const model of ['B208APRO', 'H01']) {
    const {root, subscriptions} = mount();
    const received_at = '2026-12-01T12:00:00Z';
    const report = {value:1, source:'ble', received_at};
    const lock = {...snapshot.locks[0], model, readings:{motor_report:report}};
    const activity = [{...report,kind:'motor',target:'a'},
      {kind:'motor',target:'a',source:'developer',value:'locked',observed_at:received_at}];
    subscriptions[0].fn({...snapshot,locks:[lock],activity});
    assert.match(root.textContent,/Raw motor · 1/);
    assert.ok(root.textContent.includes(`Bluetooth · Observed unknown · Received ${new Date(received_at).toLocaleString()}`));
    assert.match(root.textContent,/Handle engagement · Unknown/);
    assert.equal(root.textContent.includes('Last reported outside handle · Engaged'), true);
    subscriptions[0].fn({...snapshot,locks:[{...lock,readings:{motor_report:null}}],activity});
    assert.doesNotMatch(root.textContent,/· Engaged|· Disengaged/);
    root.button('Activity').onclick();
    assert.deepEqual(root.all('strong').map(e => e.textContent),
      ['1 · Outside handle engaged', '0 · Outside handle disengaged']);
    assert.doesNotMatch(root.textContent,/\blocked\b|\bunlocked\b|manual/i);
  }
});

test('activity separates raw historical reports from outcomes without attribution', () => {
  const {root, subscriptions} = mount();
  subscriptions[0].fn({...snapshot, members:[{member_id:'b',name:'Someone'}], activity:[
    {kind:'motor', value:'locked', source:'developer', target:'a'},
    {kind:'access', value:'unlock_fingerprint', source:'developer', target:'a'},
    {kind:'command', value:'uncertain', source:'dispatcher', target:'a'},
  ]});
  root.button('Activity').onclick();
  assert.deepEqual(root.all('strong').map(e => e.textContent), ['0 · Outside handle disengaged', 'unlock_fingerprint', 'uncertain']);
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

test('terminal subscription event clears private data and invalidates still-connected forms', async () => {
  const {root, subscriptions, calls, removed} = mount();
  const publish = subscriptions[0].fn;
  publish({...snapshot, members:[{member_id:'m', name:'Confidential'}]});
  root.button('Members').onclick();
  const form = root.all('form')[0];
  form.all('input')[0].value = 'Stale';
  assert.match(root.textContent, /Confidential/);
  publish({invalidated:true});
  publish(snapshot);
  assert.doesNotMatch(root.textContent, /Confidential/);
  assert.equal(root.all('form').length, 0);
  await submit(form);
  assert.deepEqual(calls, []);
  assert.equal(removed(), 1);
});

test('same-name people and locks have distinct visible references and confirmation text', async () => {
  const {root, subscriptions, calls} = mount();
  subscriptions[0].fn({...snapshot,
    members:['person01more','person02more'].map(member_id => ({member_id, name:'Kim'})),
    locks:['target01more','target02more'].map(target => ({...snapshot.locks[0],target,name:'Hall'})),
    assignments:[{assignment_id:'row2',member_id:'person02more',target:'target02more'}]});
  root.button('Members').onclick();
  const cards = root.all('article');
  assert.match(cards[0].all('h3')[0].textContent, /Kim.*person01/);
  assert.match(cards[1].all('h3')[0].textContent, /Kim.*person02/);
  assert.match(cards[1].all('strong')[0].textContent, /Hall.*H01.*target02/);
  globalThis.window = {confirm(text) {
    assert.match(text, /Kim.*person02.*Hall.*H01.*target02/);
    return true;
  }};
  await root.button('Unlink').onclick();
  assert.deepEqual(calls[0].change, {op:'unlink',assignment_id:'row2'});
});

test('telemetry preserves keyboard focus on navigation, hub, refresh and settings link', () => {
  const {panel, root, subscriptions} = mount();
  panel.panel = {config:{entry_ids:['hub','second'],generation:'multi'}};
  const publish = subscriptions[1].fn;
  const second = {...snapshot.locks[0], target:'second'};
  publish({...snapshot, locks:[snapshot.locks[0], second]});
  const check = (find, data) => {
    find().focus();
    assert.equal(root.activeElement, find());
    publish(data);
    assert.ok(root.activeElement === find());
  };
  check(() => root.button('Activity'), {...snapshot, locks:[second,snapshot.locks[0]]});
  check(() => root.all('select')[0], {...snapshot, locks:[second,snapshot.locks[0]]});
  const refresh = () => root.all('article').find(c => c.textContent.includes('second')).button('Refresh');
  check(refresh, {...snapshot, locks:[snapshot.locks[0], {...second,available:true}]});
  assert.match(root.textContent, /Authenticated/);
  root.button('Settings').onclick();
  check(() => root.all('h2')[0], snapshot);
  check(() => root.all('a')[0], snapshot);
});

test('duplicate labels remain distinct when short ID prefixes collide', () => {
  const {root, subscriptions} = mount();
  const ids = ['12345678a', '12345678b'];
  subscriptions[0].fn({...snapshot,
    members:ids.map(member_id => ({member_id, name:'Kim'})),
    locks:ids.map(target => ({...snapshot.locks[0], target, name:'Hall'}))});
  root.button('Members').onclick();
  assert.equal(new Set(root.all('h3').map(el => el.textContent)).size, 2);
  assert.equal(new Set(root.all('option').map(el => el.textContent)).size, 2);
});

test('failed unsubscribe cannot prevent clearing a revoked view', async () => {
  const {root, subscriptions} = mount(() => { throw Error('already retired'); });
  await setImmediate();
  subscriptions[0].fn({invalidated:true});
  assert.equal(root.all('article').length, 0);
  assert.match(root.textContent, /Session ended/);
});
