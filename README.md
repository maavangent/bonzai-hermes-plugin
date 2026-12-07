# Bonzai for Hermes

Use iO's [Bonzai](https://bonzai.iodigital.com/) models in Hermes, and bill each chat to the right key: your personal iO key or a project key.

| | |
|---|---|
| **Versions** | Provider 2.12.2 · Key Manager 3.1.2 |
| **Requires** | Hermes ≥ 0.23.3 on macOS, Linux or Windows |
| **Contains** | Bonzai model provider, installer, Key Manager (backend + Desktop UI) |

---

## Install in 2 minutes

You need Hermes Desktop ([download](https://hermes-agent.nousresearch.com/)) and a Bonzai API key from [bonzai.iodigital.com](https://bonzai.iodigital.com/).

**No Git (easiest)**

1. [Download the ZIP](https://github.com/maavangent/bonzai-hermes-plugin/archive/refs/heads/main.zip) and unzip it.
2. Double-click the launcher: `Install-Bonzai-Model-Provider.command` (macOS) or `Install-Bonzai-Model-Provider.cmd` (Windows).
3. Choose **Install / Update Bonzai** and paste your key when asked.
4. Quit and reopen Hermes Desktop. If the installer says it could not restart the gateway, run `hermes gateway restart` in a terminal before you reopen.

**With Git**

```bash
# macOS / Linux
git clone https://github.com/maavangent/bonzai-hermes-plugin /tmp/bonzai-plugin && cd /tmp/bonzai-plugin && python3 install.py --interactive && rm -rf /tmp/bonzai-plugin
```

```powershell
# Windows (PowerShell)
git clone https://github.com/maavangent/bonzai-hermes-plugin $env:TEMP\bonzai-plugin; cd $env:TEMP\bonzai-plugin; python install.py --interactive; cd ~; Remove-Item -Recurse -Force $env:TEMP\bonzai-plugin
```

A fresh setup starts on Luna 6.0 (`gpt-6-luna`). If you already picked a model, it stays. Type `/model io` in a chat to switch to Bonzai.

> Never paste API keys into a chat, and blur keys in screenshots.

---

## Pick a key per chat

Next to the model picker sits the **Bonzai key** chip. Click it:

- **The key this chat uses is on top**, with an accent stripe and an **In use** pill. It reads **In use · verified** once Hermes confirms the live credential.
- **Click another row to switch.** Only the focused chat changes, and its model stays the same.
- **⋮ menu per row** (or right-click): **Test key**, **Make personal key**, **Rename**, **Remove**. Your personal key can only be tested.
- **+ Add project key** at the bottom of the list. Tick **Replace current personal key** to make the new key your personal key straight away.

### New chats: use ⌘T (Ctrl+T)

To bill a chat to a project key from its very first message, open it with **⌘T** (Windows/Linux: **Ctrl+T**), then pick the key before you type.

| How you open the chat | Can you pick a key right away? |
|---|---|
| **⌘T / Ctrl+T**, or the **+** in the tab bar | **Yes.** Hermes creates the chat immediately, so the chip works. |
| **⌘N / Ctrl+N**, or **New session** in the sidebar | **No.** This is a draft. Hermes only creates the chat when you send the first message, so the chip shows **New chat** and has nothing to switch yet. |

In a ⌘N draft, the first message follows the model picker: a model from **Bonzai · ACME** bills ACME, plain **Bonzai** bills iO (Personal). After that first message you can switch keys as usual.

Prefer ⌘N? Rebind it in **Settings → Keyboard shortcuts**: give *New session tab* the ⌘N shortcut and remove it from *New session*. Plugins can't change this core shortcut for you.

A notice only appears when something needs your attention:

| Notice | What happened | What to do |
|---|---|---|
| *This chat now runs on iO (Personal), not ACME* | The chat moved off its project key, for example by picking a model from the plain **Bonzai** group | Click **Switch back** |
| *Key mismatch* | The live credential is not the key you chose | Pick the key again, or start a new chat |
| *Duplicate key* | This project key is identical to your personal key (or another project's), so usage lands there | Get a separate key for the project |
| *Pending* | Hermes deferred the switch because the chat was busy | Pick the key again once the chat is idle |
| *Key Manager backend is out of date* (chip: **Restart Hermes**) | Hermes loaded the new UI, but the backend still runs the old Key Manager. Switching then fails with `404: {"detail":"Not Found"}` | Click **Restart backend**, or quit Hermes, run `hermes gateway restart` and reopen |
| *This new chat has not started yet* (chip: **New chat**) | You're in a ⌘N draft | Open the chat with ⌘T instead, or switch after the first message |

You'll also find your keys here:

- **Sidebar:** chats on a project key show the project name on their row, also after auto-compression.
- **Settings → Plugins → Bonzai Keys**, or **Bonzai: Select project key** in `⌘K` / `Ctrl+K`.

### Make a key your personal key

Got a new personal key, or want a project key to become your default? Open its ⋮ menu → **Make personal key** and confirm. Or tick **Replace current personal key** when you add a new key.

- The key becomes **iO (Personal)**: new chats and new turns bill to it.
- Your old personal key is kept as a project key named **iO (previous YYMMDD)**, so you can see when you switched and go back. Remove it once you're sure.
- Chats set to the promoted key move to **iO (Personal)**. Billing doesn't change, it's the same key.
- A chat that's busy at that moment finishes its current turn on the old key.

### Project keys in the model picker

Every project key you've used gets its own picker group, **Bonzai · ACME**, with the same models as **Bonzai**. In a project chat, pick models from that project's group. The plain **Bonzai** group always uses your personal key, so picking from it moves the chat back to iO billing (and shows the drift notice).

Hermes can't yet bind a key to a chat without a separate group ([hermes-agent#118285](https://github.com/NousResearch/hermes-agent/issues/118285)).

---

## Add project keys

Three ways, same result:

1. **In the app:** Bonzai key chip → **+ Add project key**. Use **Test key** in the ⋮ menu to check it with Bonzai.
2. **Setup wizard:** `python install.py --add-alias`, or option 2 in the launcher.
3. **By hand:** store the key, then add an alias to `~/.hermes/config.yaml`.

   ```text
   /env set BONZAI_ACME_API_KEY=<key>
   ```

   ```yaml
   model_aliases:
     acme:
       model: gpt-6-luna   # Luna 6.0
       provider: custom
       base_url: "https://api-v2.bonzai.iodigital.com"
       key_env: BONZAI_ACME_API_KEY
       label: ACME   # optional, shown in the Key Manager
   ```

   Switch with `/model acme`, and back with `/model io`.

---

## Update

Run the installer again. It's safe on an existing install: keys, aliases and your model choice stay.

1. Update Hermes Desktop first (≥ 0.23.3).
2. Get the new version: a fresh ZIP, or `git pull --ff-only` in your checkout.
3. Run the launcher → **Install / Update Bonzai** → **Keep as default iO key**. The installer restarts a running Hermes gateway so the new backend loads.
4. Quit and reopen Hermes Desktop. If the installer couldn't restart the gateway, run `hermes gateway restart` first.
5. Quick test in a short chat: switch personal → project → personal. The model shouldn't change.

**Why the restart matters:** Hermes reloads the Key Manager UI from disk straight away, but the backend keeps the old code until the gateway restarts. Quitting Hermes Desktop alone isn't always enough, because the gateway can keep running in the background. A new UI on an old backend shows *Key Manager backend is out of date* and key switching fails with a 404.

**Broken install?** One command for macOS / Linux:

```bash
tmp_dir="$(mktemp -d)" && git clone --depth 1 https://github.com/maavangent/bonzai-hermes-plugin "$tmp_dir/bonzai-hermes-plugin" && cd "$tmp_dir/bonzai-hermes-plugin" && python3 install.py --interactive; status=$?; rm -rf "$tmp_dir"; exit $status
```

<details>
<summary>What an update cleans up from older versions</summary>

- Project keys from 1.x that sit in Hermes' credential pool move to their own `.env` secret and alias. OAuth rows and other providers are left alone. A pool row holding your personal key is dropped instead of becoming a project key.
- Old Desktop UI copies in profile folders, and a stray `desktop/` folder inside the backend package, are removed.
- A pre-2.12 `HermesOverlay` patch in Hermes' `providers.py` is stripped.

</details>

---

## Check, fix, remove

| Command | What it does |
|---|---|
| `python install.py --check` | Health check: Hermes version, provider, Key Manager, Desktop UI, your key, project keys left in the credential pool, stale copies, outdated files |
| `python install.py` | Install or repair |
| `python install.py --uninstall` | Remove from the current profile. The Desktop UI stays while another profile still uses it |
| `python install.py --interactive` | A menu with all of the above |

Run these with Hermes' own Python (the launchers find it), so `config.yaml` keeps its comments and formatting.

**Known limit:** an HTTP 500 from Bonzai about Vertex credentials is a Bonzai-side configuration problem. The installer can't fix it; contact the Bonzai team.

---

## How it works

<details>
<summary><b>Why project keys never mix</b></summary>

Each project key is its own `.env` secret, referenced by a `model_aliases` entry (for `/model <slug>`) and a named `providers:` endpoint (for per-chat switching in Desktop). Project keys never go into Hermes' credential pool: Hermes rotates pool keys after a rate limit or a rejected key, so a pooled project key could silently bill iO work to a client, or the reverse. `--check` warns if it finds any.

One caveat: an alias is not a hard pin. If you configured a Hermes fallback chain, Hermes can switch provider after an error. Turn fallback off, or use a separate profile, for work that needs strict account separation.

</details>

<details>
<summary><b>How the Key Manager knows which key a chat uses</b></summary>

It reads the live route from Hermes' `session.info`: the `provider` (`bonzai` for your personal key, `custom:bonzai-key-<slug>` for a project key) and, once the agent runs, a masked `credential_hint`. When that hint matches the stored key, the row shows **verified**. The saved choice per chat is only used to spot drift, never as proof.

- **Compression:** auto-compression gives a chat a new segment ID. Bindings are stored on the conversation's lineage root through Hermes' public storage API, so the key follows the chat. Branches, subagent and tool chats keep their own key.
- **Duplicate keys** are compared on the backend; the UI only receives the other key's name.
- **Switching** waits until the chat is idle, and checks that the chat, profile and gateway didn't change mid-request. A chat from another profile is managed from that profile.
- **Updates** arrive through Hermes events (`session.info`, `gateway.ready` and the plugin's own change event). A 5-minute safety refresh catches edits made with the CLI or installer: 24 calls an hour, down from 180.
- **Secrets** stay on the backend. The UI only sees masked keys, and key tests run server-side without echoing the key.

</details>

<details>
<summary><b>Which models you see</b></summary>

The picker follows Bonzai's live catalog:

1. Bonzai aliases first: `bonzai-executor`, `bonzai-analyst`, `bonzai-explorer`, `bonzai-architect`, when present. Bonzai decides where they point.
2. The newest three release cohorts of GPT, Claude (Opus, Sonnet and Haiku separately) and Gemini.
3. Every other chat model, so older versions and new families stay selectable.

Non-chat endpoints, compliance-bypassing IDs, region and date duplicates, and duplicate Claude spellings are filtered out. Model IDs are never renamed. Search with `⌘⇧M` / `Ctrl+Shift+M`.

The catalog is cached in `$HERMES_HOME/bonzai_models_cache.json` per profile and key, so the picker also works offline. After an upgrade, an older cache needs one online fetch.

</details>

<details>
<summary><b>What the installer changes</b></summary>

| Where | What |
|---|---|
| `~/.hermes/plugins/model-providers/bonzai/` | The provider (auto-discovered) |
| `~/.hermes/plugins/bonzai-key-manager/` | Key Manager backend, enabled |
| `~/.hermes/desktop-plugins/bonzai-key-manager/plugin.js` | Desktop UI, shared by all profiles, on by default |
| `config.yaml` | The `io` alias; Bonzai + Luna 6.0 (`gpt-6-luna`) only on a fresh setup |
| `.env` | Your key, written atomically with owner-only permissions |

It respects `HERMES_HOME` (default `~/.hermes`). Invalid config stops the install before any file is replaced.

</details>

---

## For developers

| Path | What |
|---|---|
| `bonzai/__init__.py` | Provider and live model catalog |
| `install.py` | Install, update, check, alias and uninstall |
| `key-manager/dashboard/plugin_api.py` | Key Manager backend (secret-safe API) |
| `key-manager/desktop/plugin.js` | Desktop UI |
| `tests/` | Python and React/DOM tests |
| `docs/plans/` | Design notes and verification evidence |
| `CHANGELOG.md` | Release history |

Run all tests, Python and JavaScript (needs Node.js ≥ 22.12):

```bash
uv run --with-requirements requirements-test.txt --python 3.11 pytest -q
```

- The Desktop tests render the real plugin with React and jsdom against a mocked SDK. Install their dependencies with `npm ci --prefix tests/js`, or let the harness reuse Hermes Desktop's.
- SDK names are checked against your Hermes source. Set `HERMES_SDK_SOURCE` if it isn't at `~/.hermes/hermes-agent`.
- Every Tailwind class in the plugin is checked against Hermes Desktop's compiled CSS, because Tailwind doesn't scan plugin files.
- These are not live Electron or Bonzai tests.

---

MIT © iO Digital / Maarten van Gent
