"""Secret-safe backend API for the Bonzai Key Manager dashboard.

Client keys are Hermes direct aliases, never Bonzai credential-pool rows.

A pooled key is a rotation candidate: when the default iO key is rate-limited
or rejected, Hermes rotates to the next pool entry, which silently bills iO
work to a client (and the reverse). A client key therefore lives in exactly one
place: an ``.env`` secret plus a ``model_aliases`` entry whose ``key_env``
points at it. Desktop key switches prepare a named ``providers:`` endpoint
and submit the current model separately via Hermes' canonical session mutation.
Legacy aliases remain available for typed /model commands. Older manual pool
rows are migrated on first use.

Concurrency and profile boundaries matter here: session-key JSON updates use an inter-process file lock and atomic replacement. The Desktop companion routes live model changes to the focused session owner's profile, while this HTTP API deliberately serves only the currently active Hermes profile; it does not proxy requests across profiles.
"""
from __future__ import annotations

import json
import os
import re
import ssl
import tempfile
import threading
from functools import wraps
import urllib.error
import urllib.request
from pathlib import Path

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field, field_validator
from hermes_constants import get_hermes_home

from hermes_cli.auth import _auth_store_lock, _load_auth_store, _save_auth_store
from hermes_cli.config import load_config, remove_env_value, save_config, save_env_value

PROVIDER = "bonzai"
CHECK_URL = "https://api-v2.bonzai.iodigital.com/v1/models"
BONZAI_BASE_URL = "https://api-v2.bonzai.iodigital.com"
API_KEY_ENV_VAR = "BONZAI_API_KEY"
DEFAULT_SLUG = "io"
DEFAULT_LABEL = "iO (Default)"
DEFAULT_CLIENT_MODEL = "gpt-6-luna"
# Names that would shadow the default route or read as the default key.
RESERVED_SLUGS = frozenset({DEFAULT_SLUG, "default", "bonzai", "bonzai-api-key"})
_SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,256}")

router = APIRouter()

_MUTATION_LOCK = threading.RLock()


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
    """Config for paths that never mutate or save it.

    ``load_config()`` deep-copies the full merged defaults on every call, which
    dominated the Key Manager's list/test/select requests. The read-only view
    skips that copy; callers must treat the result (and everything nested in
    it) as immutable. Older Hermes builds without it keep the copying reader.
    """
    try:
        from hermes_cli.config import load_config_readonly
    except ImportError:
        return load_config()
    return load_config_readonly()


def _client_alias(cfg: dict, slug: str) -> dict:
    entry = _alias_view(cfg).get(slug)
    if slug in RESERVED_SLUGS or not _is_bonzai_client_alias(entry):
        raise HTTPException(status_code=404, detail="Client key not found")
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
# Writes
# ---------------------------------------------------------------------------

def _store_secret(env_var: str, api_key: str) -> None:
    """Persist through Hermes' atomic, 0600, scope-aware ``.env`` writer."""
    save_env_value(env_var, api_key)
    if _read_env_file().get(env_var, "").strip() != api_key.strip():
        # save_env_value refuses silently for managed installs/keys.
        raise HTTPException(status_code=409, detail="This Hermes installation does not allow saving that key")


def _save_alias_config(cfg: dict) -> None:
    """Read back aliases so a managed-scope refusal cannot look successful."""
    save_config(cfg)
    if load_config().get("model_aliases", {}) != cfg.get("model_aliases", {}):
        raise HTTPException(status_code=409, detail="This Hermes installation does not allow saving client aliases")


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


def _is_manual(source) -> bool:
    normalized = str(source or "").strip().lower()
    return normalized == "manual" or normalized.startswith("manual:")


def _legacy_slug(row: dict, aliases: dict) -> str:
    """Alias name for a migrated pool row, never colliding with a foreign alias."""
    row_id = str(row.get("id") or "")
    for name, entry in aliases.items():
        if _is_bonzai_client_alias(entry) and entry.get("bonzai_legacy_id") == row_id and row_id:
            return name
    slug = slugify(str(row.get("label") or ""))
    suffix = slugify(str(row.get("id") or "")) or "key"
    if not slug or slug in RESERVED_SLUGS:
        slug = f"client-{suffix}"
    existing = aliases.get(slug)
    if existing is not None and not _is_bonzai_client_alias(existing):
        base = f"{slug}-{suffix}"
        slug = base
        index = 2
        while slug in aliases:
            slug = f"{base}-{index}"
            index += 1
    return slug


def _has_legacy_pool_entries() -> bool:
    """Lock-free probe so the common no-legacy case skips both locks.

    auth.json is replaced atomically, so an unlocked read sees a complete
    snapshot. A row added concurrently is migrated on the next listing; the
    locked migration re-reads the store before changing anything.
    """
    try:
        pools = _load_auth_store().get("credential_pool")
    except Exception:
        return True  # Let the locked path surface the real error.
    rows = pools.get(PROVIDER) if isinstance(pools, dict) else None
    return isinstance(rows, list) and any(isinstance(row, dict) and _is_manual(row.get("source")) for row in rows)


@_serialized_mutation
def migrate_legacy_pool_entries() -> int:
    """Move manual Bonzai pool rows (Key Manager <= 1.x) into aliases.

    Idempotent. An existing alias and ``.env`` value win over the pool copy so
    a key the user edited by hand is never overwritten. The pool rows are only
    dropped after every secret has been written.
    """
    with _auth_store_lock():
        store = _load_auth_store()
        pools = store.get("credential_pool")
        rows = pools.get(PROVIDER) if isinstance(pools, dict) else None
        if not isinstance(rows, list):
            return 0
        manual = [row for row in rows if isinstance(row, dict) and _is_manual(row.get("source"))]
        if not manual:
            return 0

        cfg = load_config()
        aliases = _aliases(cfg)
        env = _read_env_file()
        migrated_slugs: set[str] = set()
        for row in manual:
            api_key = str(row.get("access_token") or "").strip()
            if not api_key:
                continue
            label = str(row.get("label") or "").strip()
            slug = _legacy_slug(row, aliases)
            if slug in migrated_slugs:
                suffix = slugify(str(row.get("id") or "")) or "key"
                base = f"{slug}-{suffix}"
                slug = base
                index = 2
                while slug in aliases:
                    slug = f"{base}-{index}"
                    index += 1
            migrated_slugs.add(slug)
            existing = aliases.get(slug)
            if _is_bonzai_client_alias(existing):
                env_var = str(existing["key_env"]).strip()
                existing.setdefault("label", label or slug)
            else:
                env_var = env_var_for(slug)
                aliases[slug] = _alias_entry(label or slug, env_var, _configured_model(cfg) or DEFAULT_CLIENT_MODEL)
            aliases[slug]["bonzai_legacy_id"] = str(row.get("id") or "")
            if not env.get(env_var, "").strip():
                _store_secret(env_var, api_key)
                env[env_var] = api_key
        _save_alias_config(cfg)

        pools[PROVIDER] = [row for row in rows if not (isinstance(row, dict) and _is_manual(row.get("source")))]
        _save_auth_store(store)
        return len(manual)


# ---------------------------------------------------------------------------
# Routes: keys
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


_TLS_CONTEXT = None


def _endpoint_key(slug: str) -> str:
    return f"bonzai-key-{slug}"


def _is_own_endpoint(entry, env_var: str) -> bool:
    """A ``providers:`` row this plugin wrote for one client key.

    Matched on the routing fields only, so the display name and the model
    list can change between releases without orphaning older rows.
    """
    return (isinstance(entry, dict) and entry.get("api") == BONZAI_BASE_URL
            and entry.get("transport") == "chat_completions"
            and str(entry.get("key_env") or "").strip() == env_var)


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


def _endpoint_entry(slug: str, label: str, env_var: str, models: list[str] | None, model: str) -> dict:
    entry: dict = {"name": f"Bonzai · {label}", "api": BONZAI_BASE_URL,
                   "transport": "chat_completions", "key_env": env_var}
    if models:
        # Pin the picker group to the same curated list as the Bonzai group;
        # keep the chat's current model selectable even if the list omits it.
        entry["models"] = models if model in models else [model, *models]
        entry["discover_models"] = False
    return entry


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
    request = urllib.request.Request(
        CHECK_URL,
        headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
    )
    context = _tls_context()
    try:
        try:
            from hermes_cli.urllib_security import open_credentialed_url
        except ImportError:
            class NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):
                    raise urllib.error.HTTPError(req.full_url, code, "Redirect refused", headers, fp)
            response_handle = urllib.request.build_opener(
                urllib.request.HTTPSHandler(context=context), NoRedirect()
            ).open(request, timeout=10)
        else:
            response_handle = open_credentialed_url(request, timeout=10, ssl_context=context)
        with response_handle as response:
            response.read(1)
            return {"ok": True, "status": int(response.status)}
    except urllib.error.HTTPError as exc:
        # Never include upstream bodies: they are untrusted and may echo secrets.
        return {"ok": False, "status": int(exc.code), "error": str(exc.reason or "Request failed")}
    except (OSError, urllib.error.URLError):
        return {"ok": False, "status": 0, "error": "Unable to reach Bonzai"}


@router.get("/credentials")
def list_credentials() -> dict:
    migrated = migrate_legacy_pool_entries() if _has_legacy_pool_entries() else 0
    cfg = _read_config()
    env = _read_env_file()
    clients = sorted(
        (
            _public_client(slug, entry, env)
            for slug, entry in _alias_view(cfg).items()
            if isinstance(slug, str) and slug not in RESERVED_SLUGS and _is_bonzai_client_alias(entry)
        ),
        key=lambda item: item["label"].lower(),
    )
    return {"credentials": [_public_default(cfg, env), *clients], "migrated": migrated}


@router.post("/credentials", status_code=201)
@_serialized_mutation
def add_credential(request: AddCredentialRequest) -> dict:
    slug = slugify(request.label)
    if not slug:
        raise HTTPException(status_code=422, detail="Use letters or numbers in the client name")
    if slug in RESERVED_SLUGS:
        raise HTTPException(status_code=422, detail=f"“{request.label}” is reserved for the default iO key")
    cfg = load_config()
    if slug in _aliases(cfg):
        raise HTTPException(status_code=409, detail=f"A key or model alias named “{slug}” already exists")
    env_var = env_var_for(slug)
    if env_var in _read_env_file():
        raise HTTPException(status_code=409, detail="A stored key already uses this client name")
    _store_secret(env_var, request.api_key)
    _aliases(cfg)[slug] = _alias_entry(request.label, env_var, request.model or _configured_model(cfg) or DEFAULT_CLIENT_MODEL)
    try:
        _save_alias_config(cfg)
    except BaseException:
        remove_env_value(env_var)
        raise
    return {"credential": _public_client(slug, _aliases(cfg)[slug], _read_env_file())}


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


@router.post("/credentials/{slug}/activate")
def activate_credential(slug: str) -> dict:
    """Return the alias to switch to. Kept for Desktop companions <= 1.x."""
    if slug == DEFAULT_SLUG:
        return {"slug": DEFAULT_SLUG, "label": DEFAULT_LABEL}
    entry = _client_alias(_read_config(), slug)
    return {"slug": slug, "label": str(entry.get("label") or slug)}


class PrepareRouteRequest(_NonBlankModel):
    model: str | None = Field(default=None, min_length=1, max_length=200)


@router.post("/credentials/{slug}/route")
@_serialized_mutation
def prepare_credential_route(slug: str, request: PrepareRouteRequest) -> dict:
    """Prepare a named endpoint without changing any chat or legacy model alias."""
    if not _SLUG_RE.fullmatch(slug) or len(slug) > 100:
        raise HTTPException(status_code=422, detail="Invalid key alias")
    cfg = load_config()
    model = request.model or _configured_model(cfg)
    if not model:
        raise HTTPException(status_code=409, detail="No current or configured Hermes model")
    # Hermes resolves direct aliases before an explicit provider. Without a
    # raw-ID selection contract, refusing a collision is safer than silently
    # switching model or routing to the alias's credential.
    aliases = cfg.get("model_aliases", {})
    if isinstance(aliases, dict) and any(str(name).casefold() == model.casefold() for name in aliases):
        raise HTTPException(status_code=409, detail="A model alias shadows the current model ID. Rename that alias before switching keys to preserve the model.")
    if slug == DEFAULT_SLUG:
        if not _default_key(_read_env_file()):
            raise HTTPException(status_code=409, detail="The default key has no stored value")
        return {"payload": {"model": model, "provider": PROVIDER}}
    entry = _client_alias(cfg, slug)
    env_var = str(entry["key_env"]).strip()
    api_key = _read_env_file().get(env_var, "").strip()
    if not api_key:
        raise HTTPException(status_code=409, detail="This client key has no stored value")
    provider_key = _endpoint_key(slug)
    label = str(entry.get("label") or slug)
    providers = cfg.setdefault("providers", {})
    if not isinstance(providers, dict) or (provider_key in providers and not _is_own_endpoint(providers[provider_key], env_var)):
        raise HTTPException(status_code=409, detail="The client endpoint name is already configured differently")
    provider = _endpoint_entry(slug, label, env_var, _client_models(api_key), model)
    if providers.get(provider_key) != provider:
        providers[provider_key] = provider
        save_config(cfg)
        if load_config().get("providers", {}).get(provider_key) != provider:
            raise HTTPException(status_code=409, detail="This Hermes installation does not allow saving client endpoints")
    return {"payload": {"model": model, "provider": f"custom:{provider_key}"}}


@router.patch("/credentials/{slug}")
@_serialized_mutation
def rename_credential(slug: str, request: RenameCredentialRequest) -> dict:
    """Change the display label only. The alias and its secret keep their
    names, so chats already bound to this key stay bound."""
    if slug == DEFAULT_SLUG:
        raise HTTPException(status_code=403, detail="The default iO key cannot be renamed")
    cfg = load_config()
    entry = _client_alias(cfg, slug)
    entry["label"] = request.label
    providers = cfg.get("providers")
    endpoint = providers.get(_endpoint_key(slug)) if isinstance(providers, dict) else None
    if isinstance(endpoint, dict) and _is_own_endpoint(endpoint, str(entry.get("key_env") or "").strip()):
        endpoint["name"] = f"Bonzai · {request.label}"
    _save_alias_config(cfg)
    return {"credential": _public_client(slug, entry, _read_env_file())}


@router.delete("/credentials/{slug}", status_code=204)
@_serialized_mutation
def remove_credential(slug: str) -> Response:
    if slug == DEFAULT_SLUG:
        raise HTTPException(status_code=403, detail="The default iO key cannot be removed here")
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
    _save_alias_config(cfg)
    if load_config().get("providers", {}) != cfg.get("providers", {}):
        raise HTTPException(status_code=409, detail="Client endpoint removal was refused")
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
    return Response(status_code=204)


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


class SetSessionKeyRequest(BaseModel):
    slug: str


@router.get("/sessions")
def get_all_session_keys() -> dict:
    return {"sessions": _load_session_keys()}


@router.get("/sessions/{session_id}")
def get_session_key(session_id: str) -> dict:
    session_id = _valid_session_id(session_id)
    return {"session_id": session_id, "slug": _load_session_keys().get(session_id, DEFAULT_SLUG)}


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

    def assign(data: dict) -> None:
        data[session_id] = slug
    _update_session_keys(assign)
    return {"session_id": session_id, "slug": slug}
