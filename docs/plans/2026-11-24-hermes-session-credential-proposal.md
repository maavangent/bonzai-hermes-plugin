# Proposal for Hermes: choose the credential per chat, not per picker group

Status: posted 2026-11-24 as https://github.com/NousResearch/hermes-agent/issues/118285#issuecomment-7126490864 (anonymised: no Bonzai or iO names).
Target: comment on NousResearch/hermes-agent#118285 ("Provider scopes"), state `needs-decision`.
Related: #151901 (tracking: one owner for model resolution and credentials), PR #145039 (open, keeps named scopes from collapsing onto one endpoint).

Why a comment and not a new issue: #118285 already asks for multiple named credentials per provider and is waiting for a maintainer decision. A new issue would likely be closed as a duplicate. The useful contribution is a real use case plus one design point that #118285 gets wrong for this case: it proposes showing every scope in the model picker.

---

## Comment text (English, ready to paste)

Adding a production use case, plus one design point for the decision.

**Use case.** We run Hermes against an internal OpenAI-compatible gateway. One endpoint, one model catalog (~150 models), but a separate API key per client, because usage is billed per client. Someone working on three client projects needs three keys, and each conversation has to bill one specific client from start to finish.

**What we do today.** Our plugin creates one `providers:` entry per key (same `api`, its own `key_env`) and switches a chat to it via `session.model` with `provider: custom:<entry>`. Routing works.

**The problem.** Every entry appears as its own group in the model picker, each with the full catalog. Three client keys means the same ~150 models listed four times. The picker now mixes two separate questions: *which model do I want* and *whose account pays for it*. Picking a model from the wrong group silently bills the wrong client. The workarounds don't help:

- `enabled: false` also disables routing, so the chat can no longer use the key.
- Hiding the group under "Edit models…" is per device and easy to undo by accident.
- Shrinking each group to its current model breaks model switching inside that chat.

**Design point.** #118285 proposes surfacing each scope in the picker ("OpenCode Zen (work)" vs "OpenCode Zen (personal)"). For a few personal/work scopes that's fine. Once you have one key per client it doesn't scale, and it ties the credential to the model choice. What we'd prefer:

1. **The credential is a session attribute.** Next to `model` and `provider`, a session stores which credential it uses (a pool entry id or a named scope). Resume keeps it.
2. **The picker shows each endpoint once.** Model choice stays independent of the credential; switching models keeps the session's credential.
3. **One switch, e.g. `session.credential` / `/key <name>`.** Desktop can show it next to the model chip. No pool rotation for a pinned session, since that would move billing to another client.
4. **New chats use the provider's default credential**, as today.

**This also gives per-project keys almost for free.** #138503 asks for a per-project default model route. If the credential is a session attribute, a project can carry a default credential the same way it would carry a default model: new chats in the client's project start on the client's key. That is where wrong-client billing actually happens, when someone forgets to switch. With credentials as picker groups, the project default would have to pick a group, which brings back the same mix-up.

The credential pool seems the natural home: it already stores several labelled keys per provider. The missing piece is a pinned selection per session instead of a rotation strategy. That also fits #151901's direction of one credential owner, rather than credentials embedded in provider entries.

Happy to test a branch against our setup, and to drop our `providers:` workaround once this lands.

---

## Facts this draft relies on (checked against the local Hermes checkout)

- `providers.<name>` entries are listed as separate picker groups with live discovery (`hermes_cli/model_switch_providers.py`, `add_endpoint_row`). Observed locally: the Bonzai group shows 68 models, the per-key group 141.
- `enabled: false` hides an entry from "the picker, `/models`, runtime resolver and doctor" (`hermes_cli/config_providers.py:is_provider_enabled`).
- Pool selection supports `fill_first`, `round_robin`, `random`, `least_used` only (`agent/credential_pool.py`); there is no per-session pin.
- Desktop model visibility is stored client-side per provider/model key (`apps/desktop/src/store/model-visibility.ts`).
