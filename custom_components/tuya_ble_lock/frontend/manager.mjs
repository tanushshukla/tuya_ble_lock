// No persistent client state. A subscription always begins with a full snapshot.
const pages = ['Locks', 'Members', 'Credentials', 'Activity', 'Settings'];
const setupUrl = '/config/integrations/integration/tuya_ble_lock';
const styles = `
  :host { display:block; height:100%; overflow:auto; background:var(--primary-background-color);
    color:var(--primary-text-color); font:inherit; line-height:1.5; overflow-wrap:anywhere }
  * { box-sizing:border-box; min-width:0 }
  header,nav,.row,form { display:flex; align-items:center; gap:10px; flex-wrap:wrap }
  header { background:var(--app-header-background-color,var(--card-background-color));
    color:var(--app-header-text-color); padding:6px 16px; min-height:58px }
  h1,h2,h3,h4,p { margin:0 } h1,h3 { font-size:1.2rem } h2 { font-size:1.6rem; margin-bottom:14px }
  h4 { font-size:1rem } main { max-width:1080px; margin:auto; padding:16px clamp(12px,4vw,40px) 60px }
  nav { gap:4px; padding-bottom:14px; margin-bottom:20px; border-bottom:1px solid var(--divider-color) }
  button,input,select,a { min-height:44px; max-width:100%; font:inherit; padding:9px 14px;
    background:transparent; color:inherit; border-radius:10px; border:1px solid var(--divider-color) }
  input,select { flex:1 1 12rem; background:var(--card-background-color) }
  button,a { font-weight:600; cursor:pointer } a { display:inline-block; text-underline-offset:3px }
  nav button { border-color:transparent } button:hover:enabled,a:hover { border-color:var(--primary-color) }
  [aria-current],.primary { background:var(--primary-color); color:var(--text-primary-color,#fff) }
  :focus-visible { outline:3px solid var(--primary-color); outline-offset:3px }
  button:disabled { color:var(--secondary-text-color); cursor:not-allowed; border-style:dashed }
  .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,22rem),1fr)); gap:16px }
  article { border:1px solid var(--divider-color); background:var(--ha-card-background,var(--card-background-color));
    border-radius:var(--ha-card-border-radius,14px); padding:clamp(14px,3vw,24px); align-self:start }
  article,section { display:grid; gap:14px } .row { justify-content:space-between }
  .detail { border-top:1px solid var(--divider-color); padding-top:12px }
  small,.muted { color:var(--secondary-text-color); font-size:.9rem; display:block }
  .badge { font-size:.85rem; font-weight:600; border-radius:20px; padding:5px 10px;
    background:var(--secondary-background-color); border:1px solid var(--divider-color) }
  .notice { border-inline-start:4px solid var(--warning-color); padding:6px 12px }
  [role=status]:not(:empty) { margin-bottom:16px; font-weight:600 }
  @media(max-width:520px) { nav button { flex:auto; padding:8px } form>* { flex:auto } }
`;

function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (cls) node.className = cls;
  return node;
}
function group(cls, ...nodes) {
  const box = el('div', null, cls);
  box.append(...nodes);
  return box;
}
function button(label, action, cls) {
  const b = el('button', label, cls);
  b.type = 'button';
  b.disabled = !action;
  b.onclick = action;
  return b;
}
function configLink() {
  const link = el('a', 'Open integration settings');
  link.href = setupUrl;
  return link;
}
function provenance(report) {
  const time = value => value ? new Date(value).toLocaleString() : 'unknown';
  const source = {ble:'Bluetooth', developer:'Developer history', tuya:'Tuya', dispatcher:'Dispatcher'};
  return el('small', `${source[report.source]} · Observed ${time(report.observed_at)} · Received ${time(report.received_at)}`);
}
function reading(label, report, unit = '') {
  const present = report?.value != null;
  const block = group('detail', el('h4', `${label} · ${present ? report.value + unit : 'No report'}`));
  if (present) block.append(provenance(report));
  return block;
}
export function canSubmit({connected, editable, revision, formRevision, busy}) {
  return connected === true && editable === true && !busy && Number.isSafeInteger(revision)
    && revision === formRevision;
}
export function credentialBadge(link) {
  if (link?.orphaned) return 'Registration removed';
  return link && !link.stale ? 'Intended only' : 'Unknown';
}

function namedForm(label, control, save) {
  const form = el('form');
  form.autocomplete = 'off';
  control.required = true;
  const submit = button(label, null, 'primary');
  submit.type = 'submit';
  submit.disabled = false;
  form.append(control, submit);
  form.onsubmit = event => {
    event.preventDefault();
    if (control.value.trim()) return save(control.value.trim());
  };
  return form;
}
function nameField(name = '', label = name) {
  const input = el('input');
  input.setAttribute('aria-label', name ? `New display name for ${label}` : 'Member display name');
  input.placeholder = 'Display name';
  input.maxLength = 100;
  input.value = name;
  return input;
}
function reference(id, records, key) {
  const prefix = id.slice(0, 8);
  return records.some(row => row[key] !== id && row[key].startsWith(prefix)) ? id : prefix;
}
function memberLabel(data, member) {
  const {member_id, name} = member;
  return data.members.some(other => other.member_id !== member_id && other.name === name)
    ? `${name} · ${reference(member_id, data.members, 'member_id')}` : name;
}
function registration(data, target) {
  return reference(target, [...data.locks, ...data.assignments], 'target');
}
function lockLabel(data, lock) {
  return `${lock.name} · ${lock.model} · ${registration(data, lock.target)}`;
}
function members(section, data, edit) {
  section.append(el('p', 'Private household directory. Adding a person or linking a lock grants no access. Unlinking or deleting local records never revokes access.', 'notice'),
    el('p', 'Use display names only. Never enter PINs, passwords or biometric data.', 'muted'));
  if (edit) section.append(namedForm('Add member', nameField(), name => edit({op:'create', name})));
  if (!data.members.length) section.append(el('p', 'No members to show.'));
  const grid = group('grid');
  for (const member of data.members) {
    const {member_id} = member;
    const name = memberLabel(data, member);
    const card = el('article');
    const links = data.assignments.filter(a => a.member_id === member_id);
    card.append(el('h3', name));
    if (edit) card.append(namedForm('Rename', nameField(member.name, name), value => edit({op:'rename', member_id, name:value})));
    if (!links.length) card.append(el('p', 'No linked locks', 'muted'));
    for (const link of links) {
      const lock = data.locks.find(l => !link.orphaned && l.target === link.target);
      const title = lock ? lockLabel(data, lock) : `Former registration · ${registration(data, link.target)}`;
      const row = group('row detail', el('strong', title), el('span', credentialBadge(link), 'badge'));
      if (edit) row.append(button('Unlink', () => edit({op:'unlink', assignment_id:link.assignment_id},
        `Unlink ${name} from ${title}? This removes only the local link and does not revoke access on the lock.`)));
      card.append(row);
    }
    if (edit) {
      const choices = data.locks.filter(l => !links.some(a => a.target === l.target));
      if (choices.length) {
        const select = el('select');
        select.setAttribute('aria-label', `Lock for ${name}`);
        for (const lock of choices) {
          const option = el('option', lockLabel(data, lock));
          option.value = lock.target;
          select.append(option);
        }
        card.append(namedForm('Link lock', select, target => edit({op:'assign', member_id, target})));
      }
      card.append(button('Delete member', links.length ? null : () => edit({op:'delete', member_id},
        `Delete ${name} from the local directory? This does not revoke access.`)));
      if (links.length) card.append(el('small', 'Unlink all locks before deleting this member.'));
    }
    grid.append(card);
  }
  section.append(grid);
}

function deviceActions(card, lock, actions, command) {
  const row = group('row');
  const reasons = new Set();
  for (const [key, label] of Object.entries(actions)) {
    const enabled = command && lock.actions[key]?.supported === true;
    const control = button(label, enabled ? event => {
      if (event.isTrusted === true) return command(lock, key, label);
    } : null);
    control.setAttribute('aria-label', `${label} · ${lock.name}`);
    row.append(control);
    if (!lock.actions[key]?.supported) reasons.add(lock.actions[key]?.reason ?? 'Device authorization unavailable');
  }
  card.append(row, el('small', [...reasons].join(' · ')));
}
function reportedHandle(value) {
  return value === 1 ? 'Engaged' : value === 0 ? 'Disengaged' : null;
}

function activity(card, lock, data) {
  card.append(el('p', `Developer history coverage: ${lock.coverage}`));
  for (const [kind, title] of Object.entries({motor:'Motor reports', access:'Access & alarms', command:'Last command outcome'})) {
    card.append(el('h4', title, 'detail'));
    const rows = data.activity.filter(row => row.target === lock.target && row.kind === kind);
    if (!rows.length) card.append(el('small', 'No retained reports'));
    for (const row of rows) {
      let value = row.value;
      if (kind === 'motor') {
        if (row.source === 'developer') value = value === 'locked' ? 0 : value === 'unlocked' ? 1 : 'unknown';
        const indication = reportedHandle(value);
        if (indication) value = `${value} · Outside handle ${indication.toLowerCase()}`;
      }
      card.append(group('', el('strong', String(value)), provenance(row)));
    }
  }
}
function commandText(action, result) {
  if (result.outcome === 'accepted') return action === 'lock' ? 'Locked.' : 'Unlocked.';
  const failure = result.outcome === 'uncertain' ? 'No confirmation from the lock.' : 'The command did not go through.';
  return `${failure} ${result.reason ?? 'Check the door before trying again.'}`;
}
function availabilityText(result) {
  const errors = {not_checked:'not checked', plan:'unsupported by subscription', malformed:'invalid response',
    rate_limit:'rate limited', error:'request failed'};
  const remote = {...errors, disabled:'disabled', with_password:'enabled with password',
    without_password:'enabled without password', both:'enabled with and without password'};
  const users = {...errors, empty:'empty', nonempty:'nonempty'};
  const label = (map, key) => typeof key === 'string' && Object.hasOwn(map, key) ? map[key] : 'invalid response';
  const cloud = ['online', 'offline'].includes(result.cloud) ? result.cloud : 'unknown';
  const prerequisite = result.prerequisite ? `Prerequisite: ${label(errors, result.prerequisite)}. ` : '';
  return `${prerequisite}Tuya cloud: ${cloud}. Remote unlocking: ${label(remote, result.remote)}. Device user list: ${label(users, result.users)}.`;
}

function locks(section, page, data, refresh, controls, command, check, availability) {
  section.append(el('p', {
    Locks:'Lock and Unlock work over Bluetooth and can take a few seconds to connect. Close Smart Life first: the lock talks to one device at a time. The state shown is the last motor report, not whether the door is closed.',
    Credentials:'Use Smart Life for enrollment and revocation. Device slots and access cannot be verified here. Local links describe intent only.',
    Activity:'Uploads may be delayed or incomplete. Reports can repeat and do not establish transitions, identity or current state. Command acceptance does not prove a physical change.',
    Settings:'Register locks and configure keys in the integration. Persistent listening is optional and defaults off. Use the existing device switch; listening can delay Smart Life and use more battery.',
  }[page], 'muted'));
  if (page === 'Settings' || !data.locks.length) {
    const link = configLink();
    controls.set('config', link);
    section.append(link);
  }
  if (!data.locks.length) section.append(el('p', 'No matching registrations available. Check hub configuration.'));
  const grid = group('grid');
  for (const lock of data.locks) {
    const card = el('article');
    card.append(el('small', `${lock.model} · ${registration(data, lock.target)}`), el('h3', lock.name));
    if (page === 'Locks' || page === 'Settings') {
      card.append(group('row', el('strong', 'Bluetooth'), el('span', lock.available ? 'Authenticated' : 'Offline', 'badge')));
      if (lock.failure_stage) card.append(el('p', `Failed at: ${lock.failure_stage}`, 'notice'));
      if (page === 'Locks') {
        const update = button('Refresh', refresh && lock.actions.refresh?.supported ? () => refresh(lock.target) : null, 'primary');
        update.setAttribute('aria-label', `Refresh · ${lockLabel(data, lock)}`);
        controls.set(`refresh:${lock.target}`, update);
        const motor = reading('Raw motor', lock.readings.motor_report);
        const indication = reportedHandle(lock.readings.motor_report?.value);
        if (indication) motor.append(el('h4', `Last reported outside handle · ${indication}`));
        card.append(reading('Battery', lock.readings.battery_percent, '%'), motor, update);
        if (!lock.actions.refresh?.supported) card.append(el('small', lock.actions.refresh?.reason ?? 'Refresh unavailable'));
        card.append(el('p', `Current: Handle engagement · ${lock.handle === true ? 'Engaged' : lock.handle === false ? 'Disengaged' : 'Unknown'}`),
          el('p', `Door position · ${lock.door === 'open' ? 'Open' : lock.door === 'closed' ? 'Closed' : 'Unknown'}`),
          el('p', `Last command outcome · ${lock.outcome ?? 'None'}`));
        deviceActions(card, lock, {lock:'Lock', unlock:'Unlock'}, command);
      } else {
        card.append(el('p', `Developer history coverage: ${lock.coverage}`),
          el('p', lock.actions.lock?.supported ? 'Lock and Unlock available' : lock.actions.lock?.reason ?? 'Device controls unavailable'));
      }
    } else if (page === 'Credentials') {
      card.append(el('h4', 'Device verification pending'),
        el('p', `In Smart Life, select ${lockLabel(data, lock)} (${lock.model}). Check the lock and member before adding or removing a credential.`),
        el('p', 'For enrollment, follow the device prompts. Enter a PIN or scan a finger only at the lock. Never enter secrets in this panel.'),
        el('p', 'For removal, check the exact credential in Smart Life. Confirm the result there before relying on it. Unlinking a member here leaves device access unchanged.'));
      for (const kind of ['Fingerprint', 'PIN']) card.append(el('h4', `${kind} slots · Unknown`, 'detail'),
        el('small', 'Source unavailable · No device verification'));
      const names = data.members.filter(m => data.assignments.some(a => !a.orphaned && a.target === lock.target && a.member_id === m.member_id));
      card.append(el('p', `Intended members: ${names.map(m => memberLabel(data, m)).join(', ') || 'None'}`));
      deviceActions(card, lock, {read_credentials:'Read slots', enroll:'Enroll', revoke:'Revoke'});
    } else activity(card, lock, data);
    if (page === 'Locks' || page === 'Credentials') {
      card.append(el('p', 'Bluetooth reports cannot verify cloud permissions or credential slots. Existing fingerprints need no re-enrollment.'));
      const eligible = lock.can_check_availability === true && !!lock.monitor_generation;
      const inspect = button('Check Tuya availability', eligible && check ? () => check(lock) : null);
      inspect.setAttribute('aria-label', `Check Tuya availability · ${lockLabel(data, lock)}`);
      controls.set(`availability:${lock.target}`, inspect);
      card.append(inspect);
      if (!eligible) card.append(el('p', 'Requires an active, opted-in Developer monitor for this lock.'));
      else {
        const last = availability.get(lock.target);
        if (last?.text) card.append(el('p', `Last check (historical): ${last.text}`, 'notice'));
        card.append(el('p', 'An enabled method does not guarantee reachability. These results do not establish lock state or verify whether credentials exist.'));
      }
    }
    grid.append(card);
  }
  section.append(grid);
}

class Manager extends (globalThis.HTMLElement ?? class {}) {
  page = 'Locks';
  epoch = 0;
  constructor() {
    super();
    this.attachShadow({mode:'open'});
  }
  set hass(value) { this.ha = value; this.sync(); }
  set panel(value) { this.config = value?.config; this.sync(); }
  set narrow(value) {
    this.compact = value;
    if (this.menu) this.menu.narrow = value;
  }
  connectedCallback() { this.mounted = true; this.sync(); }
  disconnectedCallback() {
    this.mounted = false;
    this.detach();
    this.shadowRoot.replaceChildren();
  }
  detach() {
    this.connection?.removeEventListener('disconnected', this.offline);
    this.connection?.removeEventListener('ready', this.ready);
    this.connection = null;
    this.reset();
  }
  reset() {
    this.epoch++;
    this.availability = new Map();
    this.data = this.view = this.heading = this.content = this.controls = null;
    this.busy = false;
    this.unsubscribe?.();
    this.unsubscribe = null;
  }
  sync() {
    if (!this.mounted) return;
    const ids = this.config?.entry_ids ?? [];
    const entry = ids.includes(this.entry) ? this.entry : ids[0];
    const user = this.ha?.user;
    const conn = user?.is_admin && entry ? this.ha.connection : null;
    if (this.ha?.connected === false) {
      this.detach();
      return this.render('Disconnected. Waiting for Home Assistant…');
    }
    if (conn && this.connection === conn && this.entry === entry && this.user === user.id
        && this.generation === this.config.generation) return;
    this.detach();
    if (!conn) return this.render('Administrator access and a loaded hub are required.');
    this.connection = conn;
    this.user = user.id;
    this.entry = entry;
    this.generation = this.config.generation;
    conn.addEventListener('disconnected', this.offline);
    conn.addEventListener('ready', this.ready);
    if (conn.connected === false) this.offline();
    else this.ready();
  }
  offline = () => {
    this.reset();
    this.render('Disconnected. Waiting for Home Assistant…');
  };
  ready = () => this.subscribe();
  message(op, fields = {}) {
    return {type:`tuya_ble_lock/${op}`, entry_id:this.entry, ...fields};
  }
  acceptSnapshot(data) {
    for (const [target, check] of this.availability) {
      const lock = data.locks.find(item => item.target === target);
      if (lock?.can_check_availability !== true || lock.monitor_generation !== check.generation)
        this.availability.delete(target);
    }
    this.data = data;
  }
  async subscribe(notice = '') {
    this.reset();
    const epoch = this.epoch;
    this.render('Loading lock manager…');
    try {
      const stop = await this.connection.subscribeMessage(data => {
        if (epoch !== this.epoch) return;
        if (data.invalidated) {
          this.reset();
          this.render('Session ended. Check administrator access and hub setup.', true);
          return;
        }
        if (data.revision < this.data?.revision) return;
        const previous = this.data;
        this.acceptSnapshot(data);
        // Routine telemetry must not interrupt typing. Registration changes must.
        if (previous && this.page === 'Members' && previous.revision === data.revision &&
            previous.editable === data.editable && targets(previous) === targets(data)) return;
        if (previous) this.renderContent();
        else this.render(notice);
        notice = '';
      }, this.message('subscribe'), false);
      const release = async () => {
        try { await stop(); } catch { /* The server may already have retired it. */ }
      };
      if (epoch === this.epoch) this.unsubscribe = release;
      else release();
    } catch {
      if (epoch !== this.epoch) return;
      this.reset();
      this.render('Hub unavailable. Check administrator access and hub setup.', true);
    }
  }
  async send(view, op, fields, confirmation) {
    const current = () => view === this.view && this.ha.connected !== false && this.connection?.connected !== false &&
      this.ha.user.is_admin && canSubmit({connected:!!this.connection, busy:this.busy,
        editable:op === 'refresh' || op === 'availability' || this.data.editable, revision:this.data.revision, formRevision:view.revision});
    if (!current() || (confirmation && !window.confirm(confirmation)) || !current()) return;
    const epoch = this.epoch;
    const before = this.data;
    const check = op === 'availability' ? {generation:fields.monitor_generation} : null;
    if (check) this.availability.set(fields.target, check);
    this.busy = true;
    this.render('Working…');
    try {
      if (op === 'command') {
        const {token} = await this.ha.callWS(this.message('confirm', fields));
        if (epoch !== this.epoch) return;
        if (!token || before !== this.data || this.page !== 'Locks' || !this.ha.user.is_admin ||
            this.ha.connected === false || this.connection.connected === false) throw Error();
        fields = {...fields, token};
      }
      const result = await this.ha.callWS(this.message(op, fields));
      if (epoch !== this.epoch) return;
      if (op === 'availability') {
        this.busy = false;
        if (this.availability.get(fields.target) !== check || !this.ha.user.is_admin || this.ha.connected === false ||
            this.connection.connected === false) return this.render('Check discarded. Review the latest data.');
        check.text = availabilityText(result);
        return this.render();
      }
      // Directory revisions do not advance for telemetry or registration updates.
      if (result.revision > this.data.revision ||
          (this.data === before && result.revision === before.revision)) this.acceptSnapshot(result);
      this.busy = false;
      this.render(op === 'command' ? commandText(fields.action, result) :
        op === 'edit' ? 'Directory saved.' : 'Refresh requested. Check the receipt time.');
    } catch {
      if (epoch === this.epoch) this.subscribe('Request could not be confirmed. Review the latest data before trying again.');
    }
  }
  render(message = '', retry = false) {
    const data = this.data;
    const header = el('header');
    const menu = this.menu = el('ha-menu-button');
    menu.hass = this.ha;
    menu.narrow = this.compact;
    header.append(menu, el('h1', 'Lock manager'));
    const main = el('main');
    const status = el('div', message);
    status.setAttribute('role', 'status');
    main.append(status);
    if (retry) main.append(button('Retry', this.ready));
    this.shadowRoot.replaceChildren(el('style', styles), header, main);
    if (!data) return;
    if (this.config.entry_ids.length > 1) {
      const hubs = el('select');
      hubs.setAttribute('aria-label', 'Hub');
      for (const id of this.config.entry_ids) {
        const option = el('option', `Hub · ${id}`);
        option.value = id;
        hubs.append(option);
      }
      hubs.value = this.entry;
      hubs.onchange = () => { this.detach(); this.entry = hubs.value; this.sync(); };
      main.append(hubs);
    }
    const nav = el('nav');
    nav.setAttribute('aria-label', 'Lock management');
    const heading = el('h2', this.page);
    heading.tabIndex = -1;
    this.heading = heading;
    for (const page of pages) {
      const b = button(page, () => { this.page = page; this.render(); this.heading.focus(); });
      if (page === this.page) b.setAttribute('aria-current', 'page');
      nav.append(b);
    }
    this.content = el('div');
    main.append(nav, heading, this.content);
    this.renderContent();
  }
  renderContent() {
    // Keep navigation, the menu, hub selector and heading mounted on updates.
    // Track focus inside the changing content by operation and full target ID.
    const active = this.shadowRoot.activeElement;
    const focused = this.controls && [...this.controls].find(([, node]) => node === active)?.[0];
    const controls = this.controls = new Map();
    const data = this.data;
    const view = this.view = {revision:data.revision};
    const section = el('section');
    if (!data.editable) section.append(el('p', 'Directory unavailable. Editing is disabled.', 'notice'));
    if (this.page === 'Members') {
      members(section, data, data.editable && !this.busy && ((change, warning) =>
        this.send(view, 'edit', {revision:view.revision, change}, warning)));
    } else locks(section, this.page, data, !this.busy && (target => this.send(view, 'refresh', {target})), controls,
      !this.busy && data.editable && ((lock, action, label) => this.send(view, 'command',
        {target:lock.target, action, revision:view.revision}, action === 'unlock' && `${label} ${lockLabel(data, lock)}?`)),
      !this.busy && (({target, monitor_generation}) => this.send(view, 'availability', {target, monitor_generation})), this.availability);
    this.content.replaceChildren(section);
    if (focused) {
      const next = controls.get(focused);
      (next && !next.disabled ? next : this.heading).focus({preventScroll:true});
    }
  }
}

function targets(data) {
  return JSON.stringify(data.locks.map(({target, name}) => [target, name]));
}

if (globalThis.customElements && !customElements.get?.('tuya-ble-lock-manager')) {
  customElements.define('tuya-ble-lock-manager', Manager);
}
