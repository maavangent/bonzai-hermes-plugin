// SDK boundary only; hooks and rendering use the installed real React.
import React, { useEffect, useSyncExternalStore } from 'react';
export const calls = [], notices = [], buttons = new Map(), queries = new Map();
let state, listeners = new Set(), events = new Set();
let liveIntervals = 0;
export const intervalCount = () => liveIntervals;
const localAtoms = [];
const storageData = new Map();
export const storage = {
  get: (key, fallback) => storageData.get(key) ?? fallback,
  set: (key, value) => storageData.set(key, structuredClone(value)),
  remove: key => storageData.delete(key),
};
export const clearLocalAtoms = () => { for (const a of localAtoms) a.set({}); };
const changed = () => { for (const fn of listeners) fn(); };
export function reset() {
  state = {
    focused: 'chat-1',
    storedId: 'stored-chat-1',
    owner: { connectionId: 'local', profile: 'default' },
    connectionId: 'local',
    profile: 'default',
    epoch: 1,
    routes: [{ connectionId: 'local', mode: 'local', profile: 'default', targetProfile: 'default' }],
    rpcResult: { key: 'model', value: 'landal' },
    info: { model: 'gemini-3.7-flash', provider: 'bonzai', running: false },
    credentials: [
      { slug: 'io', label: 'iO (Personal)', kind: 'default', masked: 'sk-io0...1234', configured: true, removable: false, renameable: false },
      { slug: 'landal', label: 'Landal', kind: 'client', masked: 'sk-lan...9999', configured: true, removable: true, renameable: true },
    ],
    sessions: {},
    lineage: {},
    lineageRoots: {},
    switchDelay: 0,
    saveDelay: 0,
    sessionSaveError: null,
    backendVersion: '3.1.2',
    missingRoutes: [],
  };
  storageData.clear(); calls.length = 0; notices.length = 0; buttons.clear(); queries.clear();
  for (const a of localAtoms) a.set({});
  changed();
}
reset();
export const setFocused = (id, storedId = id ? `stored-${id}` : null) => { state.focused = id; state.storedId = storedId; changed(); };
export const setOwner = owner => { state.owner = owner; changed(); };
export const setProfile = profile => { state.profile = profile; changed(); };
export const bumpEpoch = () => { state.epoch += 1; changed(); };
export const gatewayActivationEpoch = () => state.epoch;
export const useGatewayActivationEpoch = () => useSyncExternalStore(fn => { listeners.add(fn); return () => listeners.delete(fn); }, () => state.epoch);
export const setRoutes = routes => { state.routes = routes; };
export const setBusy = value => { state.busy = value; changed(); };
export const setInfo = info => { state.info = info; };
export const setCredentials = credentials => { state.credentials = credentials; };
export const setCredentialsModel = model => { for (const entry of state.credentials) entry.model = model; };
export const setSessions = sessions => { state.sessions = sessions; };
export const setLineage = lineage => { state.lineage = lineage; };
export const setLineageRoots = roots => { state.lineageRoots = roots; };
export const setSwitchDelay = ms => { state.switchDelay = ms; };
export const setSaveDelay = ms => { state.saveDelay = ms; };
export const failRpc = message => { state.rpcError = message; };
export const failSessionSave = message => { state.sessionSaveError = message; };
export const rpcResult = result => { state.rpcResult = result; };
export const failDelete = message => { state.deleteError = message; };
// Simulate a backend that loaded an older Key Manager: unknown paths get Hermes' bare 404.
export const setBackendVersion = version => { state.backendVersion = version; };
export const missingRoutes = (...suffixes) => { state.missingRoutes = suffixes; };
export const emit = event => { for (const entry of events) { if (!entry.type || entry.type === event.type) entry.fn(event); } };
export const eventCount = () => events.size;
const readableAtom = read => ({ get: read, subscribe: fn => { listeners.add(fn); return () => listeners.delete(fn); } });
export const host = {
  state: {
    busy: readableAtom(() => Boolean(state.busy)),
    activeSessionId: readableAtom(() => state.focused),
    focusedSessionId: readableAtom(() => state.focused),
    focusedStoredSessionId: readableAtom(() => state.storedId),
    focusedSessionOwner: readableAtom(() => state.owner),
    connectionId: readableAtom(() => state.connectionId),
    profile: readableAtom(() => state.profile),
  },
  notify: notice => notices.push(notice),
  restartGateway: async () => { calls.push({ via: 'restart-gateway' }); return true; },
  navigate: path => calls.push({ via: 'navigate', path }),
  profileRoutes: async () => { calls.push({ via: 'routes' }); return state.routes; },
  requestProfile: async (route, method, params) => {
    calls.push({ via: 'profile-rpc', route, method, params });
    if (method === 'session.info') return structuredClone(state.info);
    if (method === 'config.set' && params.key === 'model') throw new Error('use_session_mutation_model');
    if (state.switchDelay) await new Promise(r => setTimeout(r, state.switchDelay));
    if (state.rpcError) throw new Error(state.rpcError);
    if (params.confirm === 'confirmation-token') return { ok: true };
    return state.rpcResult;
  },
  onEvent: (type, fn) => {
    const entry = { type, fn };
    events.add(entry);
    return () => events.delete(entry);
  },
};
export async function rest(path, options = {}) {
  const method = options.method ?? 'GET';
  calls.push({ via: 'rest', path, method, body: options.body ?? null });
  if (state.missingRoutes.some(suffix => path.endsWith(suffix))) throw new Error('404: {"detail":"Not Found"}');
  if (path === '/version') {
    if (!state.backendVersion) throw new Error('404: {"detail":"Not Found"}');
    return { version: state.backendVersion };
  }
  if (path === '/credentials' && method === 'GET') return { credentials: structuredClone(state.credentials) };
  if (path === '/lineage' && method === 'POST') {
    return { roots: Object.fromEntries(options.body.ids.map(id => [id, state.lineageRoots[id] ?? state.lineage[id] ?? id])) };
  }
  if (path === '/sessions') return { sessions: structuredClone(state.sessions), lineage: structuredClone(state.lineage) };
  if (path === '/credentials' && method === 'POST') {
    if (state.saveDelay) await new Promise(r => setTimeout(r, state.saveDelay));
    const credential = { slug: 'new-client', label: options.body.label, kind: 'client', masked: 'sk-new...4321', configured: true, removable: true, renameable: true };
    state.credentials.push(credential);
    return { credential };
  }
  if (path.endsWith('/route') && method === 'POST') {
    const slug = path.split('/')[2];
    return { payload: { model: options.body.model || 'gemini-3.7-flash', provider: slug === 'io' ? 'bonzai' : `custom:bonzai-key-${slug}` } };
  }
  if (path.startsWith('/sessions/') && method === 'POST') {
    if (state.sessionSaveError) throw new Error(state.sessionSaveError);
    state.sessions[path.split('/')[2]] = options.body.slug;
    return { slug: options.body.slug };
  }
  if (path === '/credentials/test-stored') return { ok: true, status: 200 };
  if (path.endsWith('/promote') && method === 'POST') {
    // Mirrors the backend: entry becomes the personal key, old personal key kept as a dated backup.
    const slug = path.split('/')[2];
    const promoted = state.credentials.find(c => c.slug === slug);
    const personal = state.credentials.find(c => c.slug === 'io');
    state.credentials = state.credentials.filter(c => c.slug !== slug);
    state.credentials.push({ slug: 'io-previous-261207', label: 'iO (previous 261207)', kind: 'client', masked: personal.masked, configured: true, removable: true, renameable: true });
    personal.masked = promoted.masked;
    return { personal: { label: 'iO (Personal)', masked: promoted.masked }, previous: { slug: 'io-previous-261207', label: 'iO (previous 261207)' } };
  }
  if (method === 'DELETE' && state.deleteError) throw new Error(state.deleteError);
  if (method === 'PATCH') {
    const credential = state.credentials.find(e => path.endsWith('/' + e.slug));
    credential.label = options.body.label;
    return { credential };
  }
  return {};
}
export function atom(initial) {
  let value = initial;
  const subscribers = new Set();
  const a = {
    get: () => value,
    set: next => { value = next; for (const fn of subscribers) fn(); },
    subscribe: fn => { subscribers.add(fn); return () => subscribers.delete(fn); },
  };
  localAtoms.push(a);
  return a;
}
export const useValue = a => useSyncExternalStore(a.subscribe, a.get, a.get);
export const useQueryClient = () => ({
  setQueryData: (key, data) => {
    const q = queries.get(JSON.stringify(key));
    if (q) {
      q.value = { data, isLoading: false, isSuccess: true, isError: false };
      for (const fn of q.listeners) fn();
    }
  },
  invalidateQueries: async ({ queryKey }) => {
    for (const query of queries.values()) {
      if (query.key.slice(0, queryKey.length).every((v, i) => v === queryKey[i])) await query.fetch();
    }
  },
});
export function useQuery(options) {
  const key = JSON.stringify(options.queryKey);
  let query = queries.get(key);
  if (!query) {
    query = { key: options.queryKey, listeners: new Set(), value: { data: undefined, isLoading: true, isSuccess: false, isError: false } };
    query.fetch = async () => {
      try { query.value = { data: await options.queryFn(), isLoading: false, isSuccess: true, isError: false }; }
      catch (error) { query.value = { error, isLoading: false, isSuccess: false, isError: true }; }
      for (const fn of query.listeners) fn();
    };
    queries.set(key, query);
  }
  const value = useSyncExternalStore(fn => { query.listeners.add(fn); return () => query.listeners.delete(fn); }, () => query.value);
  useEffect(() => {
    if (options.enabled !== false) {
      query.fetch();
      if (options.refetchInterval) {
        const t = setInterval(query.fetch, options.refetchInterval);
        liveIntervals += 1;
        return () => { clearInterval(t); liveIntervals -= 1; };
      }
    }
  }, [key, options.enabled]);
  return { ...value, refetch: query.fetch };
}
const VALID_BADGE_VARIANTS = new Set(['default', 'muted', 'success', 'warn', 'destructive', 'outline', 'solid']);
export function Badge({ children, variant = 'default', ...props }) {
  if (!VALID_BADGE_VARIANTS.has(variant)) throw new Error(`Invalid Badge variant: ${variant}`);
  return React.createElement('span', { 'data-badge-variant': variant, ...props }, children);
}
const component = tag => function Component({ children, ...props }) { return React.createElement(tag, props, children); };
export const ScrollArea = component('div'), Separator = component('hr');
export function Popover({ children }) { return React.createElement('div', { 'data-slot': 'popover' }, children); }
export function PopoverTrigger({ children }) { return React.createElement(React.Fragment, null, children); }
export function PopoverContent({ children }) { return React.createElement('div', { 'data-slot': 'popover-content' }, children); }
export function Button({ children, variant, size, ...props }) { buttons.set(props['aria-label'] ?? children, props); return React.createElement('button', props, children); }
export function Input(props) { return React.createElement('input', props); }
export function StatusDot({ tone }) { return React.createElement('span', { 'data-tone': tone }); }
export function GlyphSpinner() { return React.createElement('span', null, 'Loading…'); }
export function EmptyState({ title, description }) { return React.createElement('div', null, title, description); }
export const ErrorState = EmptyState;
export function ConfirmDialog({ open, onConfirm, onClose, title, description, confirmLabel }) {
  return open ? React.createElement('div', { role: 'dialog' }, title, description, React.createElement('button', { onClick: onConfirm }, confirmLabel), React.createElement('button', { onClick: onClose }, 'Cancel')) : null;
}
// Radix Checkbox: a role=checkbox button toggling onCheckedChange.
export function Checkbox({ checked, onCheckedChange, ...props }) {
  return React.createElement('button', { type: 'button', role: 'checkbox', 'aria-checked': Boolean(checked), ...props, onClick: () => onCheckedChange?.(!checked) });
}
export function PanelPill({ children, tone = 'muted' }) { return React.createElement('span', { 'data-pill-tone': tone }, children); }
export function PanelSectionLabel({ children }) { return React.createElement('div', { 'data-section-label': 'true' }, children); }
export function RowButton({ type = 'button', ...props }) { buttons.set(props['aria-label'] ?? props.children, props); return React.createElement('button', { type, 'data-slot': 'row-button', ...props }); }
// Kebab + its items, like Hermes' PanelRowMenu (ActionsMenu). Items render as menuitem buttons named by label.
export function PanelRowMenu({ items, label = 'Actions' }) {
  if (!items?.length) return null;
  return React.createElement('div', { 'data-row-menu': label },
    React.createElement('button', { type: 'button', 'aria-label': label, 'aria-haspopup': 'menu' }, '⋮'),
    React.createElement('div', { role: 'menu', 'aria-label': label },
      ...items.map(item => { const el = React.createElement('button', {
        key: item.label, type: 'button', role: 'menuitem', disabled: item.disabled,
        'data-tone': item.tone ?? 'default', 'data-icon': item.icon ?? '',
        'aria-label': `${item.label.split(' ')[0]} ${label.replace(/^Actions for /, '')}`,
        onClick: () => { if (!item.disabled) item.onSelect(); },
      }, item.label); buttons.set(`${item.label.split(' ')[0]} ${label.replace(/^Actions for /, '')}`, { disabled: item.disabled, onClick: () => item.onSelect() }); return el; })));
}
export const icons = { Plus: props => React.createElement('svg', props) };
export const PALETTE_AREA = 'palette';
export const COMPOSER_AREAS = {
  top: 'composer.top',
  bottom: 'composer.bottom',
  underside: 'composer.underside',
  leading: 'composer.leading',
  actions: 'composer.actions',
};
export const SESSION_ROW_AREAS = { leading: 'sessionRow.leading', trailing: 'sessionRow.trailing' };
export const pluginSettingsHref = plugin => `/settings?tab=plugins&plugin=${encodeURIComponent(plugin)}`;
export const ctx = { storage, rest, registerMany: () => {}, onEvent: host.onEvent };
