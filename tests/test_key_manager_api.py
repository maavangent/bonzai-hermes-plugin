from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient


REPO = Path(__file__).resolve().parents[1]
HERMES_SOURCE = Path.home() / ".hermes" / "hermes-agent"
API_PATH = REPO / "key-manager" / "dashboard" / "plugin_api.py"
BONZAI_URL = "https://api-v2.bonzai.iodigital.com"


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("BONZAI_API_KEY", "env-super-secret")
    (tmp_path / ".env").write_text("BONZAI_API_KEY=env-super-secret\n")
    (tmp_path / ".env").chmod(0o600)
    before = set(os.environ)
    sys.path.insert(0, str(HERMES_SOURCE))
    try:
        spec = importlib.util.spec_from_file_location("bonzai_key_manager_api", API_PATH)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        app = FastAPI()
        app.include_router(module.router)
        yield module, TestClient(app), tmp_path
    finally:
        sys.path.remove(str(HERMES_SOURCE))
        sys.modules.pop("bonzai_key_manager_api", None)
        # save_env_value publishes to os.environ; keep tests independent.
        for name in set(os.environ) - before:
            os.environ.pop(name, None)


def _config(home: Path) -> dict:
    path = home / "config.yaml"
    return (yaml.safe_load(path.read_text()) or {}) if path.is_file() else {}


def _env(home: Path) -> str:
    path = home / ".env"
    return path.read_text() if path.is_file() else ""


def _pool_rows(home: Path) -> list:
    path = home / "auth.json"
    if not path.is_file():
        return []
    return json.loads(path.read_text()).get("credential_pool", {}).get("bonzai", [])


def test_version_reports_the_loaded_backend(api):
    module, client, _ = api
    assert client.get("/version").json() == {"version": module.PLUGIN_VERSION}


def test_list_returns_secret_free_default_key(api):
    _module, client, _home = api

    payload = client.get("/credentials").json()

    assert payload["credentials"] == [{
        "id": "io",
        "slug": "io",
        "label": "iO (Personal)",
        "kind": "default",
        "model": None,
        "masked": "env-su...cret",
        "configured": True,
        "removable": False,
        "renameable": False,
    }]
    assert "env-super-secret" not in json.dumps(payload)


def test_added_client_key_is_an_alias_and_never_a_pool_candidate(api):
    """Billing invariant: pool rotation must never reach a client key."""
    _module, client, home = api

    response = client.post("/credentials", json={"label": "Landal NL", "api_key": "landal-super-secret"})

    assert response.status_code == 201
    credential = response.json()["credential"]
    assert credential["slug"] == "landal-nl"
    assert credential["label"] == "Landal NL"
    assert "landal-super-secret" not in response.text
    assert _config(home)["model_aliases"]["landal-nl"] == {
        "model": "gpt-6-luna",
        "provider": "custom",
        "base_url": BONZAI_URL,
        "key_env": "BONZAI_LANDAL_NL_API_KEY",
        "label": "Landal NL",
    }
    assert "BONZAI_LANDAL_NL_API_KEY=landal-super-secret" in _env(home)
    assert _pool_rows(home) == []

    # Register the real provider so Hermes seeds its pool exactly as at runtime,
    # then prove a rate-limited default key has nothing to rotate onto.
    sys.path.insert(0, str(REPO))
    try:
        sys.modules.pop("bonzai", None)
        import bonzai  # noqa: F401
        from hermes_cli.auth import PROVIDER_REGISTRY, ProviderConfig
        PROVIDER_REGISTRY.setdefault("bonzai", ProviderConfig(
            id="bonzai", name="Bonzai", auth_type="api_key",
            inference_base_url=BONZAI_URL + "/", api_key_env_vars=("BONZAI_API_KEY",),
        ))
        from agent.credential_pool import load_pool
        pool = load_pool("bonzai")
        assert [entry.runtime_api_key for entry in pool.entries()] == ["env-super-secret"]
        assert pool.select().runtime_api_key == "env-super-secret"
        assert pool.mark_exhausted_and_rotate(status_code=429) is None
    finally:
        sys.path.remove(str(REPO))
        sys.modules.pop("bonzai", None)


def test_prepare_route_preserves_model_and_legacy_alias(api):
    _module, client, home = api
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-super-secret", "model": "legacy-model"})
    aliases = _config(home)["model_aliases"]
    response = client.post("/credentials/landal/route", json={"model": "gpt-6.1-sol"})
    assert response.status_code == 200
    assert response.json() == {"payload": {"model": "gpt-6.1-sol", "provider": "custom:bonzai-key-landal"}}
    assert _config(home)["model_aliases"] == aliases
    # No provider plugin in this isolated home: the endpoint stays discoverable.
    assert _config(home)["providers"]["bonzai-key-landal"] == {
        "name": "Bonzai · Landal", "api": BONZAI_URL,
        "transport": "chat_completions", "key_env": "BONZAI_LANDAL_API_KEY",
    }
    assert "landal-super-secret" not in response.text


def test_client_group_pins_the_curated_shortlist(api, monkeypatch):
    module, client, home = api
    seen = []
    monkeypatch.setattr(module, "_client_models", lambda key: seen.append(key) or ["gpt-6-luna", "claude-opus-5"])
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-super-secret"})
    assert client.post("/credentials/landal/route", json={"model": "claude-opus-5"}).status_code == 200
    endpoint = _config(home)["providers"]["bonzai-key-landal"]
    assert endpoint["models"] == ["gpt-6-luna", "claude-opus-5"]
    assert endpoint["discover_models"] is False
    assert seen == ["landal-super-secret"]  # the client's own key, not the default


def test_client_group_keeps_the_current_model_selectable(api, monkeypatch):
    module, client, home = api
    monkeypatch.setattr(module, "_client_models", lambda _key: ["gpt-6-luna"])
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-super-secret"})
    client.post("/credentials/landal/route", json={"model": "glm-5"})
    assert _config(home)["providers"]["bonzai-key-landal"]["models"] == ["glm-5", "gpt-6-luna"]


def test_unchanged_route_does_not_rewrite_config(api, monkeypatch):
    module, client, home = api
    monkeypatch.setattr(module, "_client_models", lambda _key: ["gpt-6-luna"])
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-super-secret"})
    client.post("/credentials/landal/route", json={"model": "gpt-6-luna"})
    writes = []
    monkeypatch.setattr(module, "save_config", lambda cfg: writes.append(cfg))
    assert client.post("/credentials/landal/route", json={"model": "gpt-6-luna"}).status_code == 200
    assert writes == []


def test_route_upgrades_an_endpoint_written_by_2_11_0(api, monkeypatch):
    module, client, home = api
    monkeypatch.setattr(module, "_client_models", lambda _key: ["gpt-6-luna"])
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-super-secret"})
    cfg = _config(home)
    cfg["providers"] = {"bonzai-key-landal": {"name": "Bonzai key · landal", "api": BONZAI_URL,
                                              "transport": "chat_completions", "key_env": "BONZAI_LANDAL_API_KEY"}}
    (home / "config.yaml").write_text(yaml.safe_dump(cfg))
    assert client.post("/credentials/landal/route", json={"model": "gpt-6-luna"}).status_code == 200
    endpoint = _config(home)["providers"]["bonzai-key-landal"]
    assert endpoint["name"] == "Bonzai · Landal" and endpoint["models"] == ["gpt-6-luna"]


def test_rename_updates_the_picker_group_name(api, monkeypatch):
    module, client, home = api
    monkeypatch.setattr(module, "_client_models", lambda _key: None)
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-super-secret"})
    client.post("/credentials/landal/route", json={"model": "gpt-6-luna"})
    assert client.patch("/credentials/landal", json={"label": "Landal NL"}).status_code == 200
    assert _config(home)["providers"]["bonzai-key-landal"]["name"] == "Bonzai · Landal NL"


def test_client_models_uses_the_registered_bonzai_profile(api, monkeypatch):
    module, _client, _home = api
    calls = []

    class Profile:
        def client_shortlist(self, key):
            calls.append(key)
            return ["gpt-6-luna"]

    providers = __import__("types").ModuleType("providers")
    providers.get_provider_profile = lambda name: Profile() if name == "bonzai" else None
    monkeypatch.setitem(sys.modules, "providers", providers)
    assert module._client_models("client-key") == ["gpt-6-luna"]
    providers.get_provider_profile = lambda name: (_ for _ in ()).throw(RuntimeError("no registry"))
    assert module._client_models("client-key") is None
    assert calls == ["client-key"]


def test_pinned_client_group_renders_the_shortlist_in_the_real_picker(api, monkeypatch):
    """Hermes' own picker builder must show the pinned list and never probe the full catalog."""
    module, client, home = api
    monkeypatch.setattr(module, "_client_models", lambda _key: ["gpt-6-luna", "claude-opus-5"])
    client.post("/credentials", json={"label": "Landal", "api_key": "synthetic-landal-key"})
    client.post("/credentials/landal/route", json={"model": "gpt-6-luna"})
    import subprocess
    python = HERMES_SOURCE / ".venv/bin/python"
    if not python.exists():
        pytest.skip("Actual Hermes interpreter unavailable")
    script = '''
import json, os
from pathlib import Path
import yaml
from hermes_cli import model_switch_providers as msp
probes = []
def fake_probe(api_key, api_url, *args, **kwargs):
    probes.append(api_url)
    return ["raw-catalog-model"]
msp._fetch_picker_live_models = fake_probe
cfg = yaml.safe_load((Path(os.environ["HERMES_HOME"]) / "config.yaml").read_text())
from hermes_cli.config import get_compatible_custom_providers
rows = msp.list_authenticated_providers(
    current_provider="bonzai", user_providers=cfg["providers"],
    custom_providers=get_compatible_custom_providers(cfg), probe_custom_providers=True, for_picker=True)
row = next(r for r in rows if r["slug"] == "bonzai-key-landal")
print(json.dumps({"name": row["name"], "models": row["models"], "probes": probes}))
'''
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(home), "HERMES_HOME": str(home),
           "PYTHONPATH": str(HERMES_SOURCE), "BONZAI_LANDAL_API_KEY": "synthetic-landal-key"}
    run = subprocess.run([str(python), "-c", script], env=env, capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr[-2000:]
    row = json.loads(run.stdout.strip().splitlines()[-1])
    # A probe would replace the pinned list with the raw catalog (measured on 0.23.3).
    assert row == {"name": "Bonzai · Landal", "models": ["gpt-6-luna", "claude-opus-5"], "probes": []}


@pytest.mark.parametrize("slug", ["io", "landal"])
def test_route_without_current_model_uses_configured_default(api, slug):
    _module, client, home = api
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-super-secret"})
    cfg = _config(home)
    cfg["model"] = {"default": "gpt-6-luna", "provider": "bonzai"}
    (home / "config.yaml").write_text(yaml.safe_dump(cfg))
    response = client.post(f"/credentials/{slug}/route", json={})
    assert response.status_code == 200
    assert response.json()["payload"] == {
        "model": "gpt-6-luna", "provider": "bonzai" if slug == "io" else "custom:bonzai-key-landal",
    }


@pytest.mark.parametrize("slug", ["io", "landal"])
def test_route_refuses_raw_model_alias_collision_without_changing_config(api, slug):
    _module, client, home = api
    client.post("/credentials", json={"label": "Landal", "api_key": "synthetic-client"})
    cfg = _config(home)
    cfg["model_aliases"]["gpt-6.1-sol"] = {"model": "different-model", "provider": "bonzai"}
    (home / "config.yaml").write_text(yaml.safe_dump(cfg))
    before = (home / "config.yaml").read_bytes()
    response = client.post(f"/credentials/{slug}/route", json={"model": "gpt-6.1-sol"})
    assert response.status_code == 409
    assert "alias" in response.json()["detail"]
    assert (home / "config.yaml").read_bytes() == before


def test_new_client_legacy_alias_uses_configured_model(api):
    _module, client, home = api
    (home / "config.yaml").write_text(yaml.safe_dump({"model": {"default": "gpt-6.1-sol", "provider": "bonzai"}}))
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-super-secret"})
    assert _config(home)["model_aliases"]["landal"]["model"] == "gpt-6.1-sol"


def test_remove_cleans_only_its_prepared_endpoint(api):
    _module, client, home = api
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-super-secret"})
    client.post("/credentials/landal/route", json={"model": "gpt-6-luna"})
    assert client.delete("/credentials/landal").status_code == 204
    assert "bonzai-key-landal" not in _config(home).get("providers", {})


@pytest.mark.parametrize("fault", ["foreign", "refused", "missing-key"])
def test_route_preparation_fails_closed(api, monkeypatch, fault):
    module, client, home = api
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-super-secret"})
    cfg = _config(home)
    if fault == "foreign":
        cfg["providers"] = {"bonzai-key-landal": {"api": "https://example.invalid"}}
        (home / "config.yaml").write_text(yaml.safe_dump(cfg))
    elif fault == "refused":
        monkeypatch.setattr(module, "save_config", lambda cfg: None)
    else:
        (home / ".env").write_text("")
    response = client.post("/credentials/landal/route", json={"model": "gpt-6-luna"})
    assert response.status_code == 409
    assert client.get("/sessions").json()["sessions"] == {}


def test_remove_retains_secret_referenced_by_foreign_endpoint(api):
    _module, client, home = api
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-super-secret"})
    cfg = _config(home)
    cfg["providers"] = {"hand-edited": {"api": BONZAI_URL, "key_env": "BONZAI_LANDAL_API_KEY"}}
    (home / "config.yaml").write_text(yaml.safe_dump(cfg))
    assert client.delete("/credentials/landal").status_code == 204
    assert "BONZAI_LANDAL_API_KEY=landal-super-secret" in _env(home)


def test_prepared_named_endpoint_resolves_with_real_hermes_runtime(api):
    """Run the actual Hermes interpreter/resolver in an isolated synthetic home."""
    _module, client, home = api
    client.post("/credentials", json={"label": "Landal", "api_key": "synthetic-landal-key"})
    payload = client.post("/credentials/landal/route", json={"model": "gpt-6.1-sol"}).json()["payload"]
    import subprocess
    python = HERMES_SOURCE / ".venv/bin/python"
    if not python.exists():
        pytest.skip("Actual Hermes interpreter unavailable")
    script = '''
import json, os
from pathlib import Path
import yaml
from hermes_cli.providers import resolve_provider_full
from hermes_cli.runtime_provider import frozen_runtime_config, resolve_runtime_provider
from hermes_cli.model_switch import switch_model, apply_model_selection
from hermes_cli import models_validate
cfg = yaml.safe_load((Path(os.environ['HERMES_HOME']) / 'config.yaml').read_text())
payload = json.loads(os.environ['TEST_PICK'])
from hermes_cli.config import get_compatible_custom_providers
custom = get_compatible_custom_providers(cfg)
pdef = resolve_provider_full(payload['provider'], cfg['providers'], custom)
assert pdef is not None, 'named provider missing'
assert pdef.source == 'user-config', pdef
# The external catalog/probe is the only substituted boundary: no network.
def validate(model, provider, **kwargs):
    assert model == payload['model']
    assert kwargs['api_key'] == 'synthetic-landal-key'
    assert kwargs['base_url'] == 'https://api-v2.bonzai.iodigital.com'
    return {'accepted': True, 'persist': True, 'recognized': True}
models_validate.validate_requested_model = validate
with frozen_runtime_config(cfg):
    runtime = resolve_runtime_provider(requested=payload['provider'], target_model=payload['model'])
    assert runtime['api_key'] == 'synthetic-landal-key'
    assert runtime['base_url'] == 'https://api-v2.bonzai.iodigital.com'
    result = switch_model(payload['model'], current_provider='custom:another-key',
                          current_model=payload['model'], current_api_key='synthetic-other-key',
                          current_base_url=runtime['base_url'], explicit_provider=payload['provider'],
                          user_providers=cfg['providers'], custom_providers=custom)
    assert result.success, result.message
    assert result.new_model == payload['model'] and result.api_key == 'synthetic-landal-key'
    selection = apply_model_selection({'default': payload['model'], 'provider':'custom:another-key',
                                      'api_key':'synthetic-other-key', 'key_env':'OTHER_KEY'}, result)
    assert selection['provider'] == payload['provider']
    assert 'api_key' not in selection and 'key_env' not in selection
print('real Hermes named-provider resolver and canonical switch passed; model preserved, old key cleared')
'''
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(home), "HERMES_HOME": str(home),
           "PYTHONPATH": str(HERMES_SOURCE), "TEST_PICK": json.dumps(payload),
           "BONZAI_LANDAL_API_KEY": "synthetic-landal-key"}
    run = subprocess.run([str(python), "-c", script], env=env, capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    assert 'canonical switch passed' in run.stdout


def test_env_file_stays_private(api):
    _module, client, home = api
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-super-secret"})
    assert (home / ".env").stat().st_mode & 0o077 == 0


def test_added_key_resolves_through_hermes_alias_switch(api):
    """E2E through Hermes' own resolver: /model <alias> carries the alias key."""
    _module, client, _home = api
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-super-secret"})

    from hermes_cli import model_switch
    model_switch.DIRECT_ALIASES.clear()
    model_switch._ensure_direct_aliases()
    alias = model_switch.DIRECT_ALIASES["landal"]

    assert alias.base_url == BONZAI_URL
    assert model_switch.direct_alias_api_key(alias) == "landal-super-secret"


@pytest.mark.parametrize("label", ["iO", "Default", "io", "Bonzai API key", "!!!"])
def test_add_rejects_reserved_or_empty_names(api, label):
    _module, client, home = api
    assert client.post("/credentials", json={"label": label, "api_key": "k"}).status_code == 422
    assert _config(home).get("model_aliases", {}) == {}


def test_add_refuses_to_overwrite_an_existing_alias(api):
    _module, client, home = api
    (home / "config.yaml").write_text(yaml.safe_dump({
        "model_aliases": {"landal": {"model": "llama3", "provider": "custom", "base_url": "http://localhost:11434"}},
    }))

    response = client.post("/credentials", json={"label": "Landal", "api_key": "landal-super-secret"})

    assert response.status_code == 409
    assert _config(home)["model_aliases"]["landal"]["base_url"] == "http://localhost:11434"
    assert "landal-super-secret" not in _env(home)


@pytest.mark.parametrize("body", [
    {"label": "", "api_key": "valid"},
    {"label": "Work", "api_key": ""},
    {"label": "Work", "api_key": "  "},
])
def test_add_rejects_invalid_input(api, body):
    _module, client, _home = api
    assert client.post("/credentials", json=body).status_code == 422


def test_list_shows_only_bonzai_client_aliases(api):
    _module, client, home = api
    (home / "config.yaml").write_text(yaml.safe_dump({
        "model_aliases": {
            "io": {"model": "claude-sonnet-5", "provider": "bonzai"},
            "local": {"model": "llama3", "provider": "custom", "base_url": "http://localhost:11434"},
            "heineken": {
                "model": "claude-sonnet-5", "provider": "custom",
                "base_url": BONZAI_URL + "/", "key_env": "BONZAI_HEINEKEN_API_KEY",
            },
        },
    }))

    rows = client.get("/credentials").json()["credentials"]

    assert [row["slug"] for row in rows] == ["io", "heineken"]
    assert rows[0]["model"] == "claude-sonnet-5"
    assert rows[1] == {
        "id": "heineken", "slug": "heineken", "label": "heineken", "kind": "client",
        "model": "claude-sonnet-5", "masked": None, "configured": False,
        "removable": True, "renameable": True,
    }


def test_rename_changes_label_but_keeps_alias_and_secret(api):
    _module, client, home = api
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-super-secret"})
    client.post("/sessions/chat-1", json={"slug": "landal"})

    response = client.patch("/credentials/landal", json={"label": "Landal Parks"})

    assert response.status_code == 200
    assert response.json()["credential"]["label"] == "Landal Parks"
    alias = _config(home)["model_aliases"]["landal"]
    assert alias["label"] == "Landal Parks"
    assert alias["key_env"] == "BONZAI_LANDAL_API_KEY"
    assert client.get("/sessions").json()["sessions"]["chat-1"] == "landal"
    assert client.patch("/credentials/landal", json={"label": "  "}).status_code == 422


def test_remove_refuses_a_key_bound_to_another_chat(api):
    _module, client, home = api
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-super-secret"})
    client.post("/sessions/chat-1", json={"slug": "landal"})

    response = client.delete("/credentials/landal")
    assert response.status_code == 409
    assert "chat" in response.json()["detail"]
    assert "landal" in _config(home)["model_aliases"]
    assert "landal-super-secret" in _env(home)
    assert client.get("/sessions").json()["sessions"]["chat-1"] == "landal"


def test_remove_unbound_key_deletes_alias_and_secret(api):
    _module, client, home = api
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-super-secret"})
    assert client.delete("/credentials/landal").status_code == 204
    assert "landal" not in _config(home)["model_aliases"]
    assert "landal-super-secret" not in _env(home)


def test_default_does_not_read_another_profiles_ambient_key(api):
    _module, client, home = api
    (home / ".env").unlink()
    row = client.get("/credentials").json()["credentials"][0]
    assert row["configured"] is False
    assert row["masked"] is None
    assert client.post("/credentials/test-stored", json={"id": "io"}).status_code == 409


def test_remove_keeps_a_secret_that_another_alias_still_uses(api):
    _module, client, home = api
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-super-secret"})
    cfg = _config(home)
    cfg["model_aliases"]["landal-opus"] = dict(cfg["model_aliases"]["landal"], model="claude-opus-5-5")
    (home / "config.yaml").write_text(yaml.safe_dump(cfg))

    assert client.delete("/credentials/landal").status_code == 204
    assert "BONZAI_LANDAL_API_KEY=landal-super-secret" in _env(home)


def test_default_key_and_foreign_aliases_are_protected(api):
    _module, client, home = api
    (home / "config.yaml").write_text(yaml.safe_dump({
        "model_aliases": {"local": {"model": "llama3", "provider": "custom", "base_url": "http://localhost:11434"}},
    }))

    assert client.patch("/credentials/io", json={"label": "Nope"}).status_code == 403
    assert client.delete("/credentials/io").status_code == 403
    assert client.delete("/credentials/local").status_code == 404
    assert client.patch("/credentials/missing", json={"label": "Valid"}).status_code == 404
    assert "local" in _config(home)["model_aliases"]


def test_test_key_uses_injected_checker_without_persisting(api, monkeypatch):
    module, client, home = api
    calls = []
    monkeypatch.setattr(module, "key_checker", lambda key: calls.append(key) or {"ok": True, "status": 200})

    response = client.post("/credentials/test", json={"api_key": "candidate-super-secret"})

    assert response.json() == {"ok": True, "status": 200}
    assert calls == ["candidate-super-secret"]
    assert "candidate-super-secret" not in _env(home)


def test_test_key_reports_upstream_failure_without_leaking_key(api, monkeypatch):
    module, client, _home = api
    monkeypatch.setattr(module, "key_checker", lambda _key: {"ok": False, "status": 401, "error": "Unauthorized"})

    response = client.post("/credentials/test", json={"api_key": "bad-super-secret"})

    assert response.json() == {"ok": False, "status": 401, "error": "Unauthorized"}
    assert "bad-super-secret" not in response.text


def test_stored_keys_are_tested_server_side(api, monkeypatch):
    module, client, _home = api
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-super-secret"})
    calls = []
    monkeypatch.setattr(module, "key_checker", lambda key: calls.append(key) or {"ok": True, "status": 200})

    assert client.post("/credentials/test-stored", json={"id": "landal"}).json() == {"ok": True, "status": 200}
    assert client.post("/credentials/test-stored", json={"id": "io"}).status_code == 200
    assert client.post("/credentials/test-stored", json={"id": "missing"}).status_code == 404
    assert calls == ["landal-super-secret", "env-super-secret"]


def test_session_key_assignments_can_be_read_and_set(api):
    _module, client, _home = api
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-secret"})

    assert client.get("/sessions").json()["sessions"] == {}
    assert client.post("/sessions/test-chat-1", json={"slug": "landal"}).json()["slug"] == "landal"
    assert client.get("/sessions").json()["sessions"] == {"test-chat-1": "landal"}

    # An accepted default selection is advisory state, just like a client.
    client.post("/sessions/test-chat-1", json={"slug": "io"})
    assert client.get("/sessions").json()["sessions"] == {"test-chat-1": "io"}


def test_session_key_store_writes_json_atomically(api):
    _module, _client, home = api
    store = home / "bonzai_session_keys.json"
    store.write_text('{"chat-1":"landal"}\n')
    _module._atomic_write_json(store, {"chat-2": "heineken"})

    assert json.loads(store.read_text()) == {"chat-2": "heineken"}
    assert list(home.glob(".bonzai_session_keys.json.*")) == []


def test_session_key_assignments_reject_invalid_values(api):
    _module, client, _home = api
    assert client.post("/sessions/../escape", json={"slug": "valid"}).status_code in (404, 405, 422)
    assert client.post("/sessions/valid", json={"slug": "../bad"}).status_code == 422
    assert client.post("/sessions/valid", json={"slug": "-bad-"}).status_code == 422
    assert client.post("/sessions/bad%20id", json={"slug": "io"}).status_code == 422


def test_corrupt_session_store_fails_closed(api):
    _module, client, home = api
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-secret"})
    (home / "bonzai_session_keys.json").write_text("{not json")

    assert client.get("/sessions").json() == {"sessions": {}, "lineage": {}}
    assert client.post("/sessions/chat-1", json={"slug": "landal"}).status_code == 200
    assert client.get("/sessions").json() == {"sessions": {"chat-1": "landal"}, "lineage": {}}


def test_installer_and_key_manager_agree_on_alias_names(api):
    """Both entry points must write the same alias for a client, or a key
    added in the terminal shows up twice in Desktop."""
    module, _client, _home = api
    spec = importlib.util.spec_from_file_location("bonzai_installer_parity", REPO / "install.py")
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)

    for label in ["Landal", "Landal NL", "_Heineken_", "Ünïcødé 2", "a -- b", "ACME/Beta"]:
        assert installer.slugify(label) == module.slugify(label), label
    assert installer.RESERVED_ALIASES == module.RESERVED_SLUGS


def test_key_manager_manifests_exist_and_reference_dashboard_api():
    plugin_manifest = yaml.safe_load((REPO / "key-manager" / "plugin.yaml").read_text())
    dashboard = json.loads((REPO / "key-manager" / "dashboard" / "manifest.json").read_text())

    assert plugin_manifest["kind"] == "backend"
    assert dashboard["api"] == "plugin_api.py"
    assert dashboard["version"] == plugin_manifest["version"]
    assert (REPO / "key-manager" / "__init__.py").exists()


def test_failed_alias_save_rolls_back_new_secret(api, monkeypatch):
    module, _client, home = api
    def fail(_cfg):
        raise OSError("config is read-only")
    monkeypatch.setattr(module, "save_config", fail)
    with pytest.raises(OSError, match="read-only"):
        module.add_credential(module.AddCredentialRequest(label="Landal", api_key="candidate-secret"))
    assert "candidate-secret" not in _env(home)
    assert "landal" not in _config(home).get("model_aliases", {})


def test_add_does_not_overwrite_an_orphaned_existing_secret(api):
    _module, client, home = api
    with (home / ".env").open("a") as handle:
        handle.write("BONZAI_LANDAL_API_KEY=preserve-orphan\n")
    response = client.post("/credentials", json={"label": "Landal", "api_key": "replacement"})
    assert response.status_code == 409
    assert "preserve-orphan" in _env(home)


def test_concurrent_adds_preserve_all_aliases(api):
    module, _client, home = api
    from concurrent.futures import ThreadPoolExecutor

    import time
    # Real config reader/writer with a short yield to expose lost updates.
    def read():
        cfg = _config(home)
        time.sleep(0.01)
        return cfg
    module.load_config = read
    def add(index):
        return module.add_credential(module.AddCredentialRequest(label=f"Client {index}", api_key=f"synthetic-{index}"))
    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(add, range(8)))
    assert set(_config(home)["model_aliases"]) == {f"client-{index}" for index in range(8)}


def test_key_checker_does_not_forward_key_to_redirected_host(api, monkeypatch):
    module, _client, _home = api
    import urllib.request
    import urllib.error
    from http.client import HTTPMessage
    from io import BytesIO
    captured = {}
    def build(*handlers):
        captured["handlers"] = handlers
        class Opener:
            def open(self, request, **kwargs):
                handler = next(h for h in handlers if isinstance(h, urllib.request.HTTPRedirectHandler))
                try:
                    redirected = handler.redirect_request(request, BytesIO(), 302, "Found", HTTPMessage(), "https://example.invalid/models")
                except urllib.error.HTTPError:
                    return type("Response", (), {"__enter__": lambda self: self, "__exit__": lambda *_: None, "read": lambda *_: b"", "status": 200})()
                assert redirected is not None and not redirected.has_header("Authorization")
                return type("Response", (), {"__enter__": lambda self: self, "__exit__": lambda *_: None, "read": lambda *_: b"", "status": 200})()
        return Opener()
    monkeypatch.setattr(module.urllib.request, "build_opener", build)
    monkeypatch.setattr(module.urllib.request, "urlopen", lambda *_args, **_kwargs: pytest.fail("unguarded urlopen"))
    assert module.key_checker("synthetic-key")["ok"] is True


def test_session_binding_requires_a_configured_client_alias(api):
    _module, client, home = api
    assert client.post("/sessions/chat-1", json={"slug": "missing"}).status_code == 404
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-secret"})
    (home / ".env").write_text("BONZAI_API_KEY=env-super-secret\n")
    assert client.post("/sessions/chat-1", json={"slug": "landal"}).status_code == 409
    assert client.get("/sessions").json()["sessions"] == {}


def test_add_detects_a_silently_refused_config_write(api, monkeypatch):
    module, client, home = api
    monkeypatch.setattr(module, "save_config", lambda cfg: None)
    response = client.post("/credentials", json={"label": "Landal", "api_key": "candidate-secret"})
    assert response.status_code == 409
    assert "candidate-secret" not in _env(home)


def test_mutations_broadcast_plugin_events(api, monkeypatch):
    module, client, _home = api
    events = []
    monkeypatch.setitem(sys.modules, "tui_gateway.server", object())
    monkeypatch.setattr(module, "broadcast_plugin_event", lambda pid, ev, payload=None: events.append((pid, ev, payload)))

    assert client.post("/credentials", json={"label": "Landal", "api_key": "landal-secret"}).status_code == 201
    assert client.patch("/credentials/landal", json={"label": "Landal NL"}).status_code == 200
    assert client.post("/sessions/chat-1", json={"slug": "landal"}).status_code == 200
    assert client.post("/sessions/chat-1", json={"slug": "io"}).status_code == 200
    assert client.delete("/credentials/landal").status_code == 204

    assert events == [
        ("bonzai-key-manager", "changed", {"kind": "credentials"}),
        ("bonzai-key-manager", "changed", {"kind": "credentials"}),
        ("bonzai-key-manager", "changed", {"kind": "sessions"}),
        ("bonzai-key-manager", "changed", {"kind": "sessions"}),
        ("bonzai-key-manager", "changed", {"kind": "credentials"}),
    ]


def test_prepare_route_fetches_shortlist_outside_mutation_lock(api, monkeypatch):
    module, client, _home = api
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-secret"})
    lock_held_during_fetch = []

    def probe(_api_key: str):
        acquired = module._MUTATION_LOCK.acquire(blocking=False)
        if acquired:
            # RLock always succeeds on the same thread; check cross-thread contention via another thread.
            module._MUTATION_LOCK.release()
        import threading
        other_could_acquire = []
        t = threading.Thread(target=lambda: other_could_acquire.append(
            module._MUTATION_LOCK.acquire(blocking=False) and (module._MUTATION_LOCK.release() or True)
        ))
        t.start()
        t.join()
        lock_held_during_fetch.append(not other_could_acquire[0])
        return ["gpt-6-luna", "gemini-3.7-flash"]

    monkeypatch.setattr(module, "_client_models", probe)
    resp = client.post("/credentials/landal/route", json={"model": "gemini-3.7-flash"})
    assert resp.status_code == 200
    assert lock_held_during_fetch == [False]


def test_backend_uses_only_public_hermes_imports():
    source = API_PATH.read_text(encoding="utf-8")
    assert "_auth_store_lock" not in source
    assert "_load_auth_store" not in source
    assert "_save_auth_store" not in source


def test_key_checker_rejects_control_characters_without_leaking_secret(api):
    _module, client, _home = api
    response = client.post("/credentials/test", json={"api_key": "secret-line1\nX-Injected: bad"})
    assert response.status_code == 200
    assert response.json() == {"ok": False, "status": 400, "error": "Invalid API key format"}
    assert "secret-line1" not in response.text


def _make_state_db(home, rows):
    """Build a real Hermes store via its public persistence API (no hand-written schema)."""
    from persistence_assembly import open_persistence, profile_scope
    from persistence.conversation.sessions import NewSession

    with open_persistence(profile_scope(home=home)) as store:
        for sid, parent, end_reason, extra in rows:
            store.sessions.create(NewSession(session_id=sid, source=extra.get("source", "desktop"),
                                             parent_session_id=parent, model_config=extra.get("model_config")))
            if end_reason:
                store.sessions.end(sid, end_reason)


def _lineage_fixture(home):
    _make_state_db(home, [
        ("sess-root", None, "compression", {}),
        ("sess-tip-1", "sess-root", "compression", {}),
        ("sess-tip-2", "sess-tip-1", None, {}),
        ("sess-sub", "sess-root", None, {"model_config": {"_delegate_from": "sess-root"}}),
        ("sess-tool", "sess-tip-1", None, {"source": "tool"}),
        ("sess-branch-parent", None, None, {}),
        ("sess-branch-child", "sess-branch-parent", None, {}),
    ])


def test_session_keys_normalize_compression_lineage_without_merging_branches(api):
    _module, client, home = api
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-secret"})
    _lineage_fixture(home)

    # Writing against a compressed tip stores under the lineage root.
    res = client.post("/sessions/sess-tip-2", json={"slug": "landal"})
    assert res.status_code == 200
    assert res.json() == {"session_id": "sess-root", "slug": "landal"}

    # Reading exposes root bindings plus tip->root lineage aliases.
    data = client.get("/sessions").json()
    assert data["sessions"] == {"sess-root": "landal"}
    assert data["lineage"] == {"sess-tip-1": "sess-root", "sess-tip-2": "sess-root"}

    # Explicit branches stay independent.
    branch_res = client.post("/sessions/sess-branch-child", json={"slug": "landal"})
    assert branch_res.json()["session_id"] == "sess-branch-child"


@pytest.mark.parametrize("child", ["sess-sub", "sess-tool"])
def test_delegate_and_tool_children_never_overwrite_parent_binding(api, child):
    _module, client, home = api
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-secret"})
    client.post("/credentials", json={"label": "Acme", "api_key": "acme-secret"})
    _lineage_fixture(home)
    client.post("/sessions/sess-root", json={"slug": "landal"})

    res = client.post(f"/sessions/{child}", json={"slug": "acme"})
    assert res.json() == {"session_id": child, "slug": "acme"}
    data = client.get("/sessions").json()
    assert data["sessions"] == {"sess-root": "landal", child: "acme"}
    assert child not in data["lineage"]


def test_new_choice_replaces_legacy_tip_binding_of_same_lineage(api):
    _module, client, home = api
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-secret"})
    client.post("/credentials", json={"label": "Acme", "api_key": "acme-secret"})
    _lineage_fixture(home)
    # Pre-3.0 file: binding stored under a compression tip.
    (home / "bonzai_session_keys.json").write_text(json.dumps({"sess-tip-1": "landal"}))
    assert client.get("/sessions").json()["sessions"] == {"sess-root": "landal"}

    client.post("/sessions/sess-tip-2", json={"slug": "acme"})
    stored = json.loads((home / "bonzai_session_keys.json").read_text())
    assert stored == {"sess-root": "acme"}
    assert client.get("/sessions").json()["sessions"] == {"sess-root": "acme"}


def test_root_binding_wins_over_stale_tip_binding(api):
    _module, client, home = api
    _lineage_fixture(home)
    (home / "bonzai_session_keys.json").write_text(json.dumps({"sess-root": "acme", "sess-tip-2": "landal"}))
    assert client.get("/sessions").json()["sessions"] == {"sess-root": "acme"}


def test_lineage_falls_back_to_raw_ids_without_state_db(api):
    _module, client, home = api
    client.post("/credentials", json={"label": "Landal", "api_key": "landal-secret"})
    assert client.post("/sessions/chat-x", json={"slug": "landal"}).json()["session_id"] == "chat-x"
    assert client.get("/sessions").json() == {"sessions": {"chat-x": "landal"}, "lineage": {}}


@pytest.mark.parametrize("api_key", ["abc\nINJECTED_VAR=1", "abc\x00def", "abc\rdef"])
def test_add_rejects_control_characters_without_echo_or_orphaned_secret(api, api_key):
    _module, client, home = api
    response = client.post("/credentials", json={"label": "Landal", "api_key": api_key})
    assert response.status_code == 422
    assert "INJECTED" not in response.text and "abc" not in response.text
    assert "BONZAI_LANDAL_API_KEY" not in _env(home)
    # A retry with a valid key is not blocked by leftovers.
    assert client.post("/credentials", json={"label": "Landal", "api_key": "landal-secret"}).status_code == 201


def test_failed_secret_readback_leaves_no_orphaned_env_value(api, monkeypatch):
    module, client, home = api
    real_read = module._read_env_file
    monkeypatch.setattr(module, "_read_env_file", lambda: {k: v for k, v in real_read().items() if k != "BONZAI_LANDAL_API_KEY"})
    assert client.post("/credentials", json={"label": "Landal", "api_key": "landal-secret"}).status_code == 409
    monkeypatch.setattr(module, "_read_env_file", real_read)
    assert "BONZAI_LANDAL_API_KEY" not in _env(home)


def test_read_only_listing_does_not_mutate_shared_config_cache(api):
    module, client, home = api
    (home / "config.yaml").write_text("model:\n  default: gpt-6-luna\n")
    client.get("/credentials")
    client.post("/credentials/test-stored", json={"id": "missing"})
    assert "model_aliases" not in module._read_config()


def test_duplicate_of_default_key_is_flagged_not_refused(api):
    _module, client, _home = api
    res = client.post("/credentials", json={"label": "Extra key TEST", "api_key": "env-super-secret"})
    assert res.status_code == 201
    assert res.json()["credential"]["same_key_as"] == {"slug": "io", "label": "iO (Personal)"}
    assert "env-super-secret" not in res.text
    listed = {c["slug"]: c for c in client.get("/credentials").json()["credentials"]}
    assert listed["extra-key-test"]["same_key_as"]["slug"] == "io"
    assert "same_key_as" not in listed["io"]


def test_two_clients_sharing_a_key_flag_the_later_one(api):
    _module, client, _home = api
    client.post("/credentials", json={"label": "Acme", "api_key": "shared-secret-1"})
    client.post("/credentials", json={"label": "Beta", "api_key": "shared-secret-1"})
    client.post("/credentials", json={"label": "Gamma", "api_key": "own-secret-2"})
    listed = {c["slug"]: c for c in client.get("/credentials").json()["credentials"]}
    assert "same_key_as" not in listed["acme"]
    assert listed["beta"]["same_key_as"] == {"slug": "acme", "label": "Acme"}
    assert "same_key_as" not in listed["gamma"]


def _env_values(home) -> dict:
    out = {}
    for line in (home / ".env").read_text().splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            out[key.strip()] = value.strip().strip('"\'')
    return out


def test_promote_swaps_personal_key_and_keeps_dated_backup(api, monkeypatch):
    module, client, home = api
    monkeypatch.setattr(module, "_today_yymmdd", lambda: "261207")
    client.post("/credentials", json={"label": "Bonzai Work", "api_key": "work-secret-abcd"})
    client.post("/sessions/chat-1", json={"slug": "bonzai-work"})
    module._persist_client_endpoint("bonzai-work", "gemini-3.7-flash", None)

    res = client.post("/credentials/bonzai-work/promote")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["previous"] == {"slug": "io-previous-261207", "label": "iO (previous 261207)"}
    assert "work-secret-abcd" not in res.text and "env-super-secret" not in res.text

    env = _env_values(home)
    assert env["BONZAI_API_KEY"] == "work-secret-abcd"
    assert env["BONZAI_IO_PREVIOUS_261207_API_KEY"] == "env-super-secret"
    assert "BONZAI_BONZAI_WORK_API_KEY" not in env

    listed = {c["slug"]: c for c in client.get("/credentials").json()["credentials"]}
    assert set(listed) == {"io", "io-previous-261207"}
    assert listed["io"]["masked"].endswith("abcd")
    assert listed["io-previous-261207"]["label"] == "iO (previous 261207)"
    # Chats on the promoted key now read as the personal key.
    assert client.get("/sessions").json()["sessions"] == {"chat-1": "io"}
    # A chat still routed to the old picker endpoint keeps resolving, now on the personal key.
    endpoint = _config(home)["providers"]["bonzai-key-bonzai-work"]
    assert endpoint["key_env"] == "BONZAI_API_KEY"


def test_promote_reuses_existing_backup_of_old_personal_key(api, monkeypatch):
    module, client, home = api
    client.post("/credentials", json={"label": "Extra key TEST", "api_key": "env-super-secret"})
    client.post("/credentials", json={"label": "Acme", "api_key": "acme-secret-1234"})
    assert client.post("/credentials/acme/promote").json()["previous"]["slug"] == "extra-key-test"
    listed = {c["slug"] for c in client.get("/credentials").json()["credentials"]}
    assert listed == {"io", "extra-key-test"}


def test_promote_of_identical_key_needs_no_backup(api):
    _module, client, _home = api
    client.post("/credentials", json={"label": "Same", "api_key": "env-super-secret"})
    body = client.post("/credentials/same/promote").json()
    assert body["previous"] == {"slug": None, "label": None}
    assert {c["slug"] for c in client.get("/credentials").json()["credentials"]} == {"io"}


def test_promote_rolls_back_env_when_config_save_is_refused(api, monkeypatch):
    module, client, home = api
    client.post("/credentials", json={"label": "Acme", "api_key": "acme-secret-1234"})
    def refuse(*_args, **_kwargs):
        raise module.HTTPException(status_code=409, detail="refused")
    monkeypatch.setattr(module, "_save_config_verified", refuse)
    assert client.post("/credentials/acme/promote").status_code == 409
    env = _env_values(home)
    assert env["BONZAI_API_KEY"] == "env-super-secret"
    assert env["BONZAI_ACME_API_KEY"] == "acme-secret-1234"
    assert not any(k.startswith("BONZAI_IO_PREVIOUS") for k in env)


def test_promote_refuses_personal_and_unknown_keys(api):
    _module, client, _home = api
    assert client.post("/credentials/io/promote").status_code == 409
    assert client.post("/credentials/nope/promote").status_code == 404


def test_promoted_endpoint_still_resolves_with_real_hermes_runtime(api):
    module, client, home = api
    client.post("/credentials", json={"label": "Acme", "api_key": "acme-secret-1234"})
    module._persist_client_endpoint("acme", "gemini-3.7-flash", None)
    client.post("/credentials/acme/promote")
    from hermes_cli.config import load_config  # noqa: F401  (ensure fresh config read)
    from hermes_cli.runtime_provider import resolve_runtime_provider
    runtime = resolve_runtime_provider(requested="custom:bonzai-key-acme")
    assert runtime["base_url"].rstrip("/").startswith("https://api-v2.bonzai.iodigital.com")
    assert runtime["api_key"] == "acme-secret-1234"
