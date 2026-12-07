from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

INSTALLER = Path(__file__).parents[1] / "install.py"
MANIFEST = Path(__file__).parents[1] / "bonzai" / "plugin.yaml"
KEY_MANAGER_MANIFEST = Path(__file__).parents[1] / "key-manager" / "plugin.yaml"

LEGACY_PROVIDERS_STUB = '''\
"""Fake hermes_cli/providers.py with a legacy Bonzai overlay."""

HERMES_OVERLAYS: Dict[str, HermesOverlay] = {
    "openai": HermesOverlay(
        transport="openai_chat",
        auth_type="api_key",
    ),
    "bonzai": HermesOverlay(
        transport="openai_chat",
        auth_type="api_key",
        base_url_override="https://api-v2.bonzai.iodigital.com/",
        extra_env_vars=("BONZAI_API_KEY",),
    ),
}
'''


def test_provider_manifest_declares_v2_metadata():
    provider = yaml.safe_load(MANIFEST.read_text())
    km = yaml.safe_load(KEY_MANAGER_MANIFEST.read_text())
    dashboard = json.loads((Path(__file__).parents[1] / "key-manager" / "dashboard" / "manifest.json").read_text())

    assert provider["manifest_version"] == 2
    assert provider["api_version"] == 1
    assert provider["license"] == "MIT"
    assert provider["homepage"] == "https://github.com/maavangent/bonzai-hermes-plugin"
    assert provider["version"] == "2.12.2"
    assert km["version"] == "3.1.2"
    assert dashboard["version"] == "3.1.2"


def load_installer(home: Path):
    """Import install.py with HERMES_HOME pointed at a temp dir."""
    sys.modules.pop("bonzai_installer_test", None)
    spec = importlib.util.spec_from_file_location("bonzai_installer_test", INSTALLER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    root = module.resolve_hermes_root(home)
    module.HERMES_HOME = home
    module.HERMES_ROOT = root
    module.PLUGIN_DIR = home / "plugins" / "model-providers" / "bonzai"
    module.KEY_MANAGER_DIR = home / "plugins" / "bonzai-key-manager"
    module.APP_DESKTOP_PLUGIN_DIR = root / "desktop-plugins" / "bonzai-key-manager"
    module.APP_DESKTOP_PLUGIN_FILE = module.APP_DESKTOP_PLUGIN_DIR / "plugin.js"
    module.PROFILE_DESKTOP_PLUGIN_DIR = home / "desktop-plugins" / "bonzai-key-manager"
    module.PROVIDERS_FILE = root / "hermes-agent" / "hermes_cli" / "providers.py"
    module.CACHE_FILE = home / "provider_models_cache.json"
    module.CONFIG_FILE = home / "config.yaml"
    module.ENV_FILE = home / ".env"
    return module


@pytest.mark.parametrize("command", ["do_install", "do_uninstall"])
@pytest.mark.parametrize("invalid_config", [
    "[not, a, mapping]", "plugins: wrong", "plugins:\n  enabled: wrong",
    "plugins:\n  enabled: [{}]", "model: []", "model_aliases: []",
])
def test_config_preflight_preserves_existing_files(env, command, invalid_config):
    _home, installer, providers = env
    installer.CONFIG_FILE.write_text(invalid_config)
    installer.PLUGIN_DIR.mkdir(parents=True)
    marker = installer.PLUGIN_DIR / "existing.txt"
    marker.write_text("keep me")
    before = providers.read_bytes()

    with pytest.raises(RuntimeError, match="config|mapping|lists|strings"):
        getattr(installer, command)()

    assert marker.read_text() == "keep me"
    assert installer.CONFIG_FILE.read_text() == invalid_config
    assert providers.read_bytes() == before


def test_install_preflights_missing_yaml_before_replacing_files(env, monkeypatch):
    _home, installer, _providers = env
    installer.PLUGIN_DIR.mkdir(parents=True)
    marker = installer.PLUGIN_DIR / "existing.txt"
    marker.write_text("keep me")
    monkeypatch.setattr(installer, "yaml", None)
    with pytest.raises(RuntimeError, match="PyYAML"):
        installer.do_install()
    assert marker.read_text() == "keep me"


def test_check_fails_cleanly_when_yaml_is_unavailable(env, monkeypatch, capsys):
    _home, installer, _providers = env
    monkeypatch.setattr(installer, "yaml", None)
    assert installer.do_check() == 1
    out = capsys.readouterr().out
    assert "PyYAML is not available" in out
    assert "manifest" not in out


def test_installer_uses_importable_hermes_yaml_when_pyyaml_is_unavailable(tmp_path):
    hermes_root = tmp_path / ".hermes"
    hermes_home = hermes_root / "profiles" / "work"
    source = hermes_root / "hermes-agent"
    source.mkdir(parents=True)
    (source / "hermes_cli").mkdir()
    (source / "hermes_cli" / "config.py").write_text("# Hermes source marker\n")
    (source / ".venv" / "bin").mkdir(parents=True)
    runtime = source / ".venv" / "bin" / "python3"
    runtime.symlink_to(sys.executable)
    (source / "hermes_yaml.py").write_text(
        "def safe_load(value): return {'parsed': value}\n"
        "def safe_dump(value, stream, sort_keys=False): stream.write(str(value))\n"
        "class YAMLError(Exception): pass\n"
    )
    script = (
        "import builtins, importlib.util, sys\n"
        "original_import = builtins.__import__\n"
        "def no_pyyaml(name, *args, **kwargs):\n"
        "    if name == 'yaml': raise ImportError('blocked for regression test')\n"
        "    return original_import(name, *args, **kwargs)\n"
        "builtins.__import__ = no_pyyaml\n"
        "spec = importlib.util.spec_from_file_location('installer', sys.argv[1])\n"
        "module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)\n"
        "assert module.yaml.safe_load('config') == {'parsed': 'config'}\n"
    )
    result = subprocess.run(
        [str(runtime), "-c", script, str(INSTALLER)],
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "HERMES_HOME": str(hermes_home),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_finds_hermes_runtime_when_installing_from_profile_home(tmp_path):
    hermes_root = tmp_path / ".hermes"
    profile_home = hermes_root / "profiles" / "work"
    runtime = hermes_root / "hermes-agent" / ".venv" / "bin" / "python3"
    runtime.parent.mkdir(parents=True)
    runtime.touch()
    (hermes_root / "hermes-agent" / "hermes_cli").mkdir()
    (hermes_root / "hermes-agent" / "hermes_cli" / "config.py").touch()
    installer = load_installer(profile_home)

    assert installer._find_hermes_python() == runtime


def test_named_profile_resolves_shared_hermes_source_root(tmp_path):
    root = tmp_path / ".hermes"
    profile_home = root / "profiles" / "work"
    installer = load_installer(profile_home)

    assert installer.resolve_hermes_root(profile_home) == root


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    providers = tmp_path / "hermes-agent" / "hermes_cli" / "providers.py"
    providers.parent.mkdir(parents=True)
    providers.write_text("# Hermes native provider resolution\n")
    return tmp_path, load_installer(tmp_path), providers


def test_install_strips_legacy_overlay_and_never_patches_providers_py(tmp_path):
    installer = load_installer(tmp_path)
    providers = installer.PROVIDERS_FILE
    providers.parent.mkdir(parents=True)
    providers.write_text(LEGACY_PROVIDERS_STUB)

    installer.do_install()

    assert '"bonzai": HermesOverlay(' not in providers.read_text()
    compile(providers.read_text(), str(providers), "exec")


def test_remove_legacy_overlay_handles_malformed_input_in_linear_time(tmp_path):
    import time
    installer = load_installer(tmp_path)
    providers = installer.PROVIDERS_FILE
    providers.parent.mkdir(parents=True)
    malformed = '\n    "bonzai": HermesOverlay(' + ("x" * 200) + "\n"
    providers.write_text(malformed)

    start = time.perf_counter()
    installer.remove_legacy_overlay()
    elapsed = time.perf_counter() - start

    assert elapsed < 0.2
    assert providers.read_text() == malformed


def test_install_migrates_1x_manual_pool_keys_out_of_credential_pool(env):
    home, installer, _providers = env
    (home / "auth.json").write_text(json.dumps({
        "credential_pool": {
            "bonzai": [
                {"id": "env0", "source": "env:BONZAI_API_KEY", "label": "BONZAI_API_KEY"},
                {"id": "m1", "source": "manual", "label": "Landal", "access_token": "landal-secret-1"},
                {"id": "m2", "source": "manual", "label": "Landal", "access_token": "landal-secret-2"},
            ],
        },
    }))
    installer.configure_bonzai_defaults("default-secret")

    installer.do_install()

    cfg = installer._load_config()
    assert "landal" in cfg["model_aliases"]
    assert "landal-m2" in cfg["model_aliases"]
    assert installer.get_env_var("BONZAI_LANDAL_API_KEY") == "landal-secret-1"
    assert installer.get_env_var("BONZAI_LANDAL_M2_API_KEY") == "landal-secret-2"
    assert installer.pooled_client_keys() == 0
    assert installer.do_check() == 0


def _write_pool(home, rows):
    (home / "auth.json").write_text(json.dumps({"credential_pool": {"bonzai": rows}}))


def _pool_ids(home):
    return [r["id"] for r in json.loads((home / "auth.json").read_text())["credential_pool"]["bonzai"]]


def test_migration_keeps_distinct_key_under_existing_alias_label(env, capsys):
    home, installer, _providers = env
    installer.configure_bonzai_defaults("default-secret")
    installer.set_env_var("BONZAI_LANDAL_API_KEY", "landal-existing")
    cfg = installer._load_config()
    cfg.setdefault("model_aliases", {})["landal"] = {
        "model": "gemini-3.7-flash", "provider": "custom", "base_url": installer.BONZAI_BASE_URL,
        "key_env": "BONZAI_LANDAL_API_KEY", "label": "Landal",
    }
    installer._save_config(cfg)
    _write_pool(home, [{"id": "m9", "source": "manual", "label": "Landal", "access_token": "landal-other"}])

    installer.migrate_legacy_pool_entries()

    assert installer.get_env_var("BONZAI_LANDAL_API_KEY") == "landal-existing"
    assert installer.get_env_var("BONZAI_LANDAL_M9_API_KEY") == "landal-other"
    assert "landal-m9" in installer._load_config()["model_aliases"]
    assert _pool_ids(home) == []
    assert "landal-other" not in capsys.readouterr().out


def test_migration_drops_default_key_duplicate_and_keeps_oauth_rows(env):
    home, installer, _providers = env
    installer.configure_bonzai_defaults("default-secret")
    _write_pool(home, [
        {"id": "env0", "source": "env:BONZAI_API_KEY"},
        {"id": "dup", "source": "manual", "label": "api key 6", "access_token": "default-secret"},
        {"id": "dev", "source": "manual:device_code", "auth_type": "oauth", "access_token": "oauth-token"},
        {"id": "odd", "source": "manualfoo", "access_token": "x-secret"},
    ])

    installer.migrate_legacy_pool_entries()

    aliases = installer._load_config().get("model_aliases", {})
    assert not any("api-key" in name for name in aliases)
    assert sorted(_pool_ids(home)) == ["dev", "env0", "odd"]
    assert installer.pooled_client_keys() == 0


def test_migration_fallback_refuses_to_write_while_auth_lock_is_held(env, monkeypatch):
    import fcntl
    home, installer, _providers = env
    installer.configure_bonzai_defaults("default-secret")
    _write_pool(home, [{"id": "m1", "source": "manual", "label": "Acme", "access_token": "acme-secret"}])
    with open(home / "auth.lock", "a+") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        assert installer._locked_pool_update(home / "auth.json", {"m1"}) is False
    assert _pool_ids(home) == ["m1"]
    assert installer._locked_pool_update(home / "auth.json", {"m1"}) is True
    assert _pool_ids(home) == []


def test_providers_source_discovered_from_current_runtime(tmp_path, monkeypatch):
    installer = load_installer(tmp_path)
    runtime = tmp_path / "runtime"
    source = runtime / "hermes_cli" / "providers.py"
    source.parent.mkdir(parents=True)
    source.write_text("# source only")
    monkeypatch.setattr(installer.sys, "prefix", str(runtime / ".venv"))
    assert installer.resolve_providers_file(tmp_path) == source


@pytest.mark.parametrize("venv", [".venv", "venv"])
@pytest.mark.parametrize("executable", ["bin/python", "Scripts/python.exe"])
def test_find_hermes_python_supports_current_venv_names(tmp_path, monkeypatch, venv, executable):
    installer = load_installer(tmp_path)
    monkeypatch.setattr(installer.Path, "home", lambda: tmp_path)
    candidate = tmp_path / "hermes-agent" / venv / executable
    candidate.parent.mkdir(parents=True)
    candidate.touch()
    assert installer._find_hermes_python() == candidate


def test_install_deploys_app_level_desktop_plugin_without_backend_duplicate(env):
    home, installer, _providers = env
    config = home / "config.yaml"
    config.write_text(yaml.safe_dump({
        "plugins": {
            "enabled": ["keep-enabled"],
            "disabled": ["bonzai-key-manager", "keep-disabled"],
        }
    }))
    # Simulate a leftover unified marker at app-level desktop-plugins.
    installer.APP_DESKTOP_PLUGIN_DIR.mkdir(parents=True)
    (installer.APP_DESKTOP_PLUGIN_DIR / ".hermes-package.json").write_text('{"package":"bonzai-key-manager"}')

    installer.do_install()

    assert (installer.KEY_MANAGER_DIR / "plugin.yaml").is_file()
    assert not (installer.KEY_MANAGER_DIR / "desktop").exists()
    assert installer.APP_DESKTOP_PLUGIN_FILE.read_bytes() == (
        INSTALLER.parent / "key-manager" / "desktop" / "plugin.js"
    ).read_bytes()
    assert not (installer.APP_DESKTOP_PLUGIN_DIR / ".hermes-package.json").exists()
    installed_config = yaml.safe_load(config.read_text())
    assert installed_config["plugins"]["enabled"] == ["bonzai-key-manager", "keep-enabled"]
    assert installed_config["plugins"]["disabled"] == ["keep-disabled"]


def test_install_writes_desktop_plugin_to_shared_root_and_cleans_profile_copies(tmp_path):
    root = tmp_path / ".hermes"
    profile_home = root / "profiles" / "work"
    sibling_copy = root / "profiles" / "other" / "desktop-plugins" / "bonzai-key-manager"
    sibling_copy.mkdir(parents=True)
    (sibling_copy / "plugin.js").write_text("// stale sibling copy")
    installer = load_installer(profile_home)
    installer.PROFILE_DESKTOP_PLUGIN_DIR.mkdir(parents=True)
    (installer.PROFILE_DESKTOP_PLUGIN_DIR / "plugin.js").write_text("// stale profile copy")

    installer.do_install()

    assert installer.APP_DESKTOP_PLUGIN_FILE == root / "desktop-plugins" / "bonzai-key-manager" / "plugin.js"
    assert installer.APP_DESKTOP_PLUGIN_FILE.is_file()
    assert not installer.PROFILE_DESKTOP_PLUGIN_DIR.exists()
    assert not sibling_copy.exists()


def test_uninstall_removes_backend_and_app_level_desktop_copy(env):
    home, installer, _providers = env
    config = home / "config.yaml"
    config.write_text(yaml.safe_dump({
        "plugins": {
            "enabled": ["bonzai-key-manager", "keep-enabled"],
            "disabled": ["keep-disabled"],
        }
    }))
    installer.KEY_MANAGER_DIR.mkdir(parents=True)
    installer.APP_DESKTOP_PLUGIN_DIR.mkdir(parents=True)
    installer.APP_DESKTOP_PLUGIN_FILE.write_text("installed")

    installer.do_uninstall()

    assert not installer.KEY_MANAGER_DIR.exists()
    assert not installer.APP_DESKTOP_PLUGIN_DIR.exists()
    installed_config = yaml.safe_load(config.read_text())
    assert installed_config["plugins"]["enabled"] == ["keep-enabled"]
    assert installed_config["plugins"]["disabled"] == ["keep-disabled"]


def test_check_flags_duplicate_desktop_dir_inside_backend_or_profile_copy(env, capsys):
    _home, installer, _providers = env
    installer.configure_bonzai_defaults("synthetic-value")
    installer.do_install()
    assert installer.do_check() == 0

    dup = installer.KEY_MANAGER_DIR / "desktop"
    dup.mkdir(parents=True)
    (dup / "plugin.js").write_text("// duplicate")
    assert installer.do_check() == 1
    assert "Stale desktop/ folder" in capsys.readouterr().out


def test_install_cleans_stale_desktop_half_in_any_profile_and_check_flags_marker(env, capsys):
    home, installer, _providers = env
    installer.configure_bonzai_defaults("synthetic-value")
    other = home / "profiles" / "work" / "plugins" / "bonzai-key-manager" / "desktop"
    other.mkdir(parents=True)
    (other / "plugin.js").write_text("// 3.0-dev unified half")
    installer.do_install()
    assert not other.exists()
    assert installer.do_check() == 0

    installer._app_desktop_marker().write_text("{}")
    assert installer.do_check() == 1
    assert "opt-in" in capsys.readouterr().out


def test_uninstall_keeps_shared_desktop_ui_while_another_profile_uses_it(tmp_path, monkeypatch):
    other = tmp_path / "profiles" / "work"
    monkeypatch.setenv("HERMES_HOME", str(other))
    providers = tmp_path / "hermes-agent" / "hermes_cli" / "providers.py"
    providers.parent.mkdir(parents=True)
    providers.write_text("# Hermes native provider resolution\n")
    installer = load_installer(other)
    installer.do_install()
    assert installer.APP_DESKTOP_PLUGIN_FILE.is_file()

    # The default home also has the backend installed.
    root_backend = tmp_path / "plugins" / "bonzai-key-manager"
    root_backend.mkdir(parents=True)
    (root_backend / "plugin.yaml").write_text("name: bonzai-key-manager\nkind: backend\n")

    installer.do_uninstall()
    assert installer.APP_DESKTOP_PLUGIN_FILE.is_file()

    root_backend.joinpath("plugin.yaml").unlink()
    installer.do_uninstall()
    assert not installer.APP_DESKTOP_PLUGIN_FILE.exists()


def test_check_requires_app_level_desktop_file_and_enabled_state(env):
    _home, installer, _providers = env
    installer.configure_bonzai_defaults("synthetic-value")
    installer.do_install()

    assert installer.do_check() == 0

    installer.APP_DESKTOP_PLUGIN_FILE.unlink()
    assert installer.do_check() == 1


def test_check_rejects_key_manager_with_wrong_manifest_kind(env, capsys):
    _home, installer, _providers = env
    installer.configure_bonzai_defaults("synthetic-value")
    installer.do_install()
    assert installer.do_check() == 0
    (installer.KEY_MANAGER_DIR / "plugin.yaml").write_text("name: bonzai-key-manager\nkind: standalone\n")
    assert installer.do_check() == 1
    assert "Key Manager manifest" in capsys.readouterr().out


def test_check_rejects_key_manager_when_explicitly_disabled(env):
    home, installer, _providers = env
    installer.configure_bonzai_defaults("synthetic-value")
    installer.do_install()
    (home / "config.yaml").write_text(yaml.safe_dump({
        "plugins": {
            "enabled": ["bonzai-key-manager"],
            "disabled": ["bonzai-key-manager"],
        }
    }))

    assert installer.do_check() == 1


def test_update_stops_when_git_pull_fails(env, tmp_path, monkeypatch):
    _home, installer, _providers = env
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    monkeypatch.setattr(installer, "SCRIPT_DIR", checkout)
    installed = False

    def fail_pull(*args, **kwargs):
        raise subprocess.CalledProcessError(1, args[0])

    def record_install():
        nonlocal installed
        installed = True

    monkeypatch.setattr(installer.subprocess, "run", fail_pull)
    monkeypatch.setattr(installer, "do_install", record_install)

    with pytest.raises(RuntimeError, match="git pull failed"):
        installer.do_update()

    assert installed is False


def test_legacy_shell_wrappers_removed():
    for name in ("install.sh", "update.sh", "uninstall.sh"):
        assert not (INSTALLER.parent / name).exists()


def test_install_command_succeeds_without_hermes_source(tmp_path):
    env_vars = os.environ.copy()
    env_vars["HERMES_HOME"] = str(tmp_path)

    result = subprocess.run(
        [sys.executable, str(INSTALLER)],
        cwd=INSTALLER.parent,
        env=env_vars,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    assert (tmp_path / "desktop-plugins" / "bonzai-key-manager" / "plugin.js").is_file()
    assert not (tmp_path / "plugins" / "bonzai-key-manager" / "desktop").exists()


def test_env_var_get_and_set(tmp_path):
    installer = load_installer(tmp_path)
    installer.ENV_FILE = tmp_path / ".env"

    assert installer.get_env_var("BONZAI_API_KEY") is None
    installer.set_env_var("BONZAI_API_KEY", "sk-test-12345")
    assert installer.get_env_var("BONZAI_API_KEY") == "sk-test-12345"

    installer.set_env_var("BONZAI_API_KEY", "sk-updated-67890")
    assert installer.get_env_var("BONZAI_API_KEY") == "sk-updated-67890"


def test_configure_bonzai_defaults(tmp_path):
    installer = load_installer(tmp_path)
    installer.CONFIG_FILE = tmp_path / "config.yaml"
    installer.ENV_FILE = tmp_path / ".env"

    installer.configure_bonzai_defaults(api_key="sk-bonzai-default")
    assert installer.get_env_var("BONZAI_API_KEY") == "sk-bonzai-default"

    config = installer._load_config()
    assert config["model"]["provider"] == "bonzai"
    assert config["model"]["default"] == "gpt-6-luna"
    assert "io" in config["model_aliases"]
    assert config["model_aliases"]["io"]["provider"] == "bonzai"
    assert config["model_aliases"]["io"]["model"] == "gpt-6-luna"


@pytest.mark.parametrize("model", [
    {"provider": "openai", "default": "gpt-model", "base_url": "https://other.example", "api_key": "${OTHER}"},
    {"default": "other-model"}, "other-model",
])
def test_install_preserves_existing_non_bonzai_model(env, model, capsys):
    _home, installer, _providers = env
    installer.CONFIG_FILE.write_text(yaml.safe_dump({"model": model}))
    installer.do_install()
    config = installer._load_config()
    assert config["model"] == model
    assert config["model_aliases"]["io"]["provider"] == "bonzai"
    assert "as your default model" not in capsys.readouterr().out


def test_configure_defaults_preflights_before_writing_secret(tmp_path):
    installer = load_installer(tmp_path)
    installer.CONFIG_FILE.write_text("model_aliases: []")
    with pytest.raises(RuntimeError, match="mapping"):
        installer.configure_bonzai_defaults(api_key="synthetic-value")
    assert not installer.ENV_FILE.exists()


def test_add_client_alias_refuses_existing_alias_before_writing_secret(tmp_path):
    installer = load_installer(tmp_path)
    installer.CONFIG_FILE = tmp_path / "config.yaml"
    installer.ENV_FILE = tmp_path / ".env"
    installer.CONFIG_FILE.write_text(yaml.safe_dump({
        "model_aliases": {"landal": {"model": "keep-me", "provider": "bonzai"}}
    }))
    installer.ENV_FILE.write_text("BONZAI_LANDAL_API_KEY=existing-secret\n")

    with pytest.raises(ValueError, match="already exists"):
        installer.add_client_alias("Landal", "replacement-secret", "claude-sonnet-5")

    assert installer.get_env_var("BONZAI_LANDAL_API_KEY") == "existing-secret"
    assert installer._load_config()["model_aliases"]["landal"]["model"] == "keep-me"


@pytest.mark.parametrize("assignment", ["BONZAI_CLIENT_API_KEY=orphan", "export BONZAI_CLIENT_API_KEY=orphan", "BONZAI_CLIENT_API_KEY="])
def test_alias_rejects_existing_orphan_env_assignment(tmp_path, assignment):
    installer = load_installer(tmp_path)
    installer.ENV_FILE.write_text("# keep\n" + assignment + "\n")
    before = installer.ENV_FILE.read_bytes()
    with pytest.raises(ValueError, match="already exists"):
        installer.add_client_alias("Client", "replacement-synthetic")
    assert installer.ENV_FILE.read_bytes() == before
    assert not installer.CONFIG_FILE.exists()


@pytest.mark.parametrize("initial_files", [False, True])
@pytest.mark.parametrize("failure", ["before_save", "after_save"])
def test_alias_save_failure_rolls_back_exact_files(tmp_path, monkeypatch, initial_files, failure):
    installer = load_installer(tmp_path)
    if initial_files:
        installer.ENV_FILE.write_bytes(b'# env note\r\nOTHER=value\r\n')
        installer.CONFIG_FILE.write_bytes(b'# config note\nmodel: other\n')
        installer.ENV_FILE.chmod(0o640)
        installer.CONFIG_FILE.chmod(0o600)
    paths = (installer.ENV_FILE, installer.CONFIG_FILE)
    before = [(p.read_bytes(), p.stat().st_mode & 0o777) if p.exists() else None for p in paths]
    original = installer._save_config
    def fail_save(config):
        if failure == "after_save":
            original(config)
        raise OSError("synthetic config failure")
    monkeypatch.setattr(installer, "_save_config", fail_save)
    with pytest.raises(OSError, match="synthetic config failure"):
        installer.add_client_alias("Client", "synthetic-client")
    after = [(p.read_bytes(), p.stat().st_mode & 0o777) if p.exists() else None for p in paths]
    assert after == before


def test_add_client_alias(tmp_path):
    installer = load_installer(tmp_path)
    installer.CONFIG_FILE = tmp_path / "config.yaml"
    installer.ENV_FILE = tmp_path / ".env"

    installer.add_client_alias("landal", "sk-landal-key", "gemini-3.7-flash")
    assert installer.get_env_var("BONZAI_LANDAL_API_KEY") == "sk-landal-key"

    config = installer._load_config()
    assert "landal" in config["model_aliases"]
    alias = config["model_aliases"]["landal"]
    assert alias["model"] == "gemini-3.7-flash"
    assert alias["provider"] == "custom"
    assert alias["base_url"] == "https://api-v2.bonzai.iodigital.com"
    assert alias["key_env"] == "BONZAI_LANDAL_API_KEY"


@pytest.mark.parametrize("mode", ["fresh", "replace", "alias"])
def test_secret_prompts_use_hidden_input(tmp_path, monkeypatch, mode):
    installer = load_installer(tmp_path)
    if mode == "replace":
        installer.set_env_var("BONZAI_API_KEY", "old-synthetic")
    responses = iter(["3"] if mode == "replace" else ["Client", ""])
    monkeypatch.setattr("builtins.input", lambda prompt: next(responses))
    import getpass
    monkeypatch.setattr(getpass, "getpass", lambda prompt: "new-synthetic")
    if mode == "alias":
        installer.interactive_add_alias()
        assert installer.get_env_var("BONZAI_CLIENT_API_KEY") == "new-synthetic"
    else:
        assert installer.prompt_api_key_if_needed() == "new-synthetic"


@pytest.mark.parametrize("replacement", ["", "new-synthetic", None])
def test_move_to_client_requires_replacement_before_moving(tmp_path, monkeypatch, replacement):
    installer = load_installer(tmp_path)
    installer.set_env_var("BONZAI_API_KEY", "client-synthetic")
    responses = iter(["2", "Client", ""])
    monkeypatch.setattr("builtins.input", lambda prompt: next(responses))
    import getpass
    def hidden(prompt):
        if replacement is None:
            raise EOFError
        return replacement
    monkeypatch.setattr(getpass, "getpass", hidden)
    result = installer.prompt_api_key_if_needed()
    if replacement:
        installer.configure_bonzai_defaults(result)
        assert installer.get_env_var("BONZAI_CLIENT_API_KEY") == "client-synthetic"
        assert installer.get_env_var("BONZAI_API_KEY") == replacement
    else:
        assert result is None
        assert not installer.CONFIG_FILE.exists()
        assert installer.get_env_var("BONZAI_CLIENT_API_KEY") is None
        assert installer.get_env_var("BONZAI_API_KEY") == "client-synthetic"


@pytest.mark.parametrize("failure", ["alias_save", "default_before_write", "default_after_write"])
def test_move_write_failure_restores_exact_env_and_config(tmp_path, monkeypatch, failure):
    installer = load_installer(tmp_path)
    installer.ENV_FILE.write_bytes(b'# note\r\nBONZAI_API_KEY=client-synthetic\r\nOTHER=keep\r\n')
    installer.ENV_FILE.chmod(0o640)
    installer.CONFIG_FILE.write_bytes(b'# notes\nmodel: other-model\n')
    paths = (installer.ENV_FILE, installer.CONFIG_FILE)
    before = [(p.read_bytes(), p.stat().st_mode & 0o777) for p in paths]
    responses = iter(["2", "Client", ""])
    monkeypatch.setattr("builtins.input", lambda prompt: next(responses))
    monkeypatch.setattr(installer.getpass, "getpass", lambda prompt: "replacement-synthetic")
    save = installer._save_config
    write = installer.set_env_var
    def failing_save(config):
        save(config)
        if failure == "alias_save":
            raise OSError("synthetic move failure")
    def failing_write(name, value):
        if name == "BONZAI_API_KEY" and failure == "default_before_write":
            raise OSError("synthetic move failure")
        write(name, value)
        if name == "BONZAI_API_KEY" and failure == "default_after_write":
            raise OSError("synthetic move failure")
    monkeypatch.setattr(installer, "_save_config", failing_save)
    monkeypatch.setattr(installer, "set_env_var", failing_write)
    with pytest.raises(OSError, match="synthetic move failure"):
        installer.prompt_api_key_if_needed()
    assert [(p.read_bytes(), p.stat().st_mode & 0o777) for p in paths] == before


def test_mac_launcher_prefers_dotvenv_and_preserves_failure_status(tmp_path):
    import shutil
    launcher = tmp_path / "Install.command"
    shutil.copy2(INSTALLER.parent / "Install-Bonzai-Model-Provider.command", launcher)
    runtime = tmp_path / ".hermes" / "hermes-agent" / ".venv" / "bin" / "python3"
    runtime.parent.mkdir(parents=True)
    runtime.write_text('#!/bin/sh\nprintf "selected-dotvenv\\n"\nexit 7\n')
    runtime.chmod(0o755)
    environment = dict(os.environ, HOME=str(tmp_path), HERMES_HOME=str(tmp_path / ".hermes"))
    result = subprocess.run(["bash", str(launcher)], env=environment, input="x", capture_output=True, text=True)
    assert "selected-dotvenv" in result.stdout
    assert result.returncode == 7


def test_windows_launcher_detects_dotvenv_and_propagates_exit_code():
    script = (INSTALLER.parent / "Install-Bonzai-Model-Provider.cmd").read_text()
    assert r"hermes-agent\.venv\Scripts\python.exe" in script
    assert "exit /b" in script.lower()


def test_one_click_launchers_exist():
    mac_launcher = INSTALLER.parent / "Install-Bonzai-Model-Provider.command"
    win_launcher = INSTALLER.parent / "Install-Bonzai-Model-Provider.cmd"
    assert mac_launcher.is_file()
    assert win_launcher.is_file()


def test_env_writes_are_owner_only_and_deduplicate(tmp_path):
    installer = load_installer(tmp_path)
    installer.ENV_FILE = tmp_path / ".env"
    installer.ENV_FILE.write_text("# note\nexport BONZAI_API_KEY=old\nOTHER=1\nBONZAI_API_KEY=dup\n")
    installer.ENV_FILE.chmod(0o644)

    installer.set_env_var("BONZAI_API_KEY", "new-value\n")

    assert installer.ENV_FILE.read_text() == "# note\nBONZAI_API_KEY=new-value\nOTHER=1\n"
    assert installer.ENV_FILE.stat().st_mode & 0o077 == 0


def test_client_alias_uses_the_key_manager_slug_and_rejects_reserved_names(tmp_path):
    installer = load_installer(tmp_path)
    installer.ENV_FILE = tmp_path / ".env"

    assert installer.add_client_alias("Landal  NL", "client-value") == "landal-nl"
    alias = installer._load_config()["model_aliases"]["landal-nl"]
    assert alias["label"] == "Landal  NL"
    assert alias["key_env"] == "BONZAI_LANDAL_NL_API_KEY"

    for reserved in ("iO", "default", "Bonzai"):
        with pytest.raises(ValueError, match="reserved"):
            installer.add_client_alias(reserved, "client-value")
    assert "io" not in installer._load_config()["model_aliases"]


def test_config_edits_keep_user_comments_when_hermes_is_available(tmp_path):
    installer = load_installer(tmp_path)
    if installer._hermes_config_writer() is None:
        pytest.skip("run with Hermes' own Python to exercise its config writer")
    installer.CONFIG_FILE.write_text("# my notes\nmodel:\n  provider: openrouter  # keep\n")

    installer.configure_bonzai_defaults()

    text = installer.CONFIG_FILE.read_text()
    assert "# my notes" in text
    assert "# keep" in text
    assert installer._load_config()["model"]["provider"] == "openrouter"


def test_config_is_never_rewritten_without_a_yaml_parser(tmp_path, monkeypatch):
    installer = load_installer(tmp_path)
    original = "model:\n  provider: openrouter\n  nested:\n    deep: true\n"
    installer.CONFIG_FILE.write_text(original)
    monkeypatch.setattr(installer, "yaml", None)

    with pytest.raises(RuntimeError, match="PyYAML is not available"):
        installer.configure_bonzai_defaults()

    assert installer.CONFIG_FILE.read_text() == original


def test_check_flags_client_keys_left_in_the_credential_pool(env):
    home, installer, _providers = env
    installer.configure_bonzai_defaults("synthetic-value")
    installer.do_install()
    assert installer.do_check() == 0

    (home / "auth.json").write_text(json.dumps({"credential_pool": {"bonzai": [
        {"id": "a", "source": "env:BONZAI_API_KEY"},
        {"id": "b", "source": "manual", "label": "Landal"},
    ]}}))

    assert installer.pooled_client_keys() == 1
    assert installer.do_check() == 1


@pytest.mark.parametrize("missing", [
    ".env",
    "plugins/model-providers/bonzai/__init__.py",
    "plugins/model-providers/bonzai/plugin.yaml",
    "plugins/bonzai-key-manager/dashboard/plugin_api.py",
    "plugins/bonzai-key-manager/plugin.yaml",
    "desktop-plugins/bonzai-key-manager/plugin.js",
])
def test_health_check_rejects_missing_required_artifacts(env, missing, capsys):
    home, installer, _providers = env
    installer.configure_bonzai_defaults("synthetic-value")
    installer.do_install()
    assert installer.do_check() == 0
    capsys.readouterr()
    (home / missing).unlink()
    assert installer.do_check() == 1
    assert "everything is healthy" not in capsys.readouterr().out


@pytest.mark.parametrize("kind", ["backend", "standalone"])
def test_health_check_rejects_wrong_provider_manifest_kind(env, kind):
    _home, installer, _providers = env
    installer.configure_bonzai_defaults("synthetic-value")
    installer.do_install()
    (installer.PLUGIN_DIR / "plugin.yaml").write_text(f"name: bonzai\nkind: {kind}\n")
    assert installer.do_check() == 1


def test_health_check_detects_stale_manifest(env):
    _home, installer, _providers = env
    installer.configure_bonzai_defaults("synthetic-value")
    installer.do_install()
    manifest = installer.PLUGIN_DIR / "plugin.yaml"
    manifest.write_text(manifest.read_text() + "\n# stale copy\n")
    assert installer.do_check() == 1


def test_health_check_reports_invalid_config_without_traceback(env, capsys):
    _home, installer, _providers = env
    installer.configure_bonzai_defaults("synthetic-value")
    installer.do_install()
    installer.CONFIG_FILE.write_text("plugins: []")
    assert installer.do_check() == 1
    assert "mapping" in capsys.readouterr().out


def test_check_flags_a_stale_installed_copy(env):
    _home, installer, _providers = env
    installer.do_install()
    assert installer.stale_installed_files() == []

    installer.APP_DESKTOP_PLUGIN_FILE.write_text("// older build")

    assert installer.stale_installed_files() == ["desktop-plugins/bonzai-key-manager/plugin.js"]
    assert installer.do_check() == 1



class _Run:
    def __init__(self, stdout="", returncode=0):
        self.stdout, self.stderr, self.returncode = stdout, "", returncode


def _fake_gateway(monkeypatch, installer, status_text, restart_code=0):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv[-1])
        return _Run(status_text) if argv[-1] == "status" else _Run(returncode=restart_code)

    monkeypatch.delenv("BONZAI_SKIP_GATEWAY_RESTART", raising=False)
    monkeypatch.setattr(installer, "_hermes_cli", lambda: ["hermes"])
    monkeypatch.setattr(installer.subprocess, "run", run)
    return calls


def test_install_restarts_a_running_gateway_so_the_new_backend_loads(tmp_path, monkeypatch):
    installer = load_installer(tmp_path)
    calls = _fake_gateway(monkeypatch, installer, "✓ Gateway is running (PID: 1)")
    assert installer.restart_running_gateway() is True
    assert calls == ["status", "restart"]


def test_install_leaves_a_stopped_gateway_alone(tmp_path, monkeypatch):
    installer = load_installer(tmp_path)
    calls = _fake_gateway(monkeypatch, installer, "✗ Gateway is not running")
    assert installer.restart_running_gateway() is False
    assert calls == ["status"]


def test_failed_gateway_restart_is_reported_not_raised(tmp_path, monkeypatch, capsys):
    installer = load_installer(tmp_path)
    _fake_gateway(monkeypatch, installer, "✓ Gateway is running (PID: 1)", restart_code=1)
    assert installer.restart_running_gateway() is False
    assert "did not complete" in capsys.readouterr().out


def test_install_tells_the_user_to_restart_when_it_could_not(tmp_path, monkeypatch, capsys):
    installer = load_installer(tmp_path)
    installer.do_install()
    assert "hermes gateway restart" in capsys.readouterr().out
