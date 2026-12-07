#!/usr/bin/env python3
"""Cross-platform installer for the Bonzai Hermes provider and Key Manager.

Works on macOS, Linux and Windows. Requires Hermes >= 0.23.3.

Usage:
    python install.py                # install or update in place (default)
    python install.py --interactive  # interactive wizard (API key & defaults)
    python install.py --add-alias    # add a client-specific API key alias
    python install.py --update       # git pull (if a checkout) + reinstall
    python install.py --uninstall    # remove plugin, key manager, and cache
    python install.py --check        # health check

What it does on install:
    1. Copies `bonzai/` into ~/.hermes/plugins/model-providers/bonzai/
    2. Copies `key-manager/` backend (without `desktop/`) into
       ~/.hermes/plugins/bonzai-key-manager/ and enables it
    3. Installs `desktop/plugin.js` app-level into
       ~/.hermes/desktop-plugins/bonzai-key-manager/plugin.js (active by default)
       and removes stale profile-scoped copies or pre-2.12 providers.py overlays
    4. Migrates any 1.x manual client keys out of the Bonzai credential pool
       into isolated `.env` + `model_aliases` entries
    5. Configures Bonzai defaults and the `io` alias in config.yaml
    6. Clears the provider model cache

Honors the HERMES_HOME environment variable; falls back to ~/.hermes.
"""

from __future__ import annotations

import argparse
import getpass
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

# ---------------------------------------------------------------------------
# Path resolution
# ---------------------------------------------------------------------------

SCRIPT_DIR = Path(__file__).resolve().parent
HERMES_HOME = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))


def resolve_hermes_root(profile_home: Path) -> Path:
    """Resolve the shared Hermes root independently of a profile-scoped home."""
    if profile_home.parent.name == "profiles":
        return profile_home.parent.parent
    return profile_home


HERMES_ROOT = resolve_hermes_root(HERMES_HOME)
PLUGIN_DIR = HERMES_HOME / "plugins" / "model-providers" / "bonzai"
KEY_MANAGER_ID = "bonzai-key-manager"
KEY_MANAGER_DIR = HERMES_HOME / "plugins" / KEY_MANAGER_ID
APP_DESKTOP_PLUGIN_DIR = HERMES_ROOT / "desktop-plugins" / KEY_MANAGER_ID
APP_DESKTOP_PLUGIN_FILE = APP_DESKTOP_PLUGIN_DIR / "plugin.js"
PROFILE_DESKTOP_PLUGIN_DIR = HERMES_HOME / "desktop-plugins" / KEY_MANAGER_ID

BONZAI_BASE_URL = "https://api-v2.bonzai.iodigital.com"
DEFAULT_MODEL = "gpt-6-luna"  # Luna 6.0
# 0.23.3 ships persistence_assembly (public lineage reads used by the Key Manager).
MIN_HERMES_VERSION = (0, 23, 3)
RESERVED_ALIASES = frozenset({"io", "default", "bonzai", "bonzai-api-key"})


def resolve_providers_file(root: Path) -> Path:
    """Discover Hermes source without importing Hermes or loading profile secrets."""
    conventional = root / "hermes-agent" / "hermes_cli" / "providers.py"
    for candidate in (conventional, Path(sys.prefix).parent / "hermes_cli" / "providers.py"):
        if candidate.is_file():
            return candidate
    try:
        spec = importlib.util.find_spec("hermes_cli")
        for location in (spec.submodule_search_locations or []) if spec else []:
            candidate = Path(location) / "providers.py"
            if candidate.is_file():
                return candidate
    except (ImportError, ValueError, AttributeError):
        pass
    return conventional


PROVIDERS_FILE = resolve_providers_file(HERMES_ROOT)
CACHE_FILE = HERMES_HOME / "provider_models_cache.json"
SOURCE_PLUGIN = SCRIPT_DIR / "bonzai"
SOURCE_KEY_MANAGER = SCRIPT_DIR / "key-manager"
SOURCE_DESKTOP_PLUGIN = SOURCE_KEY_MANAGER / "desktop" / "plugin.js"
CONFIG_FILE = HERMES_HOME / "config.yaml"
ENV_FILE = HERMES_HOME / ".env"


# ---------------------------------------------------------------------------
# Python runtime and PyYAML self-healing
# ---------------------------------------------------------------------------

def _find_hermes_python() -> Path | None:
    """Locate the Python executable inside Hermes' own virtualenv."""
    roots = [
        HERMES_ROOT / "hermes-agent",
        HERMES_ROOT,
        Path.home() / ".hermes" / "hermes-agent",
        Path.home() / ".local" / "share" / "hermes-agent",
        Path.home() / "AppData" / "Local" / "hermes-agent",
    ]
    for root in roots:
        for venv in (".venv", "venv"):
            for executable in ("bin/python3", "bin/python", "Scripts/python.exe"):
                candidate = root / venv / executable
                if candidate.is_file():
                    return candidate
    return None


def _load_hermes_yaml():
    """Load Hermes' YAML wrapper from the source tree used by its runtime."""
    source = PROVIDERS_FILE.parent.parent / "hermes_yaml.py"
    if not source.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("_bonzai_hermes_yaml", source)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception:
        return None


try:
    import yaml
except ImportError:
    _hermes_py = _find_hermes_python()
    if _hermes_py and Path(sys.executable).resolve() != _hermes_py.resolve():
        try:
            os.execv(str(_hermes_py), [str(_hermes_py)] + sys.argv)
        except Exception:
            pass
    yaml = _load_hermes_yaml()


# ---------------------------------------------------------------------------
# Output styling
# ---------------------------------------------------------------------------

_U = "utf" in (sys.stdout.encoding or "").lower()
OK = "\u2705 " if _U else "[OK] "
INFO = "\u2139\ufe0f  " if _U else "[i] "
WARN = "\u26a0\ufe0f  " if _U else "[!] "


def log(msg: str) -> None:
    print(msg, flush=True)


# ---------------------------------------------------------------------------
# Legacy cleanup & cache helpers
# ---------------------------------------------------------------------------

def remove_legacy_overlay() -> None:
    """Strip any leftover HermesOverlay patch written by pre-2.12 installers."""
    if not PROVIDERS_FILE.is_file():
        return
    try:
        content = PROVIDERS_FILE.read_text(encoding="utf-8")
        # Linear-time match without nested quantifiers (avoids backtracking on malformed files).
        pattern = r'\n[ \t]*"bonzai":\s*HermesOverlay\((?:[^()]|\([^()]*\))*\),'
        new_content, count = re.subn(pattern, "", content, count=1)
        if not count:
            return
        mode = PROVIDERS_FILE.stat().st_mode & 0o777
        fd, temporary = tempfile.mkstemp(prefix=".providers_", suffix=".tmp", dir=PROVIDERS_FILE.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(new_content)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, mode)
            os.replace(temporary, PROVIDERS_FILE)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
        log(f"{OK}Removed legacy HermesOverlay entry from providers.py")
    except OSError as exc:
        log(f"{WARN}Could not clean legacy HermesOverlay entry in {PROVIDERS_FILE}: {exc}")


def _legacy_profile_desktop_dirs() -> list[Path]:
    """Return profile-scoped desktop-plugins/<id> dirs that could shadow the app-level plugin."""
    found: list[Path] = []
    seen: set[Path] = {APP_DESKTOP_PLUGIN_DIR}
    if PROFILE_DESKTOP_PLUGIN_DIR not in seen:
        seen.add(PROFILE_DESKTOP_PLUGIN_DIR)
        if PROFILE_DESKTOP_PLUGIN_DIR.exists():
            found.append(PROFILE_DESKTOP_PLUGIN_DIR)
    profiles_dir = HERMES_ROOT / "profiles"
    if profiles_dir.is_dir():
        for profile_dir in sorted(profiles_dir.iterdir()):
            candidate = profile_dir / "desktop-plugins" / KEY_MANAGER_ID
            if candidate not in seen and candidate.exists():
                seen.add(candidate)
                found.append(candidate)
    return found


def _all_homes() -> list[Path]:
    """The shared root plus every profile home under it."""
    homes = [HERMES_ROOT]
    profiles_dir = HERMES_ROOT / "profiles"
    if profiles_dir.is_dir():
        homes.extend(sorted(p for p in profiles_dir.iterdir() if p.is_dir()))
    return homes


def _stale_package_desktop_halves() -> list[Path]:
    """plugins/<id>/desktop dirs in any home: Electron would pair them as an opt-in unified half."""
    found = []
    for home in _all_homes():
        candidate = home / "plugins" / KEY_MANAGER_ID / "desktop"
        if candidate.is_dir() and not candidate.is_symlink():
            found.append(candidate)
    return found


def _app_desktop_marker() -> Path:
    return APP_DESKTOP_PLUGIN_DIR / ".hermes-package.json"


def _cleanup_legacy_profile_desktop_copies() -> None:
    """Remove stale profile-scoped desktop-plugins copies (desktop plugins are app-level)."""
    for folder in _legacy_profile_desktop_dirs():
        if folder.is_symlink():
            continue
        shutil.rmtree(folder)
        log(f"{OK}Removed legacy profile-scoped desktop plugin copy at {folder}")
    for folder in _stale_package_desktop_halves():
        shutil.rmtree(folder)
        log(f"{OK}Removed stale unified-package desktop half at {folder}")


def _install_desktop_plugin() -> None:
    """Install the Desktop companion at app-level desktop-plugins/ (active by default)."""
    if APP_DESKTOP_PLUGIN_DIR.is_symlink():
        log(f"{INFO}Keeping symlinked desktop plugin at {APP_DESKTOP_PLUGIN_DIR}")
        return
    APP_DESKTOP_PLUGIN_DIR.mkdir(parents=True, exist_ok=True)
    # Remove any unified-package marker so Hermes Desktop keeps defaultEnabled=true.
    marker = _app_desktop_marker()
    if marker.is_file():
        marker.unlink()
    shutil.copy2(SOURCE_DESKTOP_PLUGIN, APP_DESKTOP_PLUGIN_FILE)
    _cleanup_legacy_profile_desktop_copies()


def _other_homes_with_backend() -> list[Path]:
    """Homes other than this one that still have the Key Manager backend installed."""
    current = HERMES_HOME.resolve()
    return [
        home for home in _all_homes()
        if home.resolve() != current and (home / "plugins" / KEY_MANAGER_ID / "plugin.yaml").is_file()
    ]


def _remove_desktop_plugin() -> None:
    # The Desktop UI is app-level and shared: keep it while another profile still uses the backend.
    others = _other_homes_with_backend()
    if others:
        log(f"{INFO}Keeping shared Desktop extension; still used by: {', '.join(str(h) for h in others)}")
    elif APP_DESKTOP_PLUGIN_DIR.exists() and not APP_DESKTOP_PLUGIN_DIR.is_symlink():
        shutil.rmtree(APP_DESKTOP_PLUGIN_DIR)
        log(f"{OK}Removed {APP_DESKTOP_PLUGIN_DIR}")
    _cleanup_legacy_profile_desktop_copies()


def clear_cache() -> None:
    if CACHE_FILE.is_file():
        CACHE_FILE.unlink()
        log(f"{OK}Cleared model cache.")


# ---------------------------------------------------------------------------
# Configuration & .env helpers
# ---------------------------------------------------------------------------

def _require_yaml() -> None:
    if yaml is None:
        raise RuntimeError(
            "PyYAML is not available and Hermes' YAML parser could not be loaded, "
            "so config.yaml was left untouched. "
            "Run the Install-Bonzai-Model-Provider launcher, or use Hermes' Python "
            "(for example: ~/.hermes/hermes-agent/.venv/bin/python3 install.py)."
        )


def _load_config() -> dict:
    _require_yaml()
    if not CONFIG_FILE.is_file():
        return {}
    try:
        config = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise RuntimeError(f"Hermes config at {CONFIG_FILE} is invalid YAML") from exc
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise RuntimeError(f"Hermes config at {CONFIG_FILE} must contain a YAML mapping")
    for section in ("plugins", "model_aliases"):
        if section in config and not isinstance(config[section], dict):
            raise RuntimeError(f"Hermes config '{section}' value must be a mapping")
    if "model" in config and not isinstance(config["model"], (dict, str)):
        raise RuntimeError("Hermes config 'model' value must be a mapping or model name")
    for field in ("enabled", "disabled"):
        entries = config.get("plugins", {}).get(field, [])
        if not isinstance(entries, list) or not all(isinstance(item, str) for item in entries):
            raise RuntimeError(f"Hermes plugins.{field} must be lists of strings")
    return config


def _hermes_config_writer():
    """Hermes' own comment-preserving config writer, or None when unavailable."""
    source = Path(sys.prefix).resolve().parent
    if not (source / "hermes_cli" / "config.py").is_file():
        return None
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))
    try:
        from hermes_cli.config import atomic_config_write
    except Exception:
        return None
    return atomic_config_write


def _save_config(config: dict) -> None:
    _require_yaml()
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    writer = _hermes_config_writer()
    if writer is not None:
        writer(CONFIG_FILE, config)
        return
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=CONFIG_FILE.parent, delete=False
    ) as handle:
        yaml.safe_dump(config, handle, sort_keys=False)
        handle.flush()
        os.fsync(handle.fileno())
        temporary = Path(handle.name)
    temporary.replace(CONFIG_FILE)


def set_key_manager_enabled(enabled: bool) -> None:
    """Toggle only our backend key while preserving every other plugin entry."""
    config = _load_config()
    plugins = config.setdefault("plugins", {})
    if not isinstance(plugins, dict):
        raise RuntimeError("Hermes config 'plugins' value must be a mapping")
    enabled_plugins = plugins.get("enabled", [])
    disabled_plugins = plugins.get("disabled", [])
    if not isinstance(enabled_plugins, list) or not isinstance(disabled_plugins, list):
        raise RuntimeError("Hermes plugins.enabled and plugins.disabled must be lists")
    enabled_set = set(enabled_plugins)
    disabled_set = set(disabled_plugins)
    if enabled:
        enabled_set.add(KEY_MANAGER_ID)
        disabled_set.discard(KEY_MANAGER_ID)
    else:
        enabled_set.discard(KEY_MANAGER_ID)
        disabled_set.discard(KEY_MANAGER_ID)
    plugins["enabled"] = sorted(enabled_set)
    if "disabled" in plugins or disabled_set:
        plugins["disabled"] = sorted(disabled_set)
    _save_config(config)


def key_manager_enabled() -> bool:
    config = _load_config()
    plugins = config.get("plugins", {})
    if not isinstance(plugins, dict):
        return False
    enabled = plugins.get("enabled", [])
    disabled = plugins.get("disabled", [])
    return (
        isinstance(enabled, list)
        and isinstance(disabled, list)
        and KEY_MANAGER_ID in enabled
        and KEY_MANAGER_ID not in disabled
    )


def get_env_var(var_name: str) -> str | None:
    """Read a variable from ~/.hermes/.env."""
    if not ENV_FILE.is_file():
        return None
    for line in ENV_FILE.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == var_name:
            return v.strip().strip("\"'")
    return None


def set_env_var(var_name: str, value: str) -> None:
    """Set or update a variable in ~/.hermes/.env atomically, owner-only."""
    ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    value = value.replace("\r", "").replace("\n", "")
    lines: list[str] = []
    found = False
    if ENV_FILE.is_file():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("export "):
                stripped = stripped[len("export "):].lstrip()
            if not stripped.startswith("#") and "=" in stripped:
                k, _ = stripped.split("=", 1)
                if k.strip() == var_name:
                    if not found:
                        lines.append(f"{var_name}={value}")
                    found = True
                    continue
            lines.append(line)

    if not found:
        lines.append(f"{var_name}={value}")

    fd, temporary = tempfile.mkstemp(prefix=".env_", suffix=".tmp", dir=ENV_FILE.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines).strip() + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, ENV_FILE)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def configure_bonzai_defaults(api_key: str | None = None) -> None:
    """Add Bonzai defaults without switching an existing unrelated provider."""
    config = _load_config()
    if api_key:
        set_env_var("BONZAI_API_KEY", api_key)
        log(f"{OK}BONZAI_API_KEY saved to {ENV_FILE}")

    model_cfg = config.setdefault("model", {})
    if isinstance(model_cfg, dict) and (
        model_cfg.get("provider") == "bonzai" or not model_cfg
    ):
        model_cfg["provider"] = "bonzai"
        model_cfg.setdefault("base_url", BONZAI_BASE_URL)
        if not model_cfg.get("default"):
            model_cfg["default"] = DEFAULT_MODEL

    aliases = config.setdefault("model_aliases", {})
    if isinstance(aliases, dict) and "io" not in aliases:
        default_model = (
            model_cfg.get("default", DEFAULT_MODEL)
            if isinstance(model_cfg, dict) and model_cfg.get("provider") == "bonzai"
            else DEFAULT_MODEL
        )
        aliases["io"] = {"model": default_model, "provider": "bonzai"}

    _save_config(config)
    log(f"{OK}Bonzai alias 'io' configured in {CONFIG_FILE}; existing model selection preserved.")


def slugify(name: str) -> str:
    """Alias name for a client label; matches the Key Manager backend."""
    slug = re.sub(r"[\s_]+", "-", name.strip().lower())
    slug = re.sub(r"[^a-z0-9-]", "", slug)
    return re.sub(r"-{2,}", "-", slug).strip("-")


def _env_assignment_exists(var_name: str) -> bool:
    """Include empty/exported assignments when rejecting an orphan collision."""
    if not ENV_FILE.is_file():
        return False
    pattern = rf"^\s*(?:export\s+)?{re.escape(var_name)}\s*="
    return any(re.match(pattern, line) for line in ENV_FILE.read_text(encoding="utf-8").splitlines())


def _restore_installer_file(path: Path, snapshot: tuple[bytes, int] | None) -> None:
    """Restore an installer-owned snapshot atomically, without reparsing secrets."""
    if snapshot is None:
        path.unlink(missing_ok=True)
        return
    content, mode = snapshot
    fd, temporary = tempfile.mkstemp(prefix=".bonzai-rollback-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


@contextmanager
def _installer_config_transaction():
    """Rollback only this installer's exact .env/config targets on write failure."""
    snapshots = {
        path: (path.read_bytes(), path.stat().st_mode & 0o777) if path.exists() else None
        for path in (ENV_FILE, CONFIG_FILE)
    }
    try:
        yield
    except BaseException:
        for path, snapshot in snapshots.items():
            _restore_installer_file(path, snapshot)
        raise


def add_client_alias(name: str, api_key: str, model: str = DEFAULT_MODEL) -> str:
    """Add a client-specific API key and alias, isolated from pool rotation."""
    clean_name = slugify(name)
    if not clean_name:
        raise ValueError("Invalid alias name. Please use letters, numbers, and hyphens only.")
    if clean_name in RESERVED_ALIASES:
        raise ValueError(f"'{clean_name}' is reserved for the default iO key. Choose a client name.")

    env_var = f"BONZAI_{clean_name.upper().replace('-', '_')}_API_KEY"
    config = _load_config()
    aliases = config.setdefault("model_aliases", {})
    if not isinstance(aliases, dict):
        aliases = {}
        config["model_aliases"] = aliases
    if clean_name in aliases:
        raise ValueError(f"Alias '{clean_name}' already exists. Choose a different name.")
    if _env_assignment_exists(env_var):
        raise ValueError(f"Environment variable '{env_var}' already exists. Choose a different name.")

    aliases[clean_name] = {
        "model": model.strip(),
        "provider": "custom",
        "base_url": BONZAI_BASE_URL,
        "key_env": env_var,
        "label": name.strip(),
    }
    with _installer_config_transaction():
        set_env_var(env_var, api_key.strip())
        _save_config(config)
    log(f"{OK}{env_var} saved to {ENV_FILE}")
    log(f"{OK}Client alias '{clean_name}' added to {CONFIG_FILE}")
    log(f"{INFO}Use directly in chat: /model {clean_name}")
    return clean_name


# ---------------------------------------------------------------------------
# Interactive wizards
# ---------------------------------------------------------------------------

def prompt_api_key_if_needed() -> str | None:
    """Prompt for the Bonzai API key with options to move an existing key."""
    existing_key = get_env_var("BONZAI_API_KEY")
    if existing_key:
        masked = existing_key[:8] + "..." + existing_key[-4:] if len(existing_key) > 12 else "***"
        log(f"{INFO}Existing Bonzai API key found ({masked}).")
        log("  [1] Keep as default iO key (Recommended)")
        log("  [2] Assign this existing key to a specific client/project alias (e.g. landal)")
        log("  [3] Replace with a new key")
        try:
            choice = input("Select an option (1-3) [1]: ").strip() or "1"
            if choice == "1":
                return None
            if choice == "2":
                client_name = input("Client / project name (e.g. landal, heineken): ").strip()
                if not client_name:
                    return None
                model = input(f"Preferred model for this project [{DEFAULT_MODEL}]: ").strip() or DEFAULT_MODEL
                log("A different default iO key is required to move this key to a client.")
                new_key = getpass.getpass("New default Bonzai API Key (Enter cancels the move): ").strip()
                if not new_key or new_key == existing_key:
                    log(f"{WARN}Key move cancelled; no client alias was created.")
                    return None
                try:
                    with _installer_config_transaction():
                        slug = add_client_alias(client_name, existing_key, model)
                        set_env_var("BONZAI_API_KEY", new_key)
                except ValueError as exc:
                    log(f"{WARN}{exc}")
                    return None
                log(f"{OK}Moved existing key to alias '{slug}' and replaced the default key.")
                return new_key
        except (EOFError, KeyboardInterrupt):
            return None

    log("")
    log("Get your Bonzai API key at: https://bonzai.iodigital.com/")
    try:
        key = getpass.getpass("Paste your Bonzai API Key here: ").strip()
        if key:
            return key
    except (EOFError, KeyboardInterrupt):
        pass
    return None


def interactive_add_alias() -> None:
    log("")
    log("====================================================")
    log("  Add a Client-Specific Bonzai Alias")
    log("====================================================")
    try:
        name = input("Client name (e.g. landal, heineken): ").strip()
        if not name:
            log(f"{WARN}No name provided. Operation cancelled.")
            return

        existing_key = get_env_var("BONZAI_API_KEY")
        key = ""
        if existing_key:
            masked = existing_key[:8] + "..." + existing_key[-4:] if len(existing_key) > 12 else "***"
            use_existing = input(f"Use existing default key ({masked}) for this alias? [y/N]: ").strip().lower()
            if use_existing in ("y", "yes"):
                key = existing_key

        if not key:
            key = getpass.getpass(f"Paste the Bonzai API Key for '{name}': ").strip()
        if not key:
            log(f"{WARN}No key provided. Operation cancelled.")
            return
        model = input(f"Preferred model [{DEFAULT_MODEL}]: ").strip() or DEFAULT_MODEL
        slug = add_client_alias(name, key, model)
        log("")
        log(f"{OK}Success! In Hermes chat, switch anytime with: /model {slug}")
    except ValueError as exc:
        log(f"{WARN}{exc}")
    except (EOFError, KeyboardInterrupt):
        log("\nCancelled.")


def interactive_menu() -> None:
    while True:
        log("")
        log("====================================================")
        log("  iO Bonzai Setup for Hermes")
        log("====================================================")
        log("[1] Install / Update Bonzai (Recommended)")
        log("[2] Add a Client Alias (Multiple API Keys)")
        log("[3] Check Installation Health (--check)")
        log("[4] Uninstall Bonzai (--uninstall)")
        log("[5] Exit")
        log("----------------------------------------------------")
        try:
            choice = input("Select an option (1-5) [1]: ").strip() or "1"
        except (EOFError, KeyboardInterrupt):
            log("\nGoodbye!")
            return

        if choice == "1":
            do_install(interactive=True)
            break
        elif choice == "2":
            interactive_add_alias()
        elif choice == "3":
            do_check()
        elif choice == "4":
            do_uninstall()
            break
        elif choice == "5":
            break
        else:
            log(f"{WARN}Invalid choice. Please choose 1-5.")


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

_COPY_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store")
_COPY_IGNORE_BACKEND = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store", "desktop")


def _is_manual_pool_row(row) -> bool:
    """Manual API-key rows only, matching Hermes' own source test; OAuth/device-code rows stay."""
    if not isinstance(row, dict):
        return False
    source = str(row.get("source", "")).strip().lower()
    if not (source == "manual" or source.startswith("manual:")):
        return False
    return str(row.get("auth_type") or "api_key").strip().lower() == "api_key"


def _is_own_bonzai_alias(entry) -> bool:
    return (
        isinstance(entry, dict)
        and str(entry.get("provider", "")).strip() == "custom"
        and str(entry.get("base_url", "")).strip().rstrip("/") == BONZAI_BASE_URL
        and bool(re.fullmatch(r"BONZAI_[A-Z0-9_]+_API_KEY", str(entry.get("key_env", "")).strip()))
    )


def _legacy_pool_slug(
    row: dict,
    aliases: dict,
    api_key: str,
    claimed: set[str],
    planned_secrets: dict[str, str],
) -> str:
    row_id = slugify(str(row.get("id") or ""))[:16] or "key"
    base = slugify(str(row.get("label") or ""))
    if not base or base in RESERVED_ALIASES:
        base = f"client-{row_id}"
    candidates = [base, f"{base}-{row_id}"] + [f"{base}-{row_id}-{i}" for i in range(2, 50)]
    for candidate in candidates:
        if candidate in RESERVED_ALIASES:
            continue
        existing = aliases.get(candidate)
        env_var = f"BONZAI_{candidate.upper().replace('-', '_')}_API_KEY"
        known_val = planned_secrets.get(env_var) if env_var in planned_secrets else get_env_var(env_var)
        if candidate in claimed:
            if known_val == api_key:
                return candidate
            continue
        if existing is None:
            if not _env_assignment_exists(env_var) or known_val == api_key:
                return candidate
        elif _is_own_bonzai_alias(existing):
            existing_env = str(existing.get("key_env") or "").strip()
            existing_val = planned_secrets.get(existing_env) if existing_env in planned_secrets else (
                get_env_var(existing_env) if existing_env else None
            )
            # Merge only into an alias that already holds this exact key; a different
            # key under the same label gets its own alias instead of being dropped.
            if existing_val == api_key:
                return candidate
    return f"client-{row_id}"


def _remove_pool_rows(auth_file: Path, row_ids: list[str], remaining: list) -> bool:
    """Drop pool rows by id. Prefer Hermes' public writer; else lock, reread and replace atomically."""
    if not row_ids:
        return True
    source = PROVIDERS_FILE.parent.parent
    if (source / "hermes_cli" / "auth.py").is_file():
        if str(source) not in sys.path:
            sys.path.insert(0, str(source))
        try:
            from hermes_cli.auth import write_credential_pool
        except ImportError:
            pass  # Not Hermes' Python: fall through to the locked file update.
        else:
            try:
                # Hermes merges back rows added concurrently; removed_ids drops only ours.
                write_credential_pool("bonzai", remaining, removed_ids=row_ids)
                return True
            except Exception as exc:  # e.g. lock timeout: never write behind Hermes' back
                log(f"{WARN}Hermes could not update its credential pool: {exc}")
                return False
    return _locked_pool_update(auth_file, set(row_ids))


def _locked_pool_update(auth_file: Path, row_ids: set[str]) -> bool:
    """Fallback when Hermes' modules cannot be imported: same lock file Hermes uses, fresh read."""
    lock_path = auth_file.with_name("auth.lock")
    if os.name == "nt":
        log(f"{WARN}Run the installer with Hermes' Python to clean the credential pool on Windows.")
        return False
    try:
        with open(lock_path, "a+") as lock:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            store = json.loads(auth_file.read_text(encoding="utf-8"))  # reread under the lock
            pool = store.get("credential_pool")
            rows = pool.get("bonzai") if isinstance(pool, dict) else None
            if not isinstance(rows, list):
                return True
            pool["bonzai"] = [r for r in rows if not (isinstance(r, dict) and str(r.get("id") or "") in row_ids)]
            fd, temporary = tempfile.mkstemp(prefix=".auth_", suffix=".tmp", dir=auth_file.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(json.dumps(store, indent=2) + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.chmod(temporary, 0o600)
                os.replace(temporary, auth_file)
            except BaseException:
                Path(temporary).unlink(missing_ok=True)
                raise
            return True
    except (OSError, ValueError) as exc:
        log(f"{WARN}Could not lock {auth_file} ({exc}); a running Hermes may hold it.")
        return False


def migrate_legacy_pool_entries() -> int:
    """Move 1.x manual Bonzai credential-pool rows into isolated .env + model_aliases.

    Uses Hermes' public ``write_credential_pool(..., removed_ids=...)`` when Hermes'
    modules import; otherwise a locked, re-read, atomic ``auth.json`` update. Rows
    holding the default ``BONZAI_API_KEY`` are dropped rather than made a client.
    """
    auth_file = HERMES_HOME / "auth.json"
    if not auth_file.is_file():
        return 0
    try:
        store = json.loads(auth_file.read_text(encoding="utf-8"))
    except Exception:
        return 0
    pool = store.get("credential_pool")
    rows = pool.get("bonzai") if isinstance(pool, dict) else None
    if not isinstance(rows, list):
        return 0
    manual_rows = [row for row in rows if _is_manual_pool_row(row)]
    if not manual_rows:
        return 0

    config = _load_config()
    aliases = config.setdefault("model_aliases", {})
    model_cfg = config.get("model")
    default_model = (
        str(model_cfg.get("default") or DEFAULT_MODEL)
        if isinstance(model_cfg, dict) and model_cfg.get("provider") == "bonzai"
        else DEFAULT_MODEL
    )

    migrated_ids: list[str] = []
    remaining = [row for row in rows if not _is_manual_pool_row(row)]
    default_key = (get_env_var("BONZAI_API_KEY") or "").strip()
    pending_secrets: list[tuple[str, str]] = []
    planned_secrets: dict[str, str] = {}
    claimed: set[str] = set()
    moved = dropped = 0

    for row in manual_rows:
        api_key = str(row.get("access_token") or row.get("api_key") or "").strip()
        row_id = str(row.get("id") or "").strip()
        if not api_key or (default_key and api_key == default_key):
            # Empty rows and duplicates of the default iO key are dropped, never turned into a client.
            if row_id:
                migrated_ids.append(row_id)
            dropped += 1
            continue
        slug = _legacy_pool_slug(row, aliases, api_key, claimed, planned_secrets)
        claimed.add(slug)
        env_var = f"BONZAI_{slug.upper().replace('-', '_')}_API_KEY"
        existing = aliases.get(slug)
        if isinstance(existing, dict) and _is_own_bonzai_alias(existing):
            existing.setdefault("label", str(row.get("label") or slug))
            existing_env = str(existing.get("key_env") or env_var).strip()
            if not get_env_var(existing_env) and existing_env not in planned_secrets:
                pending_secrets.append((existing_env, api_key))
                planned_secrets[existing_env] = api_key
        else:
            if not get_env_var(env_var) and env_var not in planned_secrets:
                pending_secrets.append((env_var, api_key))
                planned_secrets[env_var] = api_key
            aliases[slug] = {
                "model": default_model,
                "provider": "custom",
                "base_url": BONZAI_BASE_URL,
                "key_env": env_var,
                "label": str(row.get("label") or slug),
            }
        if row_id:
            migrated_ids.append(row_id)
        moved += 1

    with _installer_config_transaction():
        for env_var, api_key in pending_secrets:
            set_env_var(env_var, api_key)
        _save_config(config)

    # Remove migrated rows from the pool only after .env + config.yaml succeeded.
    if not _remove_pool_rows(auth_file, migrated_ids, remaining):
        log(f"{WARN}Client keys were copied to isolated aliases, but the old pool rows could not be removed safely.")
        log("   Close Hermes Desktop and run 'python install.py' again, or check with 'python install.py --check'.")
        return moved

    if moved:
        log(f"{OK}Migrated {moved} legacy pooled client key(s) into isolated aliases")
    if dropped:
        log(f"{OK}Removed {dropped} redundant Bonzai pool entr{'y' if dropped == 1 else 'ies'} (empty or the default iO key)")
    return moved


def _hermes_cli() -> list[str] | None:
    """argv prefix for the Hermes CLI: the `hermes` launcher, else Hermes' Python."""
    launcher = shutil.which("hermes")
    if launcher:
        return [launcher]
    python = _find_hermes_python()
    return [str(python), "-m", "hermes_cli.main"] if python else None


def restart_running_gateway() -> bool:
    """Restart a running Hermes gateway so it loads the new Key Manager backend.

    Hermes reloads the Desktop UI from disk but mounts the backend router only
    once, when the process starts. Without a restart the new UI talks to the old
    routes and key switching fails with a bare 404. Returns True only when a
    running gateway was restarted; never raises.
    """
    if os.environ.get("BONZAI_SKIP_GATEWAY_RESTART") == "1":
        return False
    cli = _hermes_cli()
    if cli is None:
        return False
    try:
        status = subprocess.run(
            [*cli, "gateway", "status"], capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    output = f"{status.stdout}\n{status.stderr}"
    if "Gateway is running" not in output:
        return False
    log(f"{INFO}Restarting the Hermes gateway to load the new Key Manager backend...")
    try:
        # Not captured: Hermes may ask to interrupt live chats, and the user must see that.
        result = subprocess.run([*cli, "gateway", "restart"], timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        log(f"{WARN}Gateway restart failed: {exc}")
        return False
    if result.returncode != 0:
        log(f"{WARN}Gateway restart did not complete (exit {result.returncode}).")
        return False
    log(f"{OK}Gateway restarted")
    return True


def do_install(interactive: bool = False) -> None:
    log("Installing Bonzai Hermes plugin...")
    _load_config()  # Fail before replacing any installed files.

    if not SOURCE_PLUGIN.is_dir() or not SOURCE_KEY_MANAGER.is_dir() or not SOURCE_DESKTOP_PLUGIN.is_file():
        log(f"{WARN}One or more source plugin files are missing from {SCRIPT_DIR}")
        log("   Run this script from inside the repository.")
        sys.exit(1)

    if PLUGIN_DIR.exists():
        log("Existing plugin detected - updating to newest version...")
        shutil.rmtree(PLUGIN_DIR)
    PLUGIN_DIR.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(SOURCE_PLUGIN, PLUGIN_DIR, ignore=_COPY_IGNORE)
    log(f"{OK}Provider files installed to {PLUGIN_DIR}")

    if KEY_MANAGER_DIR.exists():
        shutil.rmtree(KEY_MANAGER_DIR)
    KEY_MANAGER_DIR.parent.mkdir(parents=True, exist_ok=True)
    # Exclude desktop/ from plugins/ so Electron does not register an opt-in unified duplicate.
    shutil.copytree(SOURCE_KEY_MANAGER, KEY_MANAGER_DIR, ignore=_COPY_IGNORE_BACKEND)
    _install_desktop_plugin()
    set_key_manager_enabled(True)
    log(f"{OK}Key Manager backend installed and enabled at {KEY_MANAGER_DIR}")
    log(f"{OK}Key Manager Desktop extension installed at {APP_DESKTOP_PLUGIN_FILE}")

    remove_legacy_overlay()
    migrate_legacy_pool_entries()
    clear_cache()

    api_key = None
    if interactive or (sys.stdin.isatty() and not get_env_var("BONZAI_API_KEY")):
        api_key = prompt_api_key_if_needed()

    configure_bonzai_defaults(api_key=api_key)

    restarted = restart_running_gateway()

    log("")
    log("====================================================")
    log(f"{OK}Installation complete!")
    log("====================================================")
    if restarted:
        log("The Hermes backend now runs the new Key Manager. Quit and reopen Hermes Desktop.")
    else:
        log("Quit Hermes Desktop, run 'hermes gateway restart', then reopen Hermes Desktop.")
        log("   Without the restart the backend keeps the old Key Manager and key switching fails (404).")
    log("Use the Bonzai key button next to the model picker in chat, or '/model io'.")
    log("Run 'python install.py --check' to verify configuration.")


def do_uninstall() -> None:
    log("Uninstalling Bonzai Hermes plugin...")
    _load_config()  # Fail before removing files if the enablement edit is unsafe.

    if PLUGIN_DIR.exists():
        shutil.rmtree(PLUGIN_DIR)
        log(f"{OK}Removed {PLUGIN_DIR}")
    else:
        log(f"{INFO}Plugin dir not found (already removed).")

    if KEY_MANAGER_DIR.exists():
        shutil.rmtree(KEY_MANAGER_DIR)
        log(f"{OK}Removed {KEY_MANAGER_DIR}")
    _remove_desktop_plugin()
    set_key_manager_enabled(False)

    remove_legacy_overlay()
    clear_cache()

    log("")
    log("Uninstall complete. Quit Hermes Desktop, run 'hermes gateway restart', then reopen it.")


def do_update() -> None:
    log("Updating Bonzai Hermes plugin...")

    if (SCRIPT_DIR / ".git").is_dir():
        log("Git checkout detected - pulling latest...")
        try:
            subprocess.run(
                ["git", "-C", str(SCRIPT_DIR), "pull", "--ff-only"],
                check=True,
            )
        except (subprocess.CalledProcessError, FileNotFoundError) as exc:
            raise RuntimeError(f"git pull failed; update aborted: {exc}") from exc
    else:
        log(f"{INFO}Not a git checkout - installing the files in {SCRIPT_DIR} as-is.")

    log("")
    do_install()


def pooled_client_keys() -> int:
    """Count manual Bonzai credential-pool rows that could cause cross-client rotation."""
    auth_file = HERMES_HOME / "auth.json"
    if not auth_file.is_file():
        return 0
    try:
        rows = json.loads(auth_file.read_text(encoding="utf-8")).get("credential_pool", {}).get("bonzai", [])
    except Exception:
        return 0
    return sum(1 for row in rows if _is_manual_pool_row(row))


def stale_installed_files() -> list[str]:
    """Installed copies that no longer match this checkout."""
    pairs = [
        (SOURCE_PLUGIN / "__init__.py", PLUGIN_DIR / "__init__.py"),
        (SOURCE_PLUGIN / "plugin.yaml", PLUGIN_DIR / "plugin.yaml"),
        (SOURCE_KEY_MANAGER / "plugin.yaml", KEY_MANAGER_DIR / "plugin.yaml"),
        (SOURCE_KEY_MANAGER / "dashboard" / "plugin_api.py", KEY_MANAGER_DIR / "dashboard" / "plugin_api.py"),
        (SOURCE_DESKTOP_PLUGIN, APP_DESKTOP_PLUGIN_FILE),
    ]
    stale = []
    for source, installed in pairs:
        if source.is_file() and installed.is_file() and source.read_bytes() != installed.read_bytes():
            base = HERMES_ROOT if installed == APP_DESKTOP_PLUGIN_FILE else HERMES_HOME
            try:
                stale.append(str(installed.relative_to(base)))
            except ValueError:
                stale.append(str(installed))
    return stale


def _hermes_version_str() -> str:
    """Return the installed Hermes version string, or 'unknown'."""
    try:
        from hermes_cli import __version__
        return str(__version__)
    except Exception:
        return "unknown"


def _hermes_version_ok(version_str: str) -> bool:
    """Return True if the version is >= MIN_HERMES_VERSION, or unknown."""
    if version_str == "unknown":
        return True
    try:
        parts = [int(p) for p in re.findall(r"\d+", version_str)[:3]]
        while len(parts) < 3:
            parts.append(0)
        return tuple(parts) >= MIN_HERMES_VERSION
    except Exception:
        return True


def do_check() -> int:
    """Diagnose the installation. Returns a process exit code."""
    problems = 0

    if yaml is None:
        log(f"{WARN}PyYAML is not available and Hermes' YAML parser could not be loaded.")
        log("   Run the Install-Bonzai-Model-Provider launcher or use Hermes' Python.")
        return 1

    hermes_version = _hermes_version_str()
    if _hermes_version_ok(hermes_version):
        log(f"{OK}Hermes version: {hermes_version}")
    else:
        min_str = ".".join(str(p) for p in MIN_HERMES_VERSION)
        log(f"{WARN}Hermes {hermes_version} is too old. This plugin requires Hermes >= {min_str}. Run 'hermes update'.")
        problems += 1

    if PLUGIN_DIR.is_dir():
        manifest = PLUGIN_DIR / "plugin.yaml"
        try:
            metadata = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        except Exception:
            metadata = None
        if isinstance(metadata, dict) and metadata.get("kind") == "model-provider" and (PLUGIN_DIR / "__init__.py").is_file():
            log(f"{OK}Provider installed at {PLUGIN_DIR}")
        else:
            log(f"{WARN}Provider manifest (kind: model-provider) or __init__.py entrypoint missing/invalid")
            problems += 1
    else:
        log(f"{WARN}Provider NOT installed (expected {PLUGIN_DIR})")
        problems += 1

    if KEY_MANAGER_DIR.is_dir():
        manifest = KEY_MANAGER_DIR / "plugin.yaml"
        try:
            kind = yaml.safe_load(manifest.read_text(encoding="utf-8")).get("kind") if manifest.is_file() else None
        except Exception:
            kind = None
        has_api = (KEY_MANAGER_DIR / "dashboard" / "plugin_api.py").is_file()
        if kind == "backend" and has_api:
            log(f"{OK}Key Manager backend installed at {KEY_MANAGER_DIR}")
        else:
            log(f"{WARN}Key Manager manifest (kind: backend) or dashboard/plugin_api.py missing/invalid")
            problems += 1
    else:
        log(f"{WARN}Key Manager backend NOT installed (expected {KEY_MANAGER_DIR})")
        problems += 1

    if APP_DESKTOP_PLUGIN_FILE.is_file():
        log(f"{OK}Key Manager Desktop extension installed at {APP_DESKTOP_PLUGIN_FILE}")
    else:
        log(f"{WARN}Key Manager Desktop extension NOT installed (expected {APP_DESKTOP_PLUGIN_FILE})")
        problems += 1

    halves = _stale_package_desktop_halves()
    if halves:
        log(f"{WARN}Stale desktop/ folder in a Key Manager package: {', '.join(str(p) for p in halves)}")
        problems += 1
    if _app_desktop_marker().is_file():
        log(f"{WARN}{_app_desktop_marker()} makes Hermes Desktop treat the UI as opt-in (off by default)")
        problems += 1

    profile_copies = _legacy_profile_desktop_dirs()
    if profile_copies:
        log(f"{WARN}Legacy profile-scoped desktop plugin copy found: {', '.join(str(p) for p in profile_copies)}")
        problems += 1

    try:
        backend_enabled = key_manager_enabled()
    except (RuntimeError, OSError) as exc:
        log(f"{WARN}{exc}")
        backend_enabled = False
    if backend_enabled:
        log(f"{OK}{KEY_MANAGER_ID} is enabled")
    else:
        log(f"{WARN}{KEY_MANAGER_ID} is not enabled or is explicitly disabled")
        problems += 1

    key = get_env_var("BONZAI_API_KEY")
    if key:
        log(f"{OK}BONZAI_API_KEY is configured in {ENV_FILE}")
    else:
        log(f"{WARN}BONZAI_API_KEY is missing from {ENV_FILE}")
        problems += 1

    pooled = pooled_client_keys()
    if pooled:
        log(f"{WARN}{pooled} client key(s) found in the Bonzai credential pool ({HERMES_HOME / 'auth.json'}).")
        log("   Remove manual pool entries so Hermes cannot rotate iO work onto a client key.")
        problems += 1
    else:
        log(f"{OK}No client keys in the Bonzai credential pool")

    stale = stale_installed_files()
    if stale:
        log(f"{WARN}Installed files differ from this checkout: {', '.join(stale)}")
        problems += 1

    if problems:
        log("")
        log(f"{INFO}Fix with:  python install.py")
        return 1

    log("")
    log(f"{OK}Bonzai plugin status: everything is healthy and configured correctly!")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Install, update, check or configure the Bonzai Hermes plugin.",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--interactive", action="store_true", help="start interactive setup wizard")
    group.add_argument("--add-alias", action="store_true", help="add a client-specific API key alias")
    group.add_argument("--update", action="store_true", help="git pull + reinstall")
    group.add_argument("--uninstall", action="store_true", help="remove plugin, key manager, and cache")
    group.add_argument("--check", action="store_true", help="diagnose the install")
    args = parser.parse_args()

    if args.uninstall:
        do_uninstall()
    elif args.update:
        do_update()
    elif args.check:
        sys.exit(do_check())
    elif args.add_alias:
        interactive_add_alias()
    elif args.interactive:
        interactive_menu()
    else:
        do_install()


if __name__ == "__main__":
    main()
