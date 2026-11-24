// Measure background request volume of the Desktop companion.
// Mounts the always-visible status chip (and optionally the open manager),
// captures every setInterval the plugin schedules, fires each tick once and
// counts the host/REST calls it makes. Output: calls per hour while visible.
//   node tests/js/measure_polling.mjs key-manager/desktop/plugin.js
import { register, createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';
import { homedir } from 'node:os';
const source = process.env.HERMES_SDK_SOURCE ?? `${homedir()}/.hermes/hermes-agent`;
const localRequire = createRequire(new URL('package.json', import.meta.url));
let require = localRequire;
try { for (const d of ['react', 'react-dom/client', 'jsdom']) localRequire.resolve(d); }
catch { require = createRequire(`${source}/apps/desktop/package.json`); }
const map = Object.fromEntries(['react', 'react/jsx-runtime', 'react-dom/client', 'jsdom'].map(p => [p, pathToFileURL(require.resolve(p)).href]));
map['@hermes/plugin-sdk'] = new URL('sdk-stub.mjs', import.meta.url).href;
register('data:text/javascript,' + encodeURIComponent(`const map=${JSON.stringify(map)};export async function resolve(s,c,next){if(map[s])return {url:map[s],shortCircuit:true};return next(s,c);}`));
const { JSDOM } = await import('jsdom');
const dom = new JSDOM('<div id="root"></div>', { url: 'http://localhost' });
globalThis.window = dom.window; globalThis.document = dom.window.document; globalThis.IS_REACT_ACT_ENVIRONMENT = true;

const timers = [];
const realSetInterval = globalThis.setInterval;
globalThis.setInterval = (fn, ms, ...rest) => { const t = { fn, ms, live: true }; timers.push(t); const h = realSetInterval(() => {}, 1 << 30); t.handle = h; return h; };
const realClear = globalThis.clearInterval;
globalThis.clearInterval = h => { for (const t of timers) if (t.handle === h) t.live = false; realClear(h); };

const { act } = await import('react');
const { createRoot } = await import('react-dom/client');
const sdk = await import('./sdk-stub.mjs');
const plugin = (await import(pathToFileURL(process.argv[2]).href)).default;
const registered = [];
plugin.register({ ...sdk.ctx, storage: sdk.storage, rest: sdk.rest, registerMany: items => registered.push(...items), registerSettingsPage: () => {} });
const tick = () => act(async () => { await new Promise(r => setTimeout(r, 15)); });

async function measure(label, elements) {
  sdk.reset(); timers.length = 0;
  const root = createRoot(document.getElementById('root'));
  await act(async () => root.render(elements()));
  await tick();
  const live = timers.filter(t => t.live);
  let perHour = 0; const detail = [];
  for (const t of live) {
    sdk.calls.length = 0;
    await act(async () => { await t.fn(); });
    await tick();
    const n = sdk.calls.length;
    const rate = n * 3_600_000 / t.ms;
    perHour += rate;
    detail.push({ every_ms: t.ms, calls_per_tick: n, per_hour: Math.round(rate) });
  }
  await act(async () => root.unmount());
  return { label, timers: live.length, calls_per_hour: Math.round(perHour), detail };
}

const React = await import('react');
const { jsx, Fragment } = await import('react/jsx-runtime');
const status = registered.find(i => i.id === 'status');
const manager = registered.find(i => i.id === 'manager');
const results = [
  await measure('status chip only', () => status.data.label),
  await measure('chip + open manager', () => jsx(Fragment, { children: [status.data.label, manager.render()] })),
];
process.stdout.write(JSON.stringify(results, null, 2) + '\n');
process.exit(0);
