"""Secret-safe backend API for the Bonzai Key Manager.

Client keys are stored as isolated ``.env`` secrets referenced by a
``model_aliases`` entry (for typed ``/model <slug>`` commands) and a named
``providers:`` endpoint (for Desktop per-chat routing via ``session.model``).
They are never added to Hermes' Bonzai credential pool, so pool rotation can
never silently bill iO work to a client key or vice versa.

Mutations serialize across processes with a profile-scoped lock, verify that
managed Hermes installs did not silently refuse a config or ``.env`` write, and
broadcast ``plugin.bonzai-key-manager.changed`` events so connected Desktop
windows stay in sync without background polling.
"""
from __future__ import annotations

import json
import logging
import os
import re
import ssl
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from functools import wraps
from pathlib import Path

from fastapi import APIRouter, HTTPException, Response
from hermes_cli.config import (
    load_config,
    load_config_readonly,
    remove_env_value,
    save_config,
    save_env_value,
)
from hermes_cli.plugin_events import broadcast_plugin_event
from hermes_cli.urllib_security import open_credentialed_url
from hermes_constants import get_hermes_home
from pydantic import BaseModel, Field, field_validator

PLUGIN_ID = "bonzai-key-manager"
# Must match plugin.yaml, dashboard/manifest.json and BACKEND_VERSION in desktop/plugin.js.
PLUGIN_VERSION = "3.1.2"
PROVIDER = "bonzai"
CHECK_URL = "https://api-v2.bonzai.iodigital.com/v1/models"
BONZAI_BASE_URL = "https://api-v2.bonzai.iodigital.com"
API_KEY_ENV_VAR = "BONZAI_API_KEY"
DEFAULT_SLUG = "io"
DEFAULT_LABEL = "iO (Personal)"
DEFAULT_CLIENT_MODEL = "gpt-6-luna"  # Luna 6.0
# Names that would shadow the default route or read as the default key.
RESERVED_SLUGS = frozenset({DEFAULT_SLUG, "default", "bonzai", "bonzai-api-key"})
_SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,256}")

router = APIRouter()

logger = logging.getLogger(__name__)
_MUTATION_LOCK = threading.RLock()
_TLS_CONTEXT = None
_MAX_LINEAGE_WALK = 100


def _serialized_mutation(function):
    """Serialize complete profile mutations, not just individual file writes."""
    @wraps(function)
    def locked(*args, **kwargs):
        from filelock import FileLock
        home = get_hermes_home()
        home.mkdir(parents=True, exist_ok=True)
        with _MUTATION_LOCK, FileLock(str(home / "bonzai_key_manager.lock")):
            return function(*args, **kwargs)
    return locked


def _emit_changed(kind: str) -> None:
    """Notify connected Desktop clients when running inside the gateway process."""
    if "tui_gateway.server" not in sys.modules:
        return
    try:
        broadcast_plugin_event(PLUGIN_ID, "changed", {"kind": kind})
    except Exception as exc:
        logger.debug("Bonzai Key Manager event broadcast skipped: %s", exc)


# ---------------------------------------------------------------------------
# Naming
# ---------------------------------------------------------------------------

def slugify(label: str) -> str:
    """Alias name for a client label. The installer uses the same rule."""
    slug = re.sub(r"[\s_]+", "-", str(label or "").strip().lower())
    slug = re.sub(r"[^a-z0-9-]", "", slug)
    return re.sub(r"-{2,}", "-", slug).strip("-")


def env_var_for(slug: str) -> str:
    return f"BONZAI_{slug.upper().replace('-', '_')}_API_KEY"


def _endpoint_key(slug: str) -> str:
    return f"bonzai-key-{slug}"


# ---------------------------------------------------------------------------
# Secret-safe reads
# ---------------------------------------------------------------------------

def _read_env_file() -> dict[str, str]:
    """Read this profile's ``.env`` directly.

    Dashboard RPCs can run outside the per-turn secret scope on a multiplexed
    backend, where scope-aware readers fail closed. The file is this profile's
    own secret store, so reading it here is the scoped answer.
    """
    path = get_hermes_home() / ".env"
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def _default_key(env: dict[str, str]) -> str:
    # Only the unnumbered default: enumerating BONZAI_API_KEY_2.. is the
    # profile-scoped read that breaks multiplexed dashboard RPCs.
    return (env.get(API_KEY_ENV_VAR) or "").strip()


def _mask(api_key: str) -> str | None:
    if not api_key:
        return None
    return api_key[:6] + "..." + api_key[-4:] if len(api_key) > 10 else "***"


def _is_bonzai_client_alias(entry) -> bool:
    return (
        isinstance(entry, dict)
        and str(entry.get("provider", "")).strip() == "custom"
        and str(entry.get("base_url", "")).strip().rstrip("/") == BONZAI_BASE_URL
        and bool(re.fullmatch(r"BONZAI_[A-Z0-9_]+_API_KEY", str(entry.get("key_env", "")).strip()))
    )


def _aliases(cfg: dict) -> dict:
    aliases = cfg.get("model_aliases")
    if not isinstance(aliases, dict):
        aliases = {}
        cfg["model_aliases"] = aliases
    return aliases


def _alias_view(cfg: dict) -> dict:
    """Aliases for read-only callers; never writes into ``cfg``."""
    aliases = cfg.get("model_aliases")
    return aliases if isinstance(aliases, dict) else {}


def _read_config() -> dict:
    """Read-only config view for paths that never mutate it."""
    return load_config_readonly()


def _client_alias(cfg: dict, slug: str) -> dict:
    entry = _alias_view(cfg).get(slug)
    if slug in RESERVED_SLUGS or not isinstance(entry, dict) or not _is_bonzai_client_alias(entry):
        raise HTTPException(status_code=404, detail="Client key not found")
    return entry


def _is_own_endpoint(entry, env_var: str) -> bool:
    """A ``providers:`` row this plugin wrote for one client key."""
    return (
        isinstance(entry, dict)
        and entry.get("api") == BONZAI_BASE_URL
        and entry.get("transport") == "chat_completions"
        and str(entry.get("key_env") or "").strip() == env_var
    )


def _configured_model(cfg: dict) -> str:
    block = cfg.get("model")
    return str(block.get("default") or "") if isinstance(block, dict) else str(block or "")


def _alias_entry(label: str, env_var: str, model: str) -> dict:
    return {
        "model": model,
        "provider": "custom",
        "base_url": BONZAI_BASE_URL,
        "key_env": env_var,
        "label": label,
    }


def _endpoint_entry(label: str, env_var: str, models: list[str] | None, model: str) -> dict:
    entry: dict = {
        "name": f"Bonzai · {label}",
        "api": BONZAI_BASE_URL,
        "transport": "chat_completions",
        "key_env": env_var,
    }
    if models:
        # Pin the picker group to the same curated list as the Bonzai group;
        # keep the chat's current model selectable even if the list omits it.
        entry["models"] = models if model in models else [model, *models]
        entry["discover_models"] = False
    return entry


# ---------------------------------------------------------------------------
# Public (secret-free) views
# ---------------------------------------------------------------------------

def _public_default(cfg: dict, env: dict[str, str]) -> dict:
    alias = _alias_view(cfg).get(DEFAULT_SLUG)
    key = _default_key(env)
    return {
        "id": DEFAULT_SLUG,
        "slug": DEFAULT_SLUG,
        "label": DEFAULT_LABEL,
        "kind": "default",
        "model": alias.get("model") if isinstance(alias, dict) else None,
        "masked": _mask(key),
        "configured": bool(key),
        "removable": False,
        "renameable": False,
    }


def _public_client(slug: str, entry: dict, env: dict[str, str]) -> dict:
    # Explicit allow-list: key_env names a secret but is not one.
    key = env.get(str(entry.get("key_env", "")).strip(), "").strip()
    return {
        "id": slug,
        "slug": slug,
        "label": str(entry.get("label") or slug),
        "kind": "client",
        "model": entry.get("model"),
        "masked": _mask(key),
        "configured": bool(key),
        "removable": True,
        "renameable": True,
    }


# ---------------------------------------------------------------------------
# Writes & network probes
# ---------------------------------------------------------------------------

def _store_secret(env_var: str, api_key: str) -> None:
    """Persist through Hermes' atomic, 0600, scope-aware ``.env`` writer."""
    save_env_value(env_var, api_key)
    if _read_env_file().get(env_var, "").strip() != api_key.strip():
        raise HTTPException(status_code=409, detail="This Hermes installation does not allow saving that key")


def _save_config_verified(
    cfg: dict,
    *sections: str,
    detail: str = "This Hermes installation does not allow saving client aliases",
) -> None:
    """Save config and read back once so a managed-scope refusal cannot look successful."""
    save_config(cfg)
    after = load_config()
    for section in sections:
        if after.get(section, {}) != cfg.get(section, {}):
            raise HTTPException(status_code=409, detail=detail)


def _client_models(api_key: str) -> list[str] | None:
    """The provider plugin's curated shortlist for this key, or None.

    Without it Hermes lists the raw catalog for every client group. Any
    failure keeps the endpoint discoverable instead of blocking the switch.
    """
    try:
        from providers import get_provider_profile
        profile = get_provider_profile(PROVIDER)
        shortlist = getattr(profile, "client_shortlist", None)
        models = shortlist(api_key) if callable(shortlist) else None
    except Exception:
        return None
    return list(models) if isinstance(models, list) and models else None


def _tls_context():
    """One verifying TLS context per process; CA loading costs ~12-100 ms."""
    global _TLS_CONTEXT
    if _TLS_CONTEXT is None:
        try:
            import certifi
            context = ssl.create_default_context(cafile=certifi.where())
        except Exception:
            context = ssl.create_default_context()
        _TLS_CONTEXT = context
    return _TLS_CONTEXT


def key_checker(api_key: str) -> dict:
    """Validate a candidate key without persisting or returning it."""
    if _has_control_chars(api_key):
        return {"ok": False, "status": 400, "error": "Invalid API key format"}
    try:
        request = urllib.request.Request(
            CHECK_URL,
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
        )
        with open_credentialed_url(request, timeout=10, ssl_context=_tls_context()) as response:
            response.read(1)
            return {"ok": True, "status": int(response.status)}
    except ValueError:
        return {"ok": False, "status": 400, "error": "Invalid API key format"}
    except urllib.error.HTTPError as exc:
        # Never include upstream bodies: they are untrusted and may echo secrets.
        return {"ok": False, "status": int(exc.code), "error": str(exc.reason or "Request failed")}
    except (OSError, urllib.error.URLError):
        return {"ok": False, "status": 0, "error": "Unable to reach Bonzai"}


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------

class _NonBlankModel(BaseModel):
    @field_validator("*", mode="before")
    @classmethod
    def reject_blank(cls, value):
        if isinstance(value, str):
            value = value.strip()
            if not value:
                raise ValueError("must not be blank")
        return value


def _has_control_chars(value: str) -> bool:
    """Control characters would break .env lines and HTTP headers."""
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


class AddCredentialRequest(_NonBlankModel):
    label: str = Field(min_length=1, max_length=100)
    api_key: str = Field(min_length=1, max_length=8192)
    model: str | None = Field(default=None, max_length=200)


class TestCredentialRequest(_NonBlankModel):
    api_key: str = Field(min_length=1, max_length=8192)


class TestStoredCredentialRequest(_NonBlankModel):
    id: str = Field(min_length=1, max_length=100)


class RenameCredentialRequest(_NonBlankModel):
    label: str = Field(min_length=1, max_length=100)


class PrepareRouteRequest(_NonBlankModel):
    model: str | None = Field(default=None, min_length=1, max_length=200)


class SetSessionKeyRequest(BaseModel):
    slug: str


# ---------------------------------------------------------------------------
# Routes: keys
# ---------------------------------------------------------------------------

@router.get("/version")
def backend_version() -> dict:
    """The version of the code this backend process loaded (not what is on disk)."""
    return {"version": PLUGIN_VERSION}


@router.get("/credentials")
def list_credentials() -> dict:
    cfg = _read_config()
    env = _read_env_file()
    client_aliases = {
        slug: entry
        for slug, entry in _alias_view(cfg).items()
        if isinstance(slug, str) and slug not in RESERVED_SLUGS and _is_bonzai_client_alias(entry)
    }
    clients = sorted(
        (_public_client(slug, entry, env) for slug, entry in client_aliases.items()),
        key=lambda item: item["label"].lower(),
    )
    default = _public_default(cfg, env)
    _mark_shared_keys([default, *clients], {DEFAULT_SLUG: _default_key(env), **{
        slug: env.get(str(entry.get("key_env", "")).strip(), "").strip() for slug, entry in client_aliases.items()
    }})
    return {"credentials": [default, *clients]}


def _mark_shared_keys(items: list[dict], secrets: dict[str, str]) -> None:
    """Flag client entries whose secret equals an earlier entry's (default first).

    Compared server-side on the real values so the UI never has to guess from
    masked strings; only the other entry's slug/label is exposed.
    """
    first_owner: dict[str, dict] = {}
    for item in items:
        secret = secrets.get(item["slug"], "")
        if not secret:
            continue
        owner = first_owner.setdefault(secret, item)
        if owner is not item and item.get("kind") == "client":
            item["same_key_as"] = {"slug": owner["slug"], "label": owner["label"]}


@router.post("/credentials", status_code=201)
@_serialized_mutation
def add_credential(request: AddCredentialRequest) -> dict:
    # Generic message: a validation error must never echo the submitted key.
    if _has_control_chars(request.api_key) or _has_control_chars(request.label):
        raise HTTPException(status_code=422, detail="Project name and key must not contain line breaks or control characters")
    slug = slugify(request.label)
    if not slug:
        raise HTTPException(status_code=422, detail="Use letters or numbers in the project name")
    if slug in RESERVED_SLUGS:
        raise HTTPException(status_code=422, detail=f"“{request.label}” is reserved for the personal iO key")
    cfg = load_config()
    if slug in _aliases(cfg):
        raise HTTPException(status_code=409, detail=f"A key or model alias named “{slug}” already exists")
    env_var = env_var_for(slug)
    if env_var in _read_env_file():
        raise HTTPException(status_code=409, detail="A stored key already uses this project name")
    try:
        _store_secret(env_var, request.api_key)
        _aliases(cfg)[slug] = _alias_entry(request.label, env_var, request.model or _configured_model(cfg) or DEFAULT_CLIENT_MODEL)
        _save_config_verified(cfg, "model_aliases")
    except BaseException:
        # Never leave an orphaned secret that blocks a retry with the same name.
        remove_env_value(env_var)
        raise
    _emit_changed("credentials")
    credential = _public_client(slug, _aliases(cfg)[slug], _read_env_file())
    # Warn, never refuse: a client may legitimately be billed to the same key for now.
    shared = next((item for item in list_credentials()["credentials"] if item["slug"] == slug), {})
    if shared.get("same_key_as"):
        credential["same_key_as"] = shared["same_key_as"]
    return {"credential": credential}


@router.post("/credentials/test")
def test_credential(request: TestCredentialRequest) -> dict:
    return key_checker(request.api_key)


@router.post("/credentials/test-stored")
def test_stored_credential(request: TestStoredCredentialRequest) -> dict:
    """Test an existing key server-side without exposing it to the renderer."""
    env = _read_env_file()
    if request.id == DEFAULT_SLUG:
        api_key = _default_key(env)
    else:
        entry = _client_alias(_read_config(), request.id)
        api_key = env.get(str(entry["key_env"]).strip(), "").strip()
    if not api_key:
        raise HTTPException(status_code=409, detail="This key has no stored value")
    return key_checker(api_key)


def _check_route_model(cfg: dict, requested_model: str | None) -> str:
    model = requested_model or _configured_model(cfg)
    if not model:
        raise HTTPException(status_code=409, detail="No current or configured Hermes model")
    # Hermes resolves direct aliases before an explicit provider. Refusing a
    # collision is safer than silently switching model or billing another key.
    aliases = _alias_view(cfg)
    if any(str(name).casefold() == model.casefold() for name in aliases):
        raise HTTPException(
            status_code=409,
            detail="A model alias shadows the current model ID. Rename that alias before switching keys to preserve the model.",
        )
    return model


@_serialized_mutation
def _persist_client_endpoint(slug: str, requested_model: str | None, models: list[str] | None) -> dict:
    cfg = load_config()
    model = _check_route_model(cfg, requested_model)
    entry = _client_alias(cfg, slug)
    env_var = str(entry["key_env"]).strip()
    if not _read_env_file().get(env_var, "").strip():
        raise HTTPException(status_code=409, detail="This client key has no stored value")
    provider_key = _endpoint_key(slug)
    label = str(entry.get("label") or slug)
    providers = cfg.setdefault("providers", {})
    if not isinstance(providers, dict) or (provider_key in providers and not _is_own_endpoint(providers[provider_key], env_var)):
        raise HTTPException(status_code=409, detail="The client endpoint name is already configured differently")
    provider = _endpoint_entry(label, env_var, models, model)
    if providers.get(provider_key) != provider:
        providers[provider_key] = provider
        _save_config_verified(cfg, "providers", detail="This Hermes installation does not allow saving client endpoints")
    return {"payload": {"model": model, "provider": f"custom:{provider_key}"}}


@router.post("/credentials/{slug}/route")
def prepare_credential_route(slug: str, request: PrepareRouteRequest) -> dict:
    """Prepare a named endpoint without holding the lock across network I/O."""
    if not _SLUG_RE.fullmatch(slug) or len(slug) > 100:
        raise HTTPException(status_code=422, detail="Invalid key alias")
    cfg = _read_config()
    model = _check_route_model(cfg, request.model)
    env = _read_env_file()
    if slug == DEFAULT_SLUG:
        if not _default_key(env):
            raise HTTPException(status_code=409, detail="The default key has no stored value")
        return {"payload": {"model": model, "provider": PROVIDER}}
    entry = _client_alias(cfg, slug)
    env_var = str(entry["key_env"]).strip()
    api_key = env.get(env_var, "").strip()
    if not api_key:
        raise HTTPException(status_code=409, detail="This client key has no stored value")
    # Fetch the curated shortlist outside the cross-process lock so a slow
    # Bonzai /v1/models request never stalls concurrent key mutations.
    models = _client_models(api_key)
    return _persist_client_endpoint(slug, request.model, models)


@router.patch("/credentials/{slug}")
@_serialized_mutation
def rename_credential(slug: str, request: RenameCredentialRequest) -> dict:
    """Change the display label only; alias and secret keep their names."""
    if slug == DEFAULT_SLUG:
        raise HTTPException(status_code=403, detail="The personal iO key cannot be renamed")
    cfg = load_config()
    entry = _client_alias(cfg, slug)
    entry["label"] = request.label
    providers = cfg.get("providers")
    endpoint = providers.get(_endpoint_key(slug)) if isinstance(providers, dict) else None
    sections = ["model_aliases"]
    if isinstance(endpoint, dict) and _is_own_endpoint(endpoint, str(entry.get("key_env") or "").strip()):
        endpoint["name"] = f"Bonzai · {request.label}"
        sections.append("providers")
    _save_config_verified(cfg, *sections)
    _emit_changed("credentials")
    return {"credential": _public_client(slug, entry, _read_env_file())}


@router.delete("/credentials/{slug}", status_code=204)
@_serialized_mutation
def remove_credential(slug: str) -> Response:
    if slug == DEFAULT_SLUG:
        raise HTTPException(status_code=403, detail="The personal iO key cannot be removed here")
    cfg = load_config()
    entry = _client_alias(cfg, slug)
    env_var = str(entry["key_env"]).strip()
    if slug in _load_session_keys().values():
        raise HTTPException(status_code=409, detail="Select another key in every bound chat before removing this key")
    del _aliases(cfg)[slug]
    providers = cfg.get("providers", {})
    provider_key = _endpoint_key(slug)
    if isinstance(providers, dict) and _is_own_endpoint(providers.get(provider_key), env_var):
        del providers[provider_key]
    _save_config_verified(cfg, "model_aliases", "providers", detail="Client endpoint removal was refused")
    still_used = any(
        isinstance(other, dict) and str(other.get("key_env", "")).strip() == env_var
        for other in _aliases(cfg).values()
    ) or any(
        isinstance(other, dict) and str(other.get("key_env") or other.get("api_key_env") or "").strip() == env_var
        for other in (providers.values() if isinstance(providers, dict) else ())
    )
    if not still_used:
        remove_env_value(env_var)
    _forget_sessions_for(slug)
    _emit_changed("credentials")
    return Response(status_code=204)


def _today_yymmdd() -> str:
    import datetime
    return datetime.date.today().strftime("%y%m%d")


def _unique_slug(base: str, taken) -> str:
    slug, n = base, 2
    while slug in taken:
        slug, n = f"{base}-{n}", n + 1
    return slug


@router.post("/credentials/{slug}/promote")
@_serialized_mutation
def promote_credential(slug: str) -> dict:
    """Make a project key the personal iO key.

    The previous personal key is kept as project key "iO (previous YYMMDD)", so
    nothing is lost. The promoted entry disappears from the list; chats bound to
    it are rebound to the personal key. Its picker endpoint is repointed to
    BONZAI_API_KEY instead of deleted: a chat still routed to it keeps working
    (Hermes refuses unknown providers) and bills the same key as before.
    """
    if slug == DEFAULT_SLUG:
        raise HTTPException(status_code=409, detail="This is already the personal key")
    cfg = load_config()
    entry = _client_alias(cfg, slug)
    env_var = str(entry["key_env"]).strip()
    env = _read_env_file()
    new_key = env.get(env_var, "").strip()
    if not new_key:
        raise HTTPException(status_code=409, detail="This project key has no stored value")
    old_key = _default_key(env)
    label = str(entry.get("label") or slug)

    previous_slug = None
    previous_env = None
    aliases = _aliases(cfg)
    if old_key and old_key != new_key:
        # Reuse a project key that already holds the old personal key instead of duplicating it.
        existing = next(
            (s for s, a in aliases.items()
             if s not in RESERVED_SLUGS and s != slug and _is_bonzai_client_alias(a)
             and env.get(str(a.get("key_env", "")).strip(), "").strip() == old_key),
            None,
        )
        if existing:
            previous_slug = existing
        else:
            stamp = _today_yymmdd()
            previous_slug = _unique_slug(f"io-previous-{stamp}", set(aliases) | RESERVED_SLUGS)
            previous_env = env_var_for(previous_slug)
            if previous_env in env:
                raise HTTPException(status_code=409, detail="A stored key already uses the backup name; try again tomorrow or rename it")
            aliases[previous_slug] = _alias_entry(
                f"iO (previous {stamp})", previous_env,
                str(entry.get("model") or _configured_model(cfg) or DEFAULT_CLIENT_MODEL),
            )

    providers = cfg.get("providers")
    endpoint_key = _endpoint_key(slug)
    if isinstance(providers, dict) and _is_own_endpoint(providers.get(endpoint_key), env_var):
        providers[endpoint_key]["key_env"] = API_KEY_ENV_VAR
        providers[endpoint_key]["name"] = f"Bonzai · {label} (now personal)"
    del aliases[slug]

    # Order: back up the old key, write the new personal key, then config. Any failure restores .env.
    try:
        if previous_env:
            _store_secret(previous_env, old_key)
        _store_secret(API_KEY_ENV_VAR, new_key)
        _save_config_verified(cfg, "model_aliases", "providers", detail="This Hermes installation does not allow changing the personal key")
    except BaseException:
        if old_key:
            save_env_value(API_KEY_ENV_VAR, old_key)
        if previous_env:
            remove_env_value(previous_env)
        raise

    still_used = any(
        isinstance(a, dict) and str(a.get("key_env", "")).strip() == env_var for a in aliases.values()
    )
    if not still_used:
        remove_env_value(env_var)

    def rebind(data: dict) -> None:
        for session_id in [sid for sid, value in data.items() if value == slug]:
            data[session_id] = DEFAULT_SLUG
    _update_session_keys(rebind)
    _emit_changed("credentials")
    return {
        "personal": {"label": DEFAULT_LABEL, "masked": _mask(new_key)},
        "previous": {"slug": previous_slug, "label": aliases[previous_slug]["label"] if previous_slug else None},
    }


# ---------------------------------------------------------------------------
# Routes: per-chat key selection
# ---------------------------------------------------------------------------

def _session_keys_path() -> Path:
    return get_hermes_home() / "bonzai_session_keys.json"


def _session_keys_lock():
    """Cross-process lock for the small session assignment store."""
    from filelock import FileLock
    return FileLock(str(_session_keys_path()) + ".lock")


def _atomic_write_json(path: Path, data: dict) -> None:
    store_bytes = json.dumps(data, indent=2).encode("utf-8") + b"\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(store_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def _load_session_keys() -> dict[str, str]:
    path = _session_keys_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        session_id: slug
        for session_id, slug in data.items()
        if isinstance(session_id, str) and isinstance(slug, str)
    }


def _update_session_keys(mutate) -> None:
    with _session_keys_lock():
        data = _load_session_keys()
        mutate(data)
        _atomic_write_json(_session_keys_path(), data)


def _forget_sessions_for(slug: str) -> None:
    def drop(data: dict) -> None:
        for session_id in [sid for sid, value in data.items() if value == slug]:
            del data[session_id]
    _update_session_keys(drop)


def _valid_session_id(session_id: str) -> str:
    session_id = session_id.strip()
    if not _SESSION_ID_RE.fullmatch(session_id):
        raise HTTPException(status_code=422, detail="Invalid session id")
    return session_id


class _Lineage:
    """Compression lineage through Hermes' public storage interface.

    ``persistence_assembly`` is the supported read door for plugin backends; it
    applies Hermes' own continuation rules, so branch, delegate, reset and tool
    children are never merged into their parent's binding. Without a store
    (fresh profile, unreadable DB) every id is its own root.
    """

    def __init__(self) -> None:
        self._store = None
        self._handle = None

    def __enter__(self) -> "_Lineage":
        try:
            from persistence_assembly import open_persistence_reader, profile_scope
            home = get_hermes_home()
            if (home / "state.db").is_file():
                self._handle = open_persistence_reader(profile_scope(home=home).profile_dir, patience_s=0.5)
                self._store = self._handle.__enter__()
        except Exception as exc:
            logger.debug("Bonzai Key Manager lineage lookup unavailable: %s", exc)
            self._handle = self._store = None
        return self

    def __exit__(self, *exc) -> None:
        if self._handle is not None:
            try:
                self._handle.__exit__(None, None, None)
            except Exception:
                pass

    def root(self, session_id: str) -> str:
        if self._store is None:
            return session_id
        try:
            chain = self._store.lineage.lineage(session_id)
        except Exception:
            return session_id
        return str(chain[0]) if chain else session_id

    def descendants(self, root_id: str) -> list[str]:
        """Continuation ids after ``root_id`` (root excluded)."""
        if self._store is None:
            return []
        try:
            chain = self._store.lineage.chain(root_id)
        except Exception:
            return []
        return [str(sid) for sid in chain[1:]][:_MAX_LINEAGE_WALK]


def _canonical_session_keys(raw: dict[str, str], lineage: _Lineage) -> dict[str, str]:
    """Collapse stored bindings onto lineage roots.

    Old (pre-3.0) bindings may sit under a compression tip. A root entry is
    authoritative; among tip-only entries for one lineage the last written
    one (dict order is write order) wins.
    """
    from_root: dict[str, str] = {}
    from_tip: dict[str, str] = {}
    for sid, slug in raw.items():
        root_id = lineage.root(sid)
        (from_root if root_id == sid else from_tip)[root_id] = slug
    return {**from_tip, **from_root}


@router.get("/sessions")
def get_all_session_keys() -> dict:
    with _Lineage() as lineage:
        sessions = _canonical_session_keys(_load_session_keys(), lineage)
        aliases = {
            tip: root_id
            for root_id in sessions
            for tip in lineage.descendants(root_id)
        }
    return {"sessions": sessions, "lineage": aliases}


class LineageRequest(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=20)


@router.post("/lineage")
def resolve_lineage(request: LineageRequest) -> dict:
    """Lineage roots for a few ids (read-only), for chats that have no binding yet."""
    ids = [_valid_session_id(sid) for sid in request.ids]
    with _Lineage() as lineage:
        return {"roots": {sid: lineage.root(sid) for sid in ids}}


@router.post("/sessions/{session_id}")
@_serialized_mutation
def set_session_key(session_id: str, request: SetSessionKeyRequest) -> dict:
    session_id = _valid_session_id(session_id)
    slug = request.slug.strip().lower()
    if len(slug) > 100 or not _SLUG_RE.fullmatch(slug):
        raise HTTPException(status_code=422, detail="Invalid key alias")
    if slug != DEFAULT_SLUG:
        entry = _client_alias(_read_config(), slug)
        if not _read_env_file().get(str(entry["key_env"]).strip(), "").strip():
            raise HTTPException(status_code=409, detail="This client key has no stored value")

    with _Lineage() as lineage:
        root_id = lineage.root(session_id)

        def assign(data: dict) -> None:
            # One binding per conversation: drop every entry of this lineage
            # (including pre-3.0 tip entries) before writing the root.
            for sid in [sid for sid in data if sid == root_id or lineage.root(sid) == root_id]:
                del data[sid]
            data[root_id] = slug

        _update_session_keys(assign)
    _emit_changed("sessions")
    return {"session_id": root_id, "slug": slug}
