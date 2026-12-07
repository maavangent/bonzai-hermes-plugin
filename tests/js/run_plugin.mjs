// Real React + ReactDOM stateful browser rendering; mock SDK boundary only.
import { register, createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';
import { homedir } from 'node:os';
import { readFileSync } from 'node:fs';
const source = process.env.HERMES_SDK_SOURCE ?? `${homedir()}/.hermes/hermes-agent`;
const localRequire = createRequire(new URL('package.json', import.meta.url));
let require = localRequire;
try { for (const dependency of ['react', 'react-dom/client', 'jsdom']) localRequire.resolve(dependency); }
catch { require = createRequire(`${source}/apps/desktop/package.json`); }
const map = Object.fromEntries(['react', 'react/jsx-runtime', 'react-dom/client', 'jsdom'].map(p => [p, pathToFileURL(require.resolve(p)).href]));
map['@hermes/plugin-sdk'] = new URL('sdk-stub.mjs', import.meta.url).href;
register('data:text/javascript,' + encodeURIComponent(`const map=${JSON.stringify(map)};export async function resolve(s,c,next){if(map[s])return {url:map[s],shortCircuit:true};return next(s,c);}`));
const { JSDOM } = await import('jsdom');
const dom = new JSDOM('<div id="root"></div>', { url: 'http://localhost' });
globalThis.window = dom.window; globalThis.document = dom.window.document; globalThis.IS_REACT_ACT_ENVIRONMENT = true;
const { act } = await import('react');
const { createRoot } = await import('react-dom/client');
const sdk = await import('./sdk-stub.mjs');
const plugin = (await import(pathToFileURL(process.argv[2]).href)).default;
const sdkSource = readFileSync(`${source}/apps/desktop/src/sdk/index.ts`, 'utf8');
const contextSource = readFileSync(`${source}/apps/desktop/src/contrib/plugin.ts`, 'utf8');
if (!sdkSource.includes('busy: readonlyAtom<boolean>($focusedBusy)')) throw new Error('Focused busy SDK contract missing');
for (const method of ['focusedSessionId', 'focusedStoredSessionId', 'focusedSessionOwner', 'connectionId', 'profileRoutes', 'requestProfile', 'navigate', 'gatewayActivationEpoch', 'useGatewayActivationEpoch', 'COMPOSER_AREAS', 'SESSION_ROW_AREAS', 'Popover']) {
  if (!sdkSource.includes(method)) throw new Error(`SDK contract missing ${method}`);
}
for (const method of ['onEvent', 'registerSettingsPage', 'registerMany', 'rest']) {
  if (!contextSource.includes(method)) throw new Error(`SDK context missing ${method}`);
}
const registered = [];
let settings;
const ctx = { ...sdk.ctx, registerMany: items => registered.push(...items), registerSettingsPage: page => { settings = page; } };
plugin.register(ctx);
let root;
const tick = async () => { await act(async () => { await new Promise(r => setTimeout(r, 12)); }); };
const renderEl = async el => { root = createRoot(document.getElementById('root')); await act(async () => root.render(el)); await tick(); };
const render = async () => renderEl(settings.render());
const unmount = async () => { if (root) await act(async () => root.unmount()); root = null; };
const text = () => document.body.textContent;
// An open dialog is modal: its buttons win over same-named row/menu buttons behind it.
const button = label => {
  const match = b => b.textContent === label || b.getAttribute('aria-label') === label;
  return [...document.querySelectorAll('[role="dialog"] button')].find(match) ?? [...document.querySelectorAll('button')].find(match);
};
const click = async label => { const b = button(label); if (!b) throw new Error(`Missing button ${label}`); await act(async () => b.click()); await tick(); };
const type = async (selector, value) => {
  await act(async () => {
    const input = document.querySelector(selector);
    if (!input) throw new Error(`Missing ${selector}`);
    Object.getOwnPropertyDescriptor(dom.window.HTMLInputElement.prototype, 'value').set.call(input, value);
    input.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
    input.dispatchEvent(new dom.window.Event('change', { bubbles: true }));
  });
};
const formData = async () => {
  await click('Add project key');
  await type('input:not([type="password"])', 'New Project');
  await type('input[type="password"]', 'synthetic-test-value');
};
// The add form is a div (not a <form>) so it can never submit the composer; save = Save button / Enter.
const saveButton = () => [...document.querySelectorAll('button')].find(b => /^Save( & Use)?$/.test(b.textContent));
const pressEnter = (el) => el.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
const scenarios = [];
async function scenario(name, setup = () => {}, action = async () => {}, view = () => settings.render()) {
  await unmount(); sdk.reset();
  await act(async () => setup());
  await renderEl(view());
  sdk.calls.length = 0;
  await action();
  scenarios.push({
    name,
    calls: structuredClone(sdk.calls),
    notices: structuredClone(sdk.notices),
    text: text(),
    inputs: [...document.querySelectorAll('input')].map(i => ({ value: i.value, label: i.getAttribute('aria-label'), type: i.type })),
    disabled: [...document.querySelectorAll('button')].filter(b => b.disabled).map(b => b.textContent),
    events: sdk.eventCount(),
    storage: sdk.storage.get('unverified-pending-switches', {}),
  });
}

const { Fragment } = await import('react');
const { jsx } = await import('react/jsx-runtime');
await scenario('accepted', () => {}, () => click('Use Landal'));
await scenario('preserve-model', () => sdk.setInfo({ model: 'gpt-6.1-sol', provider: 'bonzai' }), () => click('Use Landal'));
await scenario('named-client-status', () => {
  sdk.setInfo({ model: 'gpt-6.1-sol', provider: 'custom:bonzai-key-landal', credential_hint: 'sk-l...9999' });
  sdk.setSessions({ 'stored-chat-1': 'landal' });
});
await scenario('drift-detected', () => {
  sdk.setInfo({ model: 'gpt-6.1-sol', provider: 'bonzai' });
  sdk.setSessions({ 'stored-chat-1': 'landal' });
});
await scenario('drift-rebind', () => {
  sdk.setInfo({ model: 'gpt-6.1-sol', provider: 'bonzai' });
  sdk.setSessions({ 'stored-chat-1': 'landal' });
}, () => click('Switch back to Landal'));
await scenario('hint-mismatch', () => {
  sdk.setInfo({ model: 'gpt-6.1-sol', provider: 'custom:bonzai-key-landal', credential_hint: 'sk-x...0000' });
  sdk.setSessions({ 'stored-chat-1': 'landal' });
});
await scenario('default-hint-override', () => {
  sdk.setInfo({ model: 'gpt-6.1-sol', provider: 'bonzai', credential_hint: 'sk-x...0000' });
  sdk.setSessions({ 'stored-chat-1': 'io' });
});
await scenario('compressed-lineage-drift', () => {
  sdk.setFocused('chat-1', 'stored-tip-2');
  sdk.setInfo({ model: 'gpt-6.1-sol', provider: 'bonzai', stored_session_id: 'stored-tip-2' });
  sdk.setSessions({ 'stored-root-1': 'landal' });
  sdk.setLineage({ 'stored-tip-2': 'stored-root-1' });
});
await scenario('partial-switch-failure', () => sdk.failSessionSave('disk full'), () => click('Use Landal'));
await scenario('gateway-ready-event', () => {}, async () => {
  await act(async () => sdk.emit({ type: 'gateway.ready', payload: {} }));
  await tick();
});
await scenario('key-model-hidden', () => sdk.setCredentialsModel('legacy-model'));
await scenario('no-current-model', () => sdk.setInfo({ provider: 'bonzai' }), () => click('Use Landal'));
await scenario('default-active', () => sdk.setSessions({ 'stored-chat-1': 'io' }));
await scenario('confirm-required', () => sdk.rpcResult({ confirm_required: true, confirm: 'confirmation-token', confirm_message: 'Large context input cost' }), () => click('Use Landal'));
await scenario('confirm-switch', () => sdk.rpcResult({ confirm_required: true, confirm: 'confirmation-token', confirm_message: 'Large context input cost' }), async () => { await click('Use Landal'); if (button('Switch')) await click('Switch'); });
await scenario('confirm-cancel', () => sdk.rpcResult({ confirm_required: true, confirm: 'confirmation-token', confirm_message: 'Large context input cost' }), async () => { await click('Use Landal'); if (button('Cancel')) await click('Cancel'); });
await scenario('confirm-focus-race', () => sdk.rpcResult({ confirm_required: true, confirm: 'confirmation-token', confirm_message: 'Large context input cost' }), async () => {
  await click('Use Landal');
  const confirm = sdk.buttons.get('Switch');
  await act(async () => sdk.setFocused('chat-2'));
  if (confirm) await act(async () => confirm.onClick());
});
await scenario('rejected', () => sdk.failRpc('Unknown model alias'), () => click('Use Landal'));
await scenario('deferred', () => sdk.rpcResult({ key: 'model', value: 'landal', deferred: true }), () => click('Use Landal'));
await scenario('foreign-owner', () => sdk.setOwner({ connectionId: 'remote', profile: 'work' }), async () => {
  const props = sdk.buttons.get('Use Landal') ?? sdk.buttons.get('Use');
  if (props?.onClick) await act(async () => props.onClick());
  const add = sdk.buttons.get('Add project key');
  if (add?.onClick) await act(async () => add.onClick());
});
await scenario('save-focus-race', () => sdk.setSaveDelay(25), async () => {
  await formData();
  await act(async () => {
    saveButton().click();
    await new Promise(r => setTimeout(r, 5));
    sdk.setFocused('chat-2');
    await new Promise(r => setTimeout(r, 40));
  });
  await tick();
});
await scenario('profile-secret-clear', () => {}, async () => {
  await formData();
  await act(async () => { sdk.setProfile('work'); sdk.setOwner({ connectionId: 'local', profile: 'work' }); });
  await tick();
  await click('Add project key');
});
await scenario('rename', () => {}, async () => { await click('Rename Landal'); await type('input', 'Landal Updated'); await click('Save name'); });
await scenario('test-stored', () => {}, () => click('Test Landal'));
await scenario('delete-blocked', () => sdk.failDelete('This key is selected by a chat (409)'), async () => { await click('Remove Landal'); await click('Remove'); });
await scenario('late-foreign-actions', () => {}, async () => {
  await click('Rename Landal'); await type('input', 'Changed');
  const rename = sdk.buttons.get('Save name'); const test = sdk.buttons.get('Test Landal');
  await act(async () => sdk.setOwner({ connectionId: 'remote', profile: 'work' }));
  await act(async () => { await rename.onClick(); await test.onClick(); });
});
await scenario('retained-profile-save', () => {}, async () => {
  await formData();
  const save = sdk.buttons.get(saveButton().textContent);
  await act(async () => { sdk.setProfile('work'); sdk.setOwner({ connectionId: 'local', profile: 'work' }); await save.onClick({}); });
});
await scenario('retained-profile-use', () => {}, async () => {
  sdk.setRoutes([{ connectionId: 'local', mode: 'local', profile: 'work', targetProfile: 'work' }]);
  const use = sdk.buttons.get('Use Landal');
  await act(async () => { sdk.setProfile('work'); sdk.setOwner({ connectionId: 'local', profile: 'work' }); });
  await act(async () => use.onClick());
});
await scenario('profile-route-race', () => {}, async () => {
  await act(async () => { const pending = sdk.buttons.get('Use Landal').onClick(); sdk.setProfile('work'); await pending; });
});
await scenario('route-race', () => {}, async () => {
  await act(async () => { const pending = sdk.buttons.get('Use Landal').onClick(); sdk.setFocused('chat-2'); await pending; });
});
await scenario('epoch-race', () => sdk.setSwitchDelay(20), async () => {
  await act(async () => {
    const pending = sdk.buttons.get('Use Landal').onClick();
    await new Promise(r => setTimeout(r, 3));
    sdk.bumpEpoch();
    await pending;
  });
});
await scenario('rpc-race', () => sdk.setSwitchDelay(20), async () => {
  await act(async () => {
    const pending = sdk.buttons.get('Use Landal').onClick();
    await new Promise(r => setTimeout(r, 3));
    sdk.setFocused('chat-2');
    await pending;
  });
});
await scenario('foreign-event', () => {}, async () => {
  await act(async () => sdk.emit({ type: 'session.info', session_id: 'chat-1', connectionId: 'remote', profile: 'default', payload: { model: 'gpt-4o', provider: 'openai' } }));
});
await scenario('plugin-changed-event', () => {}, async () => {
  await act(async () => sdk.emit({ type: 'plugin.bonzai-key-manager.changed', payload: { kind: 'credentials' } }));
  await tick();
});
await scenario('pending-remove', () => sdk.rpcResult({ key: 'model', value: 'landal', deferred: true }), async () => {
  await click('Use Landal');
  const remove = sdk.buttons.get('Remove Landal');
  await act(async () => remove.onClick());
  await click('Remove');
});
await scenario('busy-switch', () => sdk.setBusy(true), async () => { await act(async () => sdk.buttons.get('Use Landal').onClick()); });
await scenario('busy-save', () => {}, async () => {
  await formData();
  const save = sdk.buttons.get(saveButton().textContent);
  await act(async () => { sdk.setBusy(true); await save.onClick({}); });
});
await scenario('busy-route-race', () => {}, async () => {
  await act(async () => { const pending = sdk.buttons.get('Use Landal').onClick(); sdk.setBusy(true); await pending; });
});
await scenario('pending-clear', () => sdk.rpcResult({ deferred: true }), async () => {
  await click('Use Landal');
  sdk.rpcResult({ key: 'model', value: 'landal' });
  await click('Use Landal');
});
await scenario('pending-reload', () => sdk.rpcResult({ deferred: true }), async () => {
  await click('Use Landal'); await unmount(); sdk.clearLocalAtoms(); plugin.register(ctx); await render();
  await click('Remove Landal'); await click('Remove');
});
await scenario('pending-other-profile', () => sdk.rpcResult({ deferred: true }), async () => {
  await click('Use Landal');
  await act(async () => { sdk.setProfile('work'); sdk.setOwner({ connectionId: 'local', profile: 'work' }); });
  await click('Remove Landal'); await click('Remove');
});
await scenario('stored-query-mismatch', () => sdk.setInfo({ model: 'gpt-4o', provider: 'openai', stored_session_id: 'other-chat' }));
await scenario('stored-event-mismatch', () => {}, async () => {
  await act(async () => sdk.emit({ type: 'session.info', session_id: 'chat-1', connectionId: 'local', profile: 'default', payload: { model: 'gpt-4o', provider: 'openai', stored_session_id: 'other-chat' } }));
});
await scenario('palette', () => {}, () => registered.find(i => i.id === 'focus').data.run());
await scenario('inactive', () => { sdk.setInfo({ model: 'gpt-4o', provider: 'openai', running: false }); sdk.setSessions({ 'stored-chat-1': 'landal' }); });
await scenario('bare-custom', () => { sdk.setInfo({ model: 'gpt-6.1-sol', provider: 'custom' }); sdk.setSessions({ 'stored-chat-1': 'landal' }); });
await scenario('event-reconcile', () => {}, async () => {
  await act(async () => sdk.emit({ type: 'session.info', session_id: 'chat-1', connectionId: 'local', profile: 'default', payload: { model: 'gpt-4o', provider: 'openai', running: false } }));
  await tick();
});

await scenario('add-inside-composer-form', () => {}, async () => {
  await formData();
  await act(async () => { saveButton().click(); await new Promise(r => setTimeout(r, 20)); });
  await tick();
}, () => jsx('form', { 'data-composer': 'true', onSubmit: () => sdk.calls.push({ via: 'composer-submit' }), children: settings.render() }));
await scenario('enter-inside-composer-form', () => {}, async () => {
  await formData();
  await act(async () => { pressEnter(document.querySelector('input[type="password"]')); await new Promise(r => setTimeout(r, 20)); });
  await tick();
}, () => jsx('form', { 'data-composer': 'true', onSubmit: () => sdk.calls.push({ via: 'composer-submit' }), onKeyDown: () => sdk.calls.push({ via: 'composer-keydown' }), children: settings.render() }));
await scenario('compressed-tip-switch', () => {
  sdk.setFocused('chat-1', 'stored-root-1');
  sdk.setInfo({ model: 'gpt-6.1-sol', provider: 'bonzai', stored_session_id: 'stored-tip-2' });
  sdk.setLineage({ 'stored-tip-2': 'stored-root-1' });
  sdk.setSessions({ 'stored-root-1': 'io' });
}, () => click('Use Landal'));
await scenario('compressed-unbound-tip-switch', () => {
  sdk.setFocused('chat-1', 'stored-root-9');
  sdk.setInfo({ model: 'gpt-6.1-sol', provider: 'bonzai', stored_session_id: 'stored-tip-9' });
  sdk.setLineageRoots({ 'stored-tip-9': 'stored-root-9', 'stored-root-9': 'stored-root-9' });
}, () => click('Use Landal'));
await scenario('unrelated-stored-chat-rejected', () => {
  sdk.setInfo({ model: 'gpt-6.1-sol', provider: 'bonzai', stored_session_id: 'other-chat' });
}, () => click('Use Landal'));
await scenario('foreign-focus-keeps-badges', () => {
  sdk.setSessions({ 'stored-chat-1': 'landal' });
}, async () => {
  await act(async () => sdk.setOwner({ connectionId: 'remote', profile: 'work' }));
  await tick();
}, () => jsx(Fragment, { children: [
  jsx('div', { children: settings.render() }, 'm'),
  jsx('div', { 'data-slot': 'row-client', children: registered.find(i => i.id === 'session-key-badge').data.render({ sessionId: 'stored-chat-1' }) }, 'r'),
] }));

await scenario('menu-actions', () => {}, async () => {
  // Every row action lives in the kebab menu; the row itself is the choice.
  const menu = document.querySelector('[data-row-menu="Actions for Landal"]');
  if (!menu) throw new Error('Landal row has no actions menu');
  await click('Test Landal');
});
await scenario('menu-default-row', () => {});
await scenario('shared-key-warning', () => {
  sdk.setCredentials([
    { slug: 'io', label: 'iO (Personal)', kind: 'default', masked: 'sk-io0...1234', configured: true, removable: false, renameable: false },
    { slug: 'extra', label: 'Extra key TEST', kind: 'client', masked: 'sk-io0...1234', configured: true, removable: true, renameable: true, same_key_as: { slug: 'io', label: 'iO (Personal)' } },
  ]);
  sdk.setInfo({ model: 'gpt-6.1-sol', provider: 'custom:bonzai-key-extra' });
});
await scenario('row-click-switches', () => {}, async () => {
  const row = [...document.querySelectorAll('[data-slot="row-button"]')].find(b => b.getAttribute('aria-label') === 'Use Landal');
  if (!row) throw new Error('Landal row button missing');
  await act(async () => row.click()); await tick();
});
await scenario('promote-via-menu', () => {}, async () => {
  await click('Make Landal');
  await click('Make personal');
});
await scenario('add-as-personal', () => {}, async () => {
  await click('Add project key');
  await type('input[type="password"]', 'synthetic-test-value');
  await click('Replace current personal key');
  await click('Save as personal');
});
const composerKey = registered.find(i => i.id === 'composer-key');
const rowBadge = registered.find(i => i.id === 'session-key-badge');
await scenario('draft-chat', () => sdk.setFocused(null, null), () => click('Use Landal'));
await scenario('backend-without-version', () => { sdk.setBackendVersion(null); sdk.missingRoutes('/route'); }, () => click('Use Landal'));
await scenario('backend-old-version', () => sdk.setBackendVersion('3.1.1'));
await scenario('backend-restart-button', () => sdk.setBackendVersion('3.1.1'), () => click('Restart backend'));
await scenario('backend-current', () => {});
await scenario('session-row-badges', () => {
  sdk.setSessions({ 'stored-chat-1': 'landal', 'stored-chat-2': 'io' });
}, async () => {}, () => jsx(Fragment, {
  children: [
    jsx('div', { 'data-slot': 'cmp', children: composerKey.render() }, 'cmp'),
    jsx('div', { 'data-slot': 'row-client', children: rowBadge.data.render({ sessionId: 'stored-chat-1' }) }, 'r1'),
    jsx('div', { 'data-slot': 'row-default', children: rowBadge.data.render({ sessionId: 'stored-chat-2' }) }, 'r2'),
    jsx('div', { 'data-slot': 'row-unbound', children: rowBadge.data.render({ sessionId: 'stored-chat-3' }) }, 'r3'),
  ],
}));
const rowBadgeSnapshot = {
  client: document.querySelector('[data-slot="row-client"]')?.textContent ?? '',
  defaultRow: document.querySelector('[data-slot="row-default"]')?.textContent ?? '',
  unbound: document.querySelector('[data-slot="row-unbound"]')?.textContent ?? '',
};
await unmount();

const tileSnapshot = {};
await scenario('tile-composers', () => {
  sdk.setInfo({ model: 'gpt-6.1-sol', provider: 'custom:bonzai-key-landal' });
}, async () => {}, () => jsx(Fragment, { children: [
  jsx('div', { 'data-composer-target': 'main', 'data-slot': 'main-cmp', children: composerKey.render() }, 'main'),
  jsx('div', { 'data-composer-target': 'tile:stored-other', 'data-slot': 'tile-cmp', children: composerKey.render() }, 'tile'),
] }));
tileSnapshot.main = document.querySelector('[data-slot="main-cmp"]')?.textContent ?? '';
tileSnapshot.tile = document.querySelector('[data-slot="tile-cmp"]')?.textContent ?? '';
tileSnapshot.timers = sdk.intervalCount();
await unmount();
process.stdout.write(JSON.stringify({
  registered: registered.map(i => ({ id: i.id, area: i.area })),
  settings: Boolean(settings),
  rowBadgeSnapshot,
  tileSnapshot,
  scenarios,
  eventsAfterUnmount: sdk.eventCount(),
}));
