import {
  atom,
  Button,
  COMPOSER_AREAS,
  Checkbox,
  ConfirmDialog,
  EmptyState,
  ErrorState,
  gatewayActivationEpoch,
  GlyphSpinner,
  host,
  icons,
  Input,
  PALETTE_AREA,
  PanelPill,
  PanelRowMenu,
  PanelSectionLabel,
  pluginSettingsHref,
  Popover,
  PopoverContent,
  PopoverTrigger,
  RowButton,
  SESSION_ROW_AREAS,
  StatusDot,
  useGatewayActivationEpoch,
  useQuery,
  useQueryClient,
  useValue,
} from "@hermes/plugin-sdk";
import { useEffect, useMemo, useRef, useState } from "react";
import { jsx, jsxs } from "react/jsx-runtime";

const PLUGIN_ID = "bonzai-key-manager";
// The backend version this UI was built with. Hermes reloads this file from disk right after an
// install, but keeps the old backend router until the gateway restarts; a mismatch means "restart".
const BACKEND_VERSION = "3.1.2";
const VERSION_QUERY_KEY = [PLUGIN_ID, "backend-version"];
const OUTDATED_MESSAGE =
  "The Key Manager backend is out of date. Quit Hermes, run 'hermes gateway restart', then reopen Hermes.";
const IS_MAC = typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent || "");
const NEW_TAB_SHORTCUT = IS_MAC ? "⌘T" : "Ctrl+T";
const DRAFT_HINT =
  `This new chat has not started yet, so it has no key to switch. Open new chats with ${NEW_TAB_SHORTCUT} to pick a key `
  + "before your first message. Here, the first message uses the model picker's group (plain Bonzai = iO (Personal)).";
const PROVIDER = "bonzai";
const CLIENT_PROVIDER_PREFIX = "custom:bonzai-key-";
const DEFAULT_SLUG = "io";
const QUERY_KEY = [PLUGIN_ID, "credentials"];
const SESSIONS_QUERY_KEY = [PLUGIN_ID, "sessions"];
const INFO_QUERY_KEY = [PLUGIN_ID, "owner-info"];
const PENDING_STORAGE_KEY = "unverified-pending-switches";
const CHANGED_EVENT = `plugin.${PLUGIN_ID}.changed`;
// Gentle safety net for CLI/installer edits, reconnects, and isolated plugin hosts (~24 calls/hr).
const SAFETY_REFETCH_MS = 300_000;

const pendingSelections = atom({});
const sessionBadgeMap = atom({});
// tip -> lineage root from GET /sessions, so session.info for a compressed tip still
// reads as the selected chat (Hermes matches tip and root as one conversation too).
const sessionLineageAtom = atom({});

function sameStoredChat(infoStoredId, selectedStoredId, lineage = sessionLineageAtom.get()) {
  if (!infoStoredId || infoStoredId === selectedStoredId) return true;
  if (!selectedStoredId) return false;
  const root = (sid) => lineage?.[sid] ?? sid;
  return root(infoStoredId) === root(selectedStoredId);
}

// Unbound chats are absent from the lineage map; ask the backend only when the cheap check fails.
async function confirmSameStoredChat(ctx, infoStoredId, selectedStoredId, lineage) {
  if (sameStoredChat(infoStoredId, selectedStoredId, lineage)) return true;
  if (!selectedStoredId) return false;
  try {
    const roots = unwrap(await ctx.rest("/lineage", { method: "POST", body: { ids: [infoStoredId, selectedStoredId] } }))?.roots;
    return Boolean(roots && roots[infoStoredId] && roots[infoStoredId] === roots[selectedStoredId]);
  } catch {
    return false;
  }
}

function storePending(ctx, value) {
  // Labels and opaque slugs only; never persist secrets.
  ctx.storage?.set(PENDING_STORAGE_KEY, value);
  pendingSelections.set(value);
}

const currentEpoch = () => (typeof gatewayActivationEpoch === "function" ? gatewayActivationEpoch() : null);
const focusedBusy = () => host.state.busy?.get() !== false;
const waitForIdle = () => host.notify({ kind: "warning", message: "Wait until this chat is idle before switching keys." });

const getActiveSessionIdentity = () => ({
  runtimeId: host.state.focusedSessionId.get(),
  storedId: host.state.focusedStoredSessionId.get(),
  owner: host.state.focusedSessionOwner.get(),
});

const identityKey = (identity) =>
  JSON.stringify([identity.owner?.connectionId, identity.owner?.profile, identity.runtimeId, identity.storedId]);

const sameSessionIdentity = (left, right) =>
  left.runtimeId === right.runtimeId &&
  left.storedId === right.storedId &&
  left.owner?.connectionId === right.owner?.connectionId &&
  left.owner?.profile === right.owner?.profile;

const scopeMatches = (identity) => Boolean(
  identity.owner &&
  identity.owner.connectionId === host.state.connectionId.get() &&
  identity.owner.profile === host.state.profile.get()
);

function messageOf(error) {
  if (error instanceof Error && error.message) return error.message;
  if (typeof error === "string") return error;
  if (error && typeof error === "object") {
    const candidate = error.detail ?? error.error ?? error.message;
    if (typeof candidate === "string") return candidate;
    if (candidate && typeof candidate.message === "string") return candidate.message;
  }
  return "The request failed.";
}

function unwrap(value) {
  if (!value || typeof value !== "object") return value;
  if ("data" in value && value.data != null) return value.data;
  if ("result" in value && value.result != null) return value.result;
  return value;
}

function credentialsFrom(value) {
  const list = unwrap(value)?.credentials;
  return Array.isArray(list) ? list.filter((entry) => entry && typeof entry.slug === "string") : [];
}

function sessionMapFrom(value) {
  const sessions = unwrap(value)?.sessions;
  return sessions && typeof sessions === "object" ? sessions : {};
}

function sessionLineageFrom(value) {
  const lineage = unwrap(value)?.lineage;
  return lineage && typeof lineage === "object" ? lineage : {};
}

function hintFromMasked(masked) {
  if (typeof masked !== "string" || !masked.includes("...") || masked.length < 11) return null;
  return `${masked.slice(0, 4)}...${masked.slice(-4)}`;
}

// Hermes' plugin-route fallback answers an unknown path with a bare `{"detail":"Not Found"}`.
// Our own 404s always carry a specific detail, so a bare one means the loaded backend predates the route.
function isBareNotFound(error) {
  return /^404:\s*\{\s*"detail"\s*:\s*"Not Found"\s*\}\s*$/.test(messageOf(error).trim());
}

async function request(ctx, path, options) {
  try {
    return await ctx.rest(path, options);
  } catch (error) {
    if (isBareNotFound(error)) {
      const outdated = new Error(OUTDATED_MESSAGE);
      outdated.backendOutdated = true;
      throw outdated;
    }
    throw new Error(messageOf(error));
  }
}

export function resolveSessionKeyState({ ownerMatchesPluginScope, runtimeSessionId, info, entries, selectedSlug, pending, credentialsLoaded, backendOutdated = false }) {
  const labelFor = (slug) => entries.find((entry) => entry.slug === slug)?.label ?? slug;
  const missing = Boolean(selectedSlug && credentialsLoaded && !entries.some((entry) => entry.slug === selectedSlug));
  const selectedLabel = selectedSlug ? labelFor(selectedSlug) : null;

  const provider = typeof info?.provider === "string" ? info.provider.trim() : "";
  const hint = typeof info?.credential_hint === "string" && info.credential_hint && info.credential_hint !== "***"
    ? info.credential_hint
    : null;

  let liveSlug = null;
  let inactive = false;
  if (provider === PROVIDER) {
    liveSlug = DEFAULT_SLUG;
  } else if (provider.startsWith(CLIENT_PROVIDER_PREFIX)) {
    liveSlug = provider.slice(CLIENT_PROVIDER_PREFIX.length) || null;
  } else if (provider === "custom") {
    if (hint) {
      const matched = entries.filter((entry) => hintFromMasked(entry.masked) === hint);
      if (matched.length === 1) liveSlug = matched[0].slug;
    }
  } else if (provider) {
    inactive = true;
  }

  const activeEntry = liveSlug ? entries.find((entry) => entry.slug === liveSlug) : null;
  const expectedHint = activeEntry ? hintFromMasked(activeEntry.masked) : null;
  const hintMismatch = Boolean(hint && expectedHint && hint !== expectedHint);
  const hintMismatchIsDefault = hintMismatch && liveSlug === DEFAULT_SLUG;
  const verified = Boolean(hint && expectedHint && hint === expectedHint);
  const drifted = Boolean(selectedSlug && !missing && liveSlug && liveSlug !== selectedSlug);
  const liveLabel = liveSlug ? labelFor(liveSlug) : null;
  const activeSlug = liveSlug;

  let tone = "muted";
  let statusLabel = "Status unknown";
  let chipLabel = "Bonzai";

  if (!ownerMatchesPluginScope) {
    statusLabel = "Open the owning profile";
    chipLabel = "Switch profile";
  } else if (backendOutdated) {
    tone = "bad";
    statusLabel = "Backend out of date · restart Hermes";
    chipLabel = "Restart Hermes";
  } else if (!runtimeSessionId) {
    statusLabel = `New chat · use ${NEW_TAB_SHORTCUT} to pick a key first`;
    chipLabel = "New chat";
  } else if (pending) {
    tone = "warn";
    statusLabel = `Pending · ${pending.label}`;
    chipLabel = `Pending · ${pending.label}`;
  } else if (inactive) {
    tone = selectedSlug && !missing ? "warn" : "muted";
    statusLabel = selectedLabel && !missing ? `Inactive · set to ${selectedLabel}` : "Inactive";
    chipLabel = "Inactive";
  } else if (hintMismatch) {
    tone = hintMismatchIsDefault ? "warn" : "bad";
    statusLabel = hintMismatchIsDefault ? `${liveLabel} · override key` : `${liveLabel} · key mismatch`;
    chipLabel = `${liveLabel} (!)`;
  } else if (drifted) {
    tone = "warn";
    statusLabel = `${liveLabel} · drifted from ${selectedLabel}`;
    chipLabel = `${liveLabel} (!)`;
  } else if (missing) {
    tone = "warn";
    statusLabel = "Key removed";
    chipLabel = "Key removed";
  } else if (liveSlug) {
    tone = "good";
    statusLabel = liveLabel;
    chipLabel = liveLabel;
  } else if (selectedLabel) {
    statusLabel = `Selected · ${selectedLabel}`;
    chipLabel = selectedLabel;
  } else if (info) {
    statusLabel = "Key unverified";
    chipLabel = "Unverified";
  }

  return {
    activeSlug,
    activeLabel: statusLabel,
    chipLabel,
    tone,
    selectedSlug,
    selectedLabel,
    inactive,
    missing,
    drifted,
    hintMismatch,
    hintMismatchIsDefault,
    verified,
    backendOutdated,
    pendingSlug: pending?.slug ?? null,
  };
}

function useKeyState(ctx, { poll = false } = {}) {
  const runtimeSessionId = useValue(host.state.focusedSessionId);
  const storedSessionId = useValue(host.state.focusedStoredSessionId);
  const sessionOwner = useValue(host.state.focusedSessionOwner);
  const profile = useValue(host.state.profile);
  const connectionId = useValue(host.state.connectionId);
  const epoch = typeof useGatewayActivationEpoch === "function" ? useGatewayActivationEpoch() : currentEpoch();
  const ownerMatchesPluginScope = Boolean(
    sessionOwner && connectionId && sessionOwner.connectionId === connectionId && sessionOwner.profile === profile
  );
  const scopeKey = [connectionId ?? null, profile ?? null];
  const client = useQueryClient();

  const credentials = useQuery({
    queryKey: [...QUERY_KEY, ...scopeKey],
    queryFn: () => request(ctx, "/credentials"),
    refetchInterval: poll ? SAFETY_REFETCH_MS : false,
    refetchOnWindowFocus: true,
    staleTime: 30_000,
  });
  const sessions = useQuery({
    queryKey: [...SESSIONS_QUERY_KEY, ...scopeKey],
    queryFn: () => request(ctx, "/sessions"),
    refetchInterval: poll ? SAFETY_REFETCH_MS : false,
    refetchOnWindowFocus: true,
    staleTime: 30_000,
    enabled: ownerMatchesPluginScope,
  });
  // Which Key Manager the running backend loaded. No timer: gateway.ready (a restart) and
  // window focus refetch it, which is exactly when the answer can change.
  const backendVersion = useQuery({
    queryKey: [...VERSION_QUERY_KEY, ...scopeKey],
    queryFn: async () => {
      try {
        return { version: unwrap(await request(ctx, "/version"))?.version ?? null };
      } catch (error) {
        if (error?.backendOutdated) return { version: null, outdated: true };
        throw error;
      }
    },
    refetchOnWindowFocus: true,
    staleTime: 60_000,
    retry: false,
  });
  const backendOutdated = Boolean(
    backendVersion.data && (backendVersion.data.outdated || backendVersion.data.version !== BACKEND_VERSION)
  );

  const entries = useMemo(() => credentialsFrom(credentials.data), [credentials.data]);
  const sessionMap = useMemo(() => sessionMapFrom(sessions.data), [sessions.data]);
  const sessionLineage = useMemo(() => sessionLineageFrom(sessions.data), [sessions.data]);
  const identity = { runtimeId: runtimeSessionId, storedId: storedSessionId, owner: sessionOwner };
  const key = identityKey(identity);
  const pending = useValue(pendingSelections)[key];
  const infoKey = [...INFO_QUERY_KEY, ...scopeKey, epoch, runtimeSessionId, storedSessionId];

  const infoQuery = useQuery({
    queryKey: infoKey,
    enabled: ownerMatchesPluginScope && Boolean(runtimeSessionId),
    refetchOnWindowFocus: true,
    staleTime: 15_000,
    // A focus change mid-request is not transient; retrying only repeats the round trips.
    retry: false,
    queryFn: async () => {
      const startEpoch = currentEpoch();
      const route = await requestOwnerRoute(sessionOwner, identity);
      if (startEpoch !== currentEpoch() || !scopeMatches(identity) || !sameSessionIdentity(identity, getActiveSessionIdentity())) {
        throw new Error("The focused chat changed.");
      }
      const info = unwrap(await host.requestProfile(route, "session.info", { session_id: runtimeSessionId }));
      if (startEpoch !== currentEpoch()) throw new Error("The gateway reloaded.");
      if (!(await confirmSameStoredChat(ctx, info?.stored_session_id, storedSessionId, sessionLineage))) {
        throw new Error("Session info belongs to another stored chat.");
      }
      return info;
    },
  });

  // After auto-compression the focused tip is new to the lineage map; fetch it once
  // instead of waiting for the safety net (drift detection would be off meanwhile).
  const knownStored = !storedSessionId || storedSessionId in sessionMap || storedSessionId in sessionLineage;
  const lineageProbed = useRef(new Set());
  useEffect(() => {
    if (!ownerMatchesPluginScope || !sessions.isSuccess || knownStored) return;
    const probeKey = `${connectionId}|${profile}|${storedSessionId}`;
    if (lineageProbed.current.has(probeKey)) return; // unbound chats: one probe, not one per focus
    lineageProbed.current.add(probeKey);
    client.invalidateQueries({ queryKey: [...SESSIONS_QUERY_KEY, ...scopeKey] });
  }, [storedSessionId, ownerMatchesPluginScope, sessions.isSuccess, knownStored]);

  useEffect(() => {
    if (ownerMatchesPluginScope) sessionLineageAtom.set(sessionLineage);
  }, [ownerMatchesPluginScope, sessionLineage]);

  useEffect(() => {
    const invalidateScope = () => {
      client.invalidateQueries({ queryKey: [...QUERY_KEY, ...scopeKey] });
      client.invalidateQueries({ queryKey: [...SESSIONS_QUERY_KEY, ...scopeKey] });
      client.invalidateQueries({ queryKey: [...INFO_QUERY_KEY, ...scopeKey] });
      client.invalidateQueries({ queryKey: [...VERSION_QUERY_KEY, ...scopeKey] });
    };
    const unsubChanged = host.onEvent(CHANGED_EVENT, () => {
      client.invalidateQueries({ queryKey: [...QUERY_KEY, ...scopeKey] });
      client.invalidateQueries({ queryKey: [...SESSIONS_QUERY_KEY, ...scopeKey] });
    });
    const unsubReady = host.onEvent("gateway.ready", invalidateScope);
    let unsubInfo;
    if (ownerMatchesPluginScope && runtimeSessionId) {
      unsubInfo = host.onEvent("session.info", (event) => {
        if (
          event.session_id !== runtimeSessionId ||
          (event.connectionId ?? host.state.connectionId.get()) !== sessionOwner.connectionId ||
          (event.profile ?? event.payload?.profile_name) !== sessionOwner.profile ||
          !scopeMatches(identity) ||
          !sameSessionIdentity(identity, getActiveSessionIdentity())
        ) return;
        // Partial session.info frames (queue/cwd) omit model; ignore them.
        if (
          typeof event.payload?.model !== "string" ||
          !sameStoredChat(event.payload.stored_session_id, storedSessionId, sessionLineage)
        ) return;
        client.setQueryData(infoKey, event.payload);
      });
    }
    return () => {
      unsubChanged?.();
      unsubReady?.();
      unsubInfo?.();
    };
  }, [key, ownerMatchesPluginScope, connectionId, profile, epoch]);

  useEffect(() => {
    // sessionMap is keyed to the current (connection, profile), so it is always this
    // profile's bindings (or empty). Focusing a foreign-profile chat must not wipe them.
    const labels = new Map(entries.map((entry) => [entry.slug, entry.label]));
    const next = {};
    for (const [sid, slug] of Object.entries(sessionMap)) {
      if (slug && slug !== DEFAULT_SLUG) {
        next[sid] = labels.get(slug) ?? slug;
      }
    }
    sessionBadgeMap.set(next);
  }, [entries, sessionMap]);

  const info = unwrap(infoQuery.data);
  const canonicalStoredId = storedSessionId ? (sessionLineage[storedSessionId] ?? storedSessionId) : null;
  const selectedSlug = ownerMatchesPluginScope && canonicalStoredId ? sessionMap[canonicalStoredId] ?? null : null;
  const resolved = resolveSessionKeyState({
    ownerMatchesPluginScope,
    runtimeSessionId,
    info,
    entries,
    selectedSlug,
    pending,
    credentialsLoaded: credentials.isSuccess,
    backendOutdated,
  });

  return {
    storedSessionId,
    sessionOwner,
    ownerMatchesPluginScope,
    profile,
    connectionId,
    credentials,
    entries,
    sessionMap,
    ...resolved,
  };
}

async function requestOwnerRoute(owner, identity) {
  if (!owner || typeof host.profileRoutes !== "function" || typeof host.requestProfile !== "function") {
    throw new Error("The focused chat owner cannot be resolved on this Hermes Desktop version.");
  }
  let routes;
  try {
    routes = await host.profileRoutes();
  } catch (err) {
    if (!sameSessionIdentity(identity, getActiveSessionIdentity())) {
      throw new Error("The focused chat changed before the key switch. Try again.");
    }
    throw err;
  }
  const matches = (Array.isArray(routes) ? routes : []).filter(
    (route) => route?.connectionId === owner.connectionId && route?.targetProfile === owner.profile
  );
  if (matches.length !== 1) throw new Error("The focused chat owner route is missing or ambiguous.");
  return matches[0];
}

async function setKeyForFocusedSession(ctx, entry, expectedIdentity, onConfirmation, confirmToken, confirmedPayload) {
  const initialIdentity = expectedIdentity ?? getActiveSessionIdentity();
  const epoch = currentEpoch();
  const stillSameContext = () =>
    epoch === currentEpoch() &&
    scopeMatches(initialIdentity) &&
    sameSessionIdentity(initialIdentity, getActiveSessionIdentity());

  if (!stillSameContext()) {
    host.notify({ kind: "warning", message: "Switch to the profile that owns this chat to manage its keys." });
    return;
  }
  if (!initialIdentity.runtimeId || !initialIdentity.storedId || !initialIdentity.owner) {
    host.notify({
      kind: "warning",
      message: `This new chat has not started yet. Open new chats with ${NEW_TAB_SHORTCUT} to pick a key before your first message.`,
    });
    return;
  }
  if (focusedBusy()) { waitForIdle(); return; }
  try {
    const route = await requestOwnerRoute(initialIdentity.owner, initialIdentity);
    if (!stillSameContext()) {
      throw new Error("The focused chat or profile changed before the key switch. Try again.");
    }
    if (focusedBusy()) { waitForIdle(); return; }
    let payload = confirmedPayload;
    if (!payload) {
      const info = unwrap(await host.requestProfile(route, "session.info", { session_id: initialIdentity.runtimeId }));
      if (!(await confirmSameStoredChat(ctx, info?.stored_session_id, initialIdentity.storedId))) {
        throw new Error("Session info belongs to another stored chat.");
      }
      if (!stillSameContext()) throw new Error("The focused chat changed before preparing the key switch.");
      payload = unwrap(await request(ctx, `/credentials/${encodeURIComponent(entry.slug)}/route`, {
        method: "POST",
        body: { model: typeof info?.model === "string" && info.model ? info.model : null },
      }))?.payload;
      if (!payload?.model || !payload?.provider) {
        throw new Error("This backend cannot prepare a model-preserving key switch.");
      }
    }
    if (!stillSameContext()) throw new Error("The focused chat changed before the key switch.");
    if (focusedBusy()) { waitForIdle(); return; }
    const result = unwrap(await host.requestProfile(route, "session.model", {
      session_id: initialIdentity.runtimeId,
      payload,
      ...(confirmToken ? { confirm: confirmToken } : {}),
    }));
    if (result?.confirm_required) {
      if (onConfirmation && typeof result.confirm === "string") {
        onConfirmation({
          entry,
          payload,
          identity: initialIdentity,
          token: result.confirm,
          message: result.confirm_message || result.warning || "Confirm this model switch.",
        });
      } else {
        host.notify({ kind: "warning", message: result.confirm_message || result.warning || "Confirm this model in the chat first." });
      }
      return;
    }
    if (!sameSessionIdentity(initialIdentity, getActiveSessionIdentity())) {
      throw new Error("The focused chat changed during the key switch. The selection was not recorded.");
    }
    if (epoch !== currentEpoch() || !scopeMatches(initialIdentity)) {
      throw new Error("The profile changed during the key switch.");
    }
    if (result?.deferred) {
      storePending(ctx, {
        ...pendingSelections.get(),
        [identityKey(initialIdentity)]: {
          slug: entry.slug,
          label: entry.label,
          deferred: true,
          connectionId: initialIdentity.owner.connectionId,
          profile: initialIdentity.owner.profile,
        },
      });
      host.notify({
        kind: "info",
        message: `Hermes deferred ${entry.label}. Wait until idle, then select a key again to settle the switch.`,
      });
    } else {
      // The route switch succeeded, so any earlier deferred marker for this chat is settled.
      const next = { ...pendingSelections.get() };
      delete next[identityKey(initialIdentity)];
      storePending(ctx, next);
      try {
        await request(ctx, `/sessions/${encodeURIComponent(initialIdentity.storedId)}`, {
          method: "POST",
          body: { slug: entry.slug },
        });
      } catch (recordErr) {
        host.notify({
          kind: "warning",
          message: `Switched chat to ${entry.label}, but could not save the session label: ${messageOf(recordErr)}`,
        });
        return;
      }
      host.notify({ kind: "success", message: `Chat switched to ${entry.label}.` });
    }
  } catch (err) {
    host.notify({ kind: "error", message: `Could not switch key: ${messageOf(err)}` });
  }
}

function KeyRow({ ctx, entry, active, verified, pendingHere, busy, allowed, scope, onSelect, onChanged, onPromote, personalMasked }) {
  const [confirmRemove, setConfirmRemove] = useState(false);
  const [confirmPromote, setConfirmPromote] = useState(false);
  const [renaming, setRenaming] = useState(false);
  const [label, setLabel] = useState(entry.label);
  const [working, setWorking] = useState(false);

  const guard = () =>
    scopeMatches(getActiveSessionIdentity()) &&
    host.state.connectionId.get() === scope.connectionId &&
    host.state.profile.get() === scope.profile;

  useEffect(() => {
    setConfirmRemove(false);
    setRenaming(false);
    setLabel(entry.label);
  }, [scope.connectionId, scope.profile, allowed, entry.label]);

  const maintain = async (path, options) => {
    const epoch = currentEpoch();
    if (!guard()) return;
    setWorking(true);
    try {
      const result = unwrap(await request(ctx, path, options));
      if (epoch !== currentEpoch() || !guard()) return;
      if (options.method === "PATCH") {
        setRenaming(false);
        await onChanged();
        host.notify({ kind: "success", message: "Project name updated." });
      } else {
        host.notify({
          kind: result?.ok ? "success" : "error",
          message: result?.ok
            ? `Key test passed for ${entry.label}.`
            : `Key test failed: ${result?.message || result?.error || "The key was not accepted."}`,
        });
      }
    } catch (error) {
      host.notify({ kind: "error", message: messageOf(error) });
    } finally {
      setWorking(false);
    }
  };

  const remove = async () => {
    const epoch = currentEpoch();
    if (!guard()) return;
    if (
      Object.values(pendingSelections.get()).some(
        (selection) =>
          selection.slug === entry.slug &&
          selection.connectionId === scope.connectionId &&
          selection.profile === scope.profile
      )
    ) {
      host.notify({
        kind: "warning",
        message: "This key has an unverified pending switch. Do not remove it until its chats have switched to another key.",
      });
      setConfirmRemove(false);
      return;
    }
    if (active) {
      setConfirmRemove(false);
      host.notify({ kind: "warning", message: `Select another key in this chat before removing “${entry.label}”.` });
      return;
    }
    try {
      await request(ctx, `/credentials/${encodeURIComponent(entry.slug)}`, { method: "DELETE" });
      if (epoch !== currentEpoch()) return;
      setConfirmRemove(false);
      await onChanged();
      host.notify({ kind: "success", message: `Removed “${entry.label}”` });
    } catch (err) {
      host.notify({ kind: "error", message: `Could not remove key: ${messageOf(err)}` });
    }
  };

  const menuItems = [
    { label: "Test key", icon: "pulse", disabled: !allowed || busy || working || !entry.configured,
      onSelect: () => maintain("/credentials/test-stored", { method: "POST", body: { id: entry.slug } }) },
    ...(entry.kind === "client" && entry.configured && onPromote
      ? [{ label: "Make personal key", icon: "account", disabled: !allowed || busy || working,
          onSelect: () => { if (guard()) setConfirmPromote(true); } }]
      : []),
    ...(entry.renameable
      ? [{ label: "Rename", icon: "edit", disabled: !allowed || busy || working, onSelect: () => { if (guard()) setRenaming(true); } }]
      : []),
    ...(entry.removable
      ? [{ label: "Remove", icon: "trash", tone: "danger", disabled: !allowed || busy || working,
          onSelect: () => { if (guard()) setConfirmRemove(true); } }]
      : []),
  ];
  const sharedWith = entry.same_key_as?.label;
  const pills = [
    entry.kind === "default" ? jsx(PanelPill, { tone: "muted", children: "Personal" }, "personal") : null,
    // PanelPill capitalizes every word, so pills carry short generic words; the name lives in the tooltip/notice.
    sharedWith ? jsx("span", { title: `Same key as ${sharedWith}`, children: jsx(PanelPill, { tone: "warn", children: "Duplicate key" }) }, "shared") : null,
    !entry.configured ? jsx(PanelPill, { tone: "warn", children: "No key" }, "nokey") : null,
    pendingHere ? jsx(PanelPill, { tone: "warn", children: "Pending" }, "pending") : null,
    active ? jsx(PanelPill, { tone: "good", children: verified ? "In use · verified" : "In use" }, "inuse") : null,
  ].filter(Boolean);

  return jsxs("div", {
    "data-key-row": entry.slug,
    "data-active": active ? "true" : undefined,
    className: "relative",
    children: [
      // Full-height accent stripe on the key this chat uses (the list is the status).
      active
        ? jsx("span", { "aria-hidden": "true", className: "pointer-events-none absolute inset-y-0 left-0 z-10 w-0.5 rounded-full bg-primary" })
        : null,
      // Same parts and tokens as Hermes' PanelListRow (RowButton + PanelRowMenu, row-hover,
      // --ui-row-active-background), with room for a second line: the masked key.
      jsxs("div", {
        className: [
          "group/row row-hover relative flex w-full items-center rounded-md text-[0.78rem] hover:text-foreground",
          active ? "bg-(--ui-row-active-background) text-foreground" : "text-(--ui-text-secondary)",
        ].join(" "),
        children: [
          jsxs(RowButton, {
            "aria-current": active || undefined,
            "aria-label": active ? `${entry.label} (in use)` : `Use ${entry.label}`,
            // Busy chats stay clickable so the switch guard explains why ("Wait until idle").
            disabled: !active && (!allowed || working || !entry.configured),
            className: "flex min-w-0 flex-1 items-center gap-2 rounded-md py-1.5 pl-2.5 pr-1 text-left",
            onClick: () => { if (!active && guard()) onSelect(entry); },
            children: [
              jsx(StatusDot, { tone: active ? "good" : entry.configured ? "muted" : "warn" }),
              jsxs("span", {
                className: "flex min-w-0 flex-1 flex-col leading-tight",
                children: [
                  jsx("span", { className: "truncate font-medium text-foreground/85", children: entry.label }),
                  jsx("span", { className: "truncate font-mono text-[10px] text-(--ui-text-tertiary)", children: entry.masked ?? "No key stored" }),
                ],
              }),
            ],
          }),
          pills.length ? jsx("span", { className: "flex shrink-0 items-center gap-1 pr-1", children: pills }) : null,
          jsx("div", { className: "shrink-0 pr-1", children: jsx(PanelRowMenu, { items: menuItems, label: `Actions for ${entry.label}` }) }),
        ],
      }),
      renaming
        ? jsxs("div", {
            className: "flex items-center gap-1.5 px-2 pb-1.5 pt-1",
            children: [
              jsx(Input, {
                "aria-label": `Project name for ${entry.label}`,
                value: label,
                onChange: (e) => setLabel(e.target.value),
                onKeyDown: (e) => {
                  if (e.key === "Escape") { e.stopPropagation(); setRenaming(false); }
                  if (e.key !== "Enter" || e.nativeEvent?.isComposing) return;
                  e.preventDefault();
                  e.stopPropagation();
                  if (allowed && !working && label.trim()) {
                    maintain(`/credentials/${encodeURIComponent(entry.slug)}`, { method: "PATCH", body: { label: label.trim() } });
                  }
                },
              }),
              jsx(Button, { type: "button",
                size: "xs",
                disabled: !allowed || working || !label.trim(),
                onClick: () => maintain(`/credentials/${encodeURIComponent(entry.slug)}`, { method: "PATCH", body: { label: label.trim() } }),
                children: "Save name",
              }),
              jsx(Button, { type: "button", size: "xs", variant: "ghost", onClick: () => setRenaming(false), children: "Cancel rename" }),
            ],
          })
        : null,
      jsx(ConfirmDialog, {
        confirmLabel: "Make personal",
        title: "Make this your personal key?",
        description: `${entry.label} (${entry.masked ?? "key"}) replaces your personal key${personalMasked ? ` (${personalMasked})` : ""}. `
          + "New chats and turns bill to it. The old personal key is kept as “iO (previous YYMMDD)”, and chats set to "
          + `${entry.label} move to iO (Personal).`,
        onClose: () => setConfirmPromote(false),
        onConfirm: () => { setConfirmPromote(false); onPromote(entry); },
        open: confirmPromote,
      }),
      jsx(ConfirmDialog, {
        confirmLabel: "Remove",
        description: `Remove “${entry.label}”? Its key is deleted from this Hermes profile. Removal is blocked while any chat has this key selected.`,
        destructive: true,
        onClose: () => setConfirmRemove(false),
        onConfirm: remove,
        open: confirmRemove,
        title: "Remove project key?",
      }),
    ],
  });
}

function Manager({ ctx, onSwitched, maxHeight = null }) {
  const queryClient = useQueryClient();
  const {
    ownerMatchesPluginScope,
    profile,
    connectionId,
    credentials,
    entries,
    activeSlug,
    activeLabel,
    tone,
    selectedSlug,
    selectedLabel,
    drifted,
    hintMismatch,
    hintMismatchIsDefault,
    missing,
    verified,
    pendingSlug,
    inactive,
    backendOutdated,
  } = useKeyState(ctx, { poll: false });

  const scopedQueryKey = (prefix) => [...prefix, connectionId ?? null, profile ?? null];
  const [adding, setAdding] = useState(false);
  const [newLabel, setNewLabel] = useState("");
  const [newKey, setNewKey] = useState("");
  const [replacePersonal, setReplacePersonal] = useState(false);
  const [busy, setBusy] = useState(false);
  const [confirmation, setConfirmation] = useState(null);
  const confirmationSessionId = useValue(host.state.focusedSessionId);
  const chatBusy = useValue(host.state.busy);

  useEffect(() => { setConfirmation(null); }, [confirmationSessionId, connectionId, profile]);
  useEffect(() => {
    setNewKey("");
    setNewLabel("");
    setAdding(false);
  }, [connectionId, profile]);

  const refresh = () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: scopedQueryKey(QUERY_KEY) }),
      queryClient.invalidateQueries({ queryKey: scopedQueryKey(SESSIONS_QUERY_KEY) }),
      queryClient.invalidateQueries({ queryKey: scopedQueryKey(INFO_QUERY_KEY) }),
    ]);

  const switchKey = async (entry, identity, confirmToken, confirmedPayload) => {
    setBusy(true);
    try {
      await setKeyForFocusedSession(ctx, entry, identity, setConfirmation, confirmToken, confirmedPayload);
      onSwitched?.();
    } finally {
      setBusy(false);
      refresh();
    }
  };

  // Replace the personal key with a project key. The old personal key stays as "iO (previous YYMMDD)".
  const promoteKey = async (entry) => {
    if (!scopeMatches(getActiveSessionIdentity()) || host.state.connectionId.get() !== connectionId || host.state.profile.get() !== profile) return;
    if (focusedBusy()) { waitForIdle(); return; }
    setBusy(true);
    try {
      const result = unwrap(await request(ctx, `/credentials/${encodeURIComponent(entry.slug)}/promote`, { method: "POST" }));
      await refresh();
      const kept = result?.previous?.label;
      host.notify({
        kind: "success",
        message: kept
          ? `${entry.label} is now your personal key. The old one is kept as “${kept}”.`
          : `${entry.label} is now your personal key.`,
      });
    } catch (err) {
      host.notify({ kind: "error", message: `Could not make it your personal key: ${messageOf(err)}` });
    } finally {
      setBusy(false);
    }
  };

  const addAndUse = async (e) => {
    // The Manager renders inside the chat composer's <form> (portal events still bubble):
    // never let a key save reach the composer and send the user's draft.
    e?.preventDefault?.();
    e?.stopPropagation?.();
    const epoch = currentEpoch();
    const initialIdentity = getActiveSessionIdentity();
    if (!scopeMatches(initialIdentity) || host.state.connectionId.get() !== connectionId || host.state.profile.get() !== profile) return;
    if (initialIdentity.runtimeId && focusedBusy()) { waitForIdle(); return; }
    // With "Replace current personal key" the name is optional: the entry becomes the personal key.
    const label = newLabel.trim() || (replacePersonal ? "New personal key" : "");
    const apiKey = newKey.trim();
    if (!label || !apiKey) return;
    setBusy(true);
    let created = null;
    try {
      created = unwrap(await request(ctx, "/credentials", {
        method: "POST",
        body: { label, api_key: apiKey },
      }))?.credential;
      setNewLabel("");
      setNewKey("");
      setAdding(false);
      if (created && replacePersonal) {
        setReplacePersonal(false);
        await promoteKey(created, { quiet: false });
        return;
      }
      await refresh();
    } catch (err) {
      host.notify({ kind: "error", message: `Could not add key: ${messageOf(err)}` });
    } finally {
      setBusy(false);
    }
    if (
      created &&
      epoch === currentEpoch() &&
      initialIdentity.runtimeId &&
      scopeMatches(initialIdentity) &&
      sameSessionIdentity(initialIdentity, getActiveSessionIdentity())
    ) {
      await switchKey(created, initialIdentity);
    } else if (created) {
      host.notify({ kind: "success", message: `Added project key “${created.label}”` });
    }
  };

  const identity = getActiveSessionIdentity();
  const rebindEntry = drifted && selectedSlug ? entries.find((entry) => entry.slug === selectedSlug && entry.configured) : null;
  const activeEntry = activeSlug ? entries.find((entry) => entry.slug === activeSlug) : null;
  const activeLabelShort = activeEntry?.label ?? activeLabel;
  // The key in use leads; the rest keep the backend order (personal first, then A–Z).
  const orderedEntries = activeEntry ? [activeEntry, ...entries.filter((entry) => entry !== activeEntry)] : entries;

  return jsx("div", {
    "data-bonzai-key-manager": "true",
    "data-testid": "bonzai-key-manager",
    "data-runtime-session": identity.runtimeId || "",
    "data-stored-session": identity.storedId || "",
    "data-owner-connection": identity.owner?.connectionId || "",
    className: "flex h-full min-w-0 select-none flex-col",
    children: jsx("div", {
      // Plain overflow container: Radix ScrollArea needs a definite height to scroll,
      // which would force a tall popover even with two keys.
      className: "min-h-0 flex-1 overflow-y-auto",
      style: maxHeight ? { maxHeight: `min(${maxHeight}px, var(--radix-popover-content-available-height, ${maxHeight}px))` } : undefined,
      children: jsxs("div", {
        className: "flex flex-col gap-2 p-1.5",
        children: [
          jsx(ConfirmDialog, {
            open: Boolean(confirmation),
            title: "Switch model for this chat?",
            description: confirmation?.message || "",
            confirmLabel: "Switch",
            onClose: () => setConfirmation(null),
            onConfirm: async () => {
              const requested = confirmation;
              setConfirmation(null);
              if (requested) await switchKey(requested.entry, requested.identity, requested.token, requested.payload);
            },
          }),
          // No status block: the highlighted row says which key this chat uses.
          // A notice appears only when something needs attention, with one action.
          (() => {
            // Same tone fills as Hermes' PanelPill (bad / warn).
            const NOTICE_TONE = { bad: "bg-destructive/10 text-destructive", warn: "bg-amber-500/10 text-amber-600 dark:text-amber-300" };
            const notice = (tone, text, action) =>
              jsxs("div", {
                role: tone === "bad" ? "alert" : "status",
                // Text on its own line, action below it: a 320px popover cannot fit both side by side.
                className: `flex flex-col items-start gap-1.5 rounded-md px-2.5 py-2 text-[11px] leading-4 ${NOTICE_TONE[tone]}`,
                children: [jsx("span", { children: text }), action ?? null],
              });
            if (!ownerMatchesPluginScope) return null;
            if (backendOutdated) {
              return notice("bad", OUTDATED_MESSAGE, typeof host.restartGateway === "function"
                ? jsx(Button, { type: "button", size: "xs", variant: "outline",
                    disabled: chatBusy, onClick: () => host.restartGateway(),
                    children: "Restart backend" })
                : null);
            }
            if (!identity.runtimeId) return notice("warn", DRAFT_HINT);
            if (drifted && rebindEntry) {
              return notice("warn", `This chat now runs on ${activeLabelShort}, not ${selectedLabel}.`,
                jsx(Button, { type: "button", size: "xs", variant: "outline",
                  disabled: busy || chatBusy, onClick: () => switchKey(rebindEntry),
                  children: `Switch back to ${selectedLabel}` }));
            }
            if (hintMismatch) {
              return hintMismatchIsDefault
                ? notice("warn", "Live iO key differs from BONZAI_API_KEY in .env (override key from env or pool).")
                : notice("bad", "Live credential does not match this key (key mismatch). Pick the key again or start a new chat.");
            }
            if (missing) return notice("warn", "The key for this chat was removed. Pick another key.");
            if (activeEntry?.same_key_as) {
              return notice("warn", `${activeEntry.label} is a duplicate of ${activeEntry.same_key_as.label}, so usage is billed there.`);
            }
            if (pendingSlug) {
              return notice("warn", `Switch to ${entries.find((e) => e.slug === pendingSlug)?.label ?? pendingSlug} is pending. Pick it again when the chat is idle.`);
            }
            if (inactive) {
              return notice("warn", selectedLabel && !missing
                ? `Inactive: this chat runs on another provider (set to ${selectedLabel}).`
                : "Inactive: this chat runs on another provider.");
            }
            if (chatBusy) return notice("warn", "Wait until this chat is idle before switching keys.");
            return null;
          })(),

          jsxs("div", {
            className: "flex flex-col gap-1",
            children: [
              jsx(PanelSectionLabel, { className: "px-2.5", children: "Key for this chat" }),
              ownerMatchesPluginScope && credentials.isLoading
                ? jsx("div", { className: "flex justify-center p-3", children: jsx(GlyphSpinner, {}) })
                : null,
              !ownerMatchesPluginScope
                ? jsx(ErrorState, {
                    title: "Wrong profile",
                    description: "Switch to the profile that owns this chat to manage its keys.",
                  })
                : credentials.isError
                  ? jsx(ErrorState, {
                      title: "Could not load keys",
                      description: messageOf(credentials.error),
                      children: jsx(Button, { type: "button", size: "xs", onClick: refresh, children: "Retry" }),
                    })
                  : null,
              ownerMatchesPluginScope && credentials.isSuccess && entries.length === 0
                ? jsx(EmptyState, { title: "No keys found", description: "Add a Bonzai project key below." })
                : null,
              ownerMatchesPluginScope
                ? jsx("div", {
                    className: "flex flex-col gap-0.5",
                    children: orderedEntries.map((entry) =>
                      jsx(KeyRow, {
                        ctx,
                        entry,
                        active: entry.slug === activeSlug,
                        verified,
                        pendingHere: pendingSlug === entry.slug,
                        busy: busy || chatBusy,
                        allowed: ownerMatchesPluginScope,
                        scope: { connectionId, profile },
                        onSelect: switchKey,
                        onChanged: refresh,
                        onPromote: promoteKey,
                        personalMasked: entries.find((e) => e.kind === "default")?.masked ?? null,
                      }, entry.slug)
                    ),
                  })
                : null,
            ],
          }),

          adding
            ? jsxs("div", {
                role: "group",
                "aria-label": "Add project key",
                "data-bonzai-add-form": "true",
                // Not a <form>: inside the composer a nested form/submit would also send the chat draft.
                onKeyDown: (e) => {
                  if (e.key !== "Enter" || e.nativeEvent?.isComposing) return;
                  e.preventDefault();
                  e.stopPropagation();
                  if (ownerMatchesPluginScope && !busy && !chatBusy && (newLabel.trim() || replacePersonal) && newKey.trim()) addAndUse(e);
                },
                className: "flex flex-col gap-2 rounded-lg border border-(--ui-stroke-secondary) bg-card p-2.5",
                children: [
                  jsx("span", { className: "text-xs font-semibold text-foreground", children: "Add project key" }),
                  jsx(Input, {
                    autoFocus: true,
                    "aria-label": "Project name",
                    placeholder: "Project name (e.g. Landal, Heineken)",
                    value: newLabel,
                    onChange: (e) => setNewLabel(e.target.value),
                  }),
                  jsx(Input, {
                    placeholder: "Bonzai API Key",
                    type: "password",
                    "aria-label": "Bonzai API key",
                    autoComplete: "off",
                    value: newKey,
                    onChange: (e) => setNewKey(e.target.value),
                  }),
                  // Optional: the new key replaces the personal key right away (old one kept as a dated backup).
                  jsxs("label", {
                    className: "flex cursor-pointer items-center gap-2 text-[11px] text-(--ui-text-secondary)",
                    children: [
                      jsx(Checkbox, {
                        "aria-label": "Replace current personal key",
                        checked: replacePersonal,
                        onCheckedChange: (value) => setReplacePersonal(value === true),
                      }),
                      "Replace current personal key",
                    ],
                  }),
                  jsxs("div", {
                    className: "mt-1 flex justify-end gap-1.5",
                    children: [
                      jsx(Button, {
                        size: "xs",
                        type: "button",
                        variant: "ghost",
                        onClick: () => {
                          setAdding(false);
                          setNewLabel("");
                          setNewKey("");
                          setReplacePersonal(false);
                        },
                        children: "Cancel",
                      }),
                      jsx(Button, {
                        size: "xs",
                        type: "button",
                        onClick: addAndUse,
                        disabled: !ownerMatchesPluginScope || busy || chatBusy || (!newLabel.trim() && !replacePersonal) || !newKey.trim(),
                        children: busy ? "Saving…" : replacePersonal ? "Save as personal" : identity.runtimeId ? "Save & Use" : "Save",
                      }),
                    ],
                  }),
                ],
              })
            : ownerMatchesPluginScope
              ? jsxs(RowButton, {
                  // Quiet last row of the list (Hermes' add-row treatment), not a heavy outline button.
                  disabled: busy,
                  onClick: () => { if (scopeMatches(getActiveSessionIdentity())) setAdding(true); },
                  className: "row-hover flex w-full items-center gap-2 rounded-md py-1.5 pl-2.5 pr-2 text-left text-[0.78rem] text-(--ui-text-tertiary) hover:text-foreground",
                  children: [jsx(icons.Plus, { className: "size-3.5" }), "Add project key"],
                })
              : null,
        ],
      }),
    }),
  });
}

function ComposerKeyControl({ ctx }) {
  const [open, setOpen] = useState(false);
  // Several composers can be mounted (main + session tiles), and composer.actions gets no
  // session context. The ChatView root carries data-composer-target ('main' | 'tile:<storedId>'):
  // only the composer of the focused chat shows the live chip and owns the safety-net timers,
  // instead of every tile mislabeling its own chat with the focused chat's key.
  const anchor = useRef(null);
  const [target, setTarget] = useState(null);
  useEffect(() => {
    const surface = anchor.current?.closest?.("[data-composer-target]");
    setTarget(surface?.getAttribute("data-composer-target") ?? "main");
  }, []);
  const focusedRuntime = useValue(host.state.focusedSessionId);
  const focusedStored = useValue(host.state.focusedStoredSessionId);
  const primaryRuntime = useValue(host.state.activeSessionId ?? host.state.focusedSessionId);
  const forFocused = target === null
    ? false
    : target.startsWith("tile:")
      ? target.slice(5) === focusedStored
      : !focusedRuntime || focusedRuntime === primaryRuntime;
  return jsx("span", {
    ref: anchor,
    className: "contents",
    children: forFocused ? jsx(FocusedComposerKeyControl, { ctx, open, setOpen }) : null,
  });
}

function FocusedComposerKeyControl({ ctx, open, setOpen }) {
  const { chipLabel, tone, activeLabel } = useKeyState(ctx, { poll: true });
  return jsxs(Popover, {
    open,
    onOpenChange: setOpen,
    children: [
      jsx(PopoverTrigger, {
        asChild: true,
        children: jsxs(Button, {
          size: "xs",
          variant: "ghost",
          type: "button",
          title: `Bonzai key: ${activeLabel}`,
          "aria-label": `Bonzai key: ${activeLabel}`,
          // Shrinkable (Button defaults to shrink-0) so a narrow composer keeps its send button:
          // the label truncates first and the status dot always stays.
          className: "h-6 min-w-0 shrink gap-1.5 px-2 text-xs font-medium",
          style: { maxWidth: 140 },
          children: [
            jsx(StatusDot, { tone }),
            jsx("span", { className: "min-w-0 truncate", children: chipLabel }),
          ],
        }),
      }),
      jsx(PopoverContent, {
        align: "end",
        className: "w-80 overflow-hidden p-0",
        children: jsx(Manager, { ctx, maxHeight: 440 }),
      }),
    ],
  });
}

function SessionRowKeyBadge({ sessionId }) {
  const label = useValue(sessionBadgeMap)[sessionId];
  if (!label) return null;
  return jsx("span", {
    className: "shrink-0 truncate rounded bg-muted px-1 py-0.5 text-[10px] font-medium text-(--ui-text-tertiary)",
    style: { maxWidth: 72 },
    title: `Bonzai key: ${label}`,
    children: label,
  });
}

export default {
  id: PLUGIN_ID,
  name: "Bonzai Key Manager",
  description: "Select and manage Bonzai API keys per chat: your personal key or a project key.",
  defaultEnabled: true,
  register(ctx) {
    const saved = ctx.storage?.get(PENDING_STORAGE_KEY, {});
    if (saved && typeof saved === "object" && !Array.isArray(saved)) pendingSelections.set(saved);

    ctx.registerSettingsPage({
      id: "keys",
      title: "Bonzai Keys",
      render: () => jsx(Manager, { ctx }),
    });

    ctx.registerMany([
      {
        id: "composer-key",
        area: COMPOSER_AREAS.actions,
        order: 82,
        render: () => jsx(ComposerKeyControl, { ctx }),
      },
      {
        id: "session-key-badge",
        area: SESSION_ROW_AREAS.trailing,
        data: {
          render: ({ sessionId }) => jsx(SessionRowKeyBadge, { sessionId }),
        },
      },
      {
        id: "focus",
        area: PALETTE_AREA,
        data: {
          id: `${PLUGIN_ID}.focus`,
          label: "Bonzai: Select project key",
          keywords: ["bonzai", "project", "client", "keys", "billing", "io", "personal"],
          run: () => host.navigate(pluginSettingsHref(`${PLUGIN_ID}:keys`)),
        },
      },
    ]);
  },
};
