# Changelog

## Provider 2.12.2 / Key Manager 3.1.2 (2026-12-07)

### Fixes

- **Updates no longer leave an old backend running.** The installer now restarts a running Hermes gateway after installing. Before this, Hermes loaded the new Desktop UI while the gateway kept the old Key Manager, and switching keys failed with `404: {"detail":"Not Found"}`. If the restart can't run, the installer tells you to run `hermes gateway restart`.
- **The UI detects an outdated backend.** A new `GET /version` route reports the Key Manager the backend actually loaded. On a mismatch, or on Hermes' bare 404 from a backend too old to have `/version`, the chip shows **Restart Hermes** and the key list offers **Restart backend** in place of the raw error.
- **Clear message in a ⌘N draft.** A chat opened with ⌘N / Ctrl+N or **New session** has no session until the first message, so there's nothing to switch. The chip now says **New chat** and points you to ⌘T / Ctrl+T, which creates the chat right away.

### Docs

- README: why to open new chats with ⌘T, how ⌘N drafts bill their first message, and why `hermes gateway restart` is part of an update.

## Provider 2.12.1 / Key Manager 3.1.1 (2026-12-07)

- **Luna 6.0 (`gpt-6-luna`) is the new default** for fresh installs, the `io` alias on a fresh setup, and new project keys (app, wizard and `--add-alias`). Existing model choices, aliases and project keys are left as they are.

## Key Manager 3.1.0 (2026-12-07)

- **Make personal key.** A project key's ⋮ menu can promote it to **iO (Personal)**. The old personal key is kept as **iO (previous YYMMDD)**; chats on the promoted key move to iO (Personal). A chat still routed to the promoted key's picker group keeps working, now on the personal key.
- **Replace current personal key** checkbox when adding a key; the name is then optional.
- **Wording:** "client key" is now "project key" everywhere, and "Shared key" is now **Duplicate key**. The storage note under the add form is gone.
- If writing the config fails mid-promote, `.env` is restored.

## Provider 2.12.0 / Key Manager 3.0.0 (2026-12-04)

Requires **Hermes ≥ 0.23.3**.

### What you'll notice

- **Bonzai key chip next to the model picker.** Replaces the statusbar item and the side pane, and works in both the Redesign and Classic interface.
- **A cleaner key list.** The key in use is on top with an accent stripe and an **In use** pill (**In use · verified** when Hermes confirms the live credential). Click a row to switch; **Test key / Rename / Remove** live in the row's ⋮ menu or on right-click.
- **Notices only when something is off:** drift (with **Switch back**), key mismatch, a removed or pending key, an inactive route, or a shared key.
- **Shared keys are flagged.** A client key identical to your personal key, or to another client's, gets a **Shared key** pill. It's a warning, not a block.
- **The default key is now called iO (Personal).**
- **Client names in the sidebar** on chats that use a client key, also after auto-compression.
- **No extra switch to flip after installing.** The Desktop UI is on by default.

### Fixes

- Saving a key from the chip no longer sends your chat draft.
- Subagent, branch and tool chats keep their own key instead of overwriting their parent's.
- Picking a new key for a compressed chat replaces older choices for that conversation.
- Switching works when Hermes reports a compressed chat by its newest segment.
- In split view, only the focused chat's composer shows a chip, and it shrinks before the send button does.
- Uninstalling one profile keeps the shared Desktop UI for the others.
- Keys with line breaks or control characters are refused without echoing the key, and a failed save no longer leaves a stray `.env` entry.

### Upgrade notes

- **1.x client keys leave the credential pool.** Manual Bonzai API-key rows move to their own `.env` secret and alias before they're removed from the pool. OAuth rows and other providers stay. A row holding your personal key is dropped instead of becoming a client, and a different key under an existing label gets its own alias. If Hermes holds the pool lock, the installer skips this step and tells you; run it again later.
- **Old copies are cleaned up:** profile-scoped Desktop UI copies, stray `desktop/` folders in backend packages, and any pre-2.12 `HermesOverlay` patch in `providers.py`.
- **Removed:** the `install.sh`, `update.sh` and `uninstall.sh` wrappers (use `install.py` or the launchers), plus the 1.x `/credentials/{slug}/activate` and `GET /sessions/{id}` endpoints.

### Under the hood

- The active key comes from Hermes' `session.info` (`provider`, `credential_hint`); the saved choice is only used to detect drift.
- Session bindings live on the compression lineage root, read through Hermes' public `persistence_assembly` API. That's why 0.23.3 is now the minimum.
- Updates are event-driven (`plugin.bonzai-key-manager.changed`, `gateway.ready`, `session.info`), with one 5-minute safety refresh: 24 calls an hour, down from 180.
- The UI is built from Hermes primitives (`RowButton`, `PanelRowMenu`, `PanelPill`, `PanelSectionLabel`, `StatusDot`). Every Tailwind class is checked against Hermes' compiled CSS.
- The pool migration uses Hermes' public `write_credential_pool(..., removed_ids=...)`, or a locked, re-read atomic write without Hermes' modules. The overlay cleanup regex runs in linear time.
- Private `hermes_cli.auth._*` imports and unused catalog metadata caching are removed. Client shortlist requests run outside the mutation lock.

## Provider 2.11.4 / Key Manager 2.1.4 (2026-12-03)

- Installer locates Hermes' bundled YAML parser from the discovered Hermes source tree, rather than assuming the current Python's `sys.prefix` points there. It also finds the shared runtime when `HERMES_HOME` is profile-scoped.

## Provider 2.11.3 / Key Manager 2.1.3 (2026-12-03)

- Initial installer fallback for missing standalone PyYAML; it did not locate Hermes' YAML module for every system-Python/profile-scoped install.

## Provider 2.11.2 / Key Manager 2.1.2 (2026-11-24)

- Client-key picker groups show the same curated model list as the Bonzai group instead of the full raw catalog, under the key's own label (`Bonzai · <label>`). The list is a snapshot taken with that client's key at each key switch; renaming a key renames its group. Endpoints written by 2.11.0 are upgraded on the next switch. Each client key still appears as its own group until Hermes supports a per-chat credential (see NousResearch/hermes-agent#118285).

## Provider 2.11.1 / Key Manager 2.1.1 (2026-11-20)

- Model picker now leads with the newest three GPT, Claude and Gemini release cohorts from Bonzai's live chat catalog. GPT tracks and Gemini 4 codenames are grouped as variants; Bonzai aliases remain first, and other chat IDs remain selectable after the core vendors.
- Lower background footprint: the Key Manager polls once a minute from the status chip only (was every 5 s and 10 s, doubled while the manager was open) and refetches on window focus. Catalog fetches reuse one verifying TLS context, write the offline cache with the C JSON encoder and cap the catalog response at 4 MB. Key listing skips the migration locks and config deep copy when no legacy pool rows exist. Added `tools/bench_perf.py` and `tests/js/measure_polling.mjs`.

## Provider 2.11.0 / Key Manager 2.1.0 (2026-11-17)

- Fresh installations default to Luna 6.0 (`gpt-6-luna`); existing model selections remain unchanged.
- Key switches preserve the current chat model (configured Hermes default when absent) using stable named client endpoints rather than changing legacy aliases. Explicit default selections display `Selected · iO (Default)` consistently with client selections; neither label claims verified billing identity.

- Client-key switching uses the SDK's `session.model` adapter rather than the retired `config.set model` shape. Tests reproduce the canonical gateway's `use_session_mutation_model` refusal.

- Provider releases sort as integer tuples, including versions such as 6.10.
- Refresh invalidates plugin-local caches; offline catalog and metadata are written atomically and bound to the profile and credential fingerprint. Old unbound caches require one successful online fetch.
- Credential-specific catalog snapshots no longer mutate singleton provider capabilities or leak limits to another profile/key. Request sizing uses declared provider-wide limits and measured static exceptions; dynamic per-credential sizing awaits a credential-aware SDK hook. The provider-scoped Gemini context correction survives catalog updates. Credential-bearing catalog/key-test requests use safe redirect handling.
- Installer preflights configuration before file removal, discovers `.venv`, preserves another provider's model selection, hides key input, and requires a different replacement default key before moving the old key to a client.
- Health checks reject missing keys/entrypoints and stale manifests; launchers preserve installer exit status.
- Key Manager mutations are serialized across read/modify/write, verify alias persistence, roll back a new secret when alias saving fails, reject orphan-secret collisions, and retain distinct legacy keys with identical labels.
- Removing a key selected in a chat is refused. Selecting an unknown or unconfigured client alias is refused. The backend never uses another profile's ambient default key.
- Test dependencies include the current Hermes config-writer dependencies; provider SDK stubs are scoped to each import instead of leaking into other test files.
- Desktop actions check the owning profile at invocation, Save & Use keeps the original chat identity, and key inputs clear on profile change. Rename/Test controls and a real palette-open action reuse the SDK. Stateful React/DOM tests cover rerenders and event cleanup.
- Session status no longer invents an active billing identity from an advisory selection. Owner-routed session information reports inactive/unknown/unverified status; the core API lacks authoritative credential identity.
- Key switches are idle-only. Unexpected deferred selections remain explicitly pending with alias-only local persistence and require idle reselection; stored-session mismatches are rejected. JavaScript behavior dependencies are pinned for reproducible runs.

Configured Hermes fallback chains are not a strict credential pin; the plugin does not change Hermes core or guarantee billing isolation across fallback providers. Verification: 222 tests passed, 1 skipped; live switching confirmed by Maarten in a short session. Windows remains statically tested, not live-tested.

## Bonzai provider 2.10.0

The latest released Bonzai provider is **2.10.0**. Provider and installer changes are included here. The Key Manager backend/dashboard remain at **2.0.0**; no Key Manager UI changes are part of this release. Hermes Desktop core model-picker changes are separate and not included here.

### Fixed

- **Profile secret reads stay fail-closed.** A scoped-secret lookup error no longer triggers an unscoped process-environment fallback. Standalone development still falls back if Hermes' secret-scope module is absent.
- **Client alias collisions are rejected before secrets are written.** Adding a duplicate alias no longer overwrites the existing key or alias configuration.
- **Session-key JSON writes remain atomic.** Added regression coverage for atomic replacement and temporary-file cleanup.

### Changed

- **Compact picker order is version-aware.** Bonzai aliases lead in the requested order. GPT tracks sort numerically, Luna before Sol on a tie. Claude/Gemini/GLM are grouped by subtype/family, newest first. The compact list keeps the latest three recognized releases; it omits GPT-4, O-series, lightweight and unclassified IDs, other duplicates and non-chat endpoints. Only real Bonzai catalog IDs are returned; model IDs and live alias targets are not rewritten or pinned.

### Documentation

- README documents current model filtering, the lack of provider-level non-selectable divider rows, profile-secret safety, installation behavior and a reproducible test command.
- Added a checked-in isolated test dependency list and updated picker/session implementation notes with verified results and remaining limits.

## Earlier Key Manager changes (v2.0.0)

The separate Key Manager package introduced these safety changes. They are not part of provider version 2.10.0.

- **Client keys stay isolated from Bonzai pool rotation.** Client keys are stored as a `.env` secret plus a `model_aliases` entry; Key Manager 2.0 migrates older manual pool rows on first use. An existing alias or hand-edited `.env` value wins over a pool copy.
- **Key switches are checked before recording a binding.** `config.set model <alias> --session` reports rejected and deferred switches accurately.
- **Status warns for removed keys.** Removing a key clears its chat bindings and secret unless another alias shares that secret.
- **Installer avoids corrupting `config.yaml`.** It requires a YAML parser for config edits and uses Hermes' comment-preserving writer when available.
- **`.env` writes are atomic and owner-only (0600)**, recognise `export KEY=` lines, and drop duplicate definitions.
- **Installer and Key Manager derive the same alias name** for a client (`Landal NL` → `landal-nl`) and reject reserved names such as `io`.
- **Model list cache is scoped per key and profile.** A Hermes process serving several profiles does not reuse another profile's catalog. Default secrets are read through Hermes' profile scope.
- **Windows launcher** prefers the `py` launcher over a bare `python`.
- **Gemini 3.7 Flash context metadata** works around historical Bonzai context metadata drift via native Hermes `model_capabilities`.
- **Hermes update compatibility:** Provider installation uses Hermes' native registered-provider resolution on Hermes 0.22.0 and newer; older versions use the compatibility overlay.
- Conservative output-token caps, provider-specific Bonzai/Vertex gateway error classification and scoped dashboard secret reads are covered by tests.

## Notes from earlier provider releases
