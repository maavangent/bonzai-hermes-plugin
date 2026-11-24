"""Measure the plugin's runtime cost on the paths Hermes actually exercises.

Run with Hermes' own interpreter so the real SDK modules load:

    ~/.hermes/hermes-agent/.venv/bin/python tools/bench_perf.py [catalog.json]

To approximate a mid-range machine on Apple Silicon, pin the process to the
efficiency cores (``taskpolicy -c background``). On Linux use ``taskset -c 0``
plus ``nice``. The optional catalog file is a captured ``/v1/models`` body;
without it a synthetic 150-model catalog is used. No network or real profile
is touched: HERMES_HOME points at a disposable directory.
"""
from __future__ import annotations

import gc
import importlib.util
import io
import json
import os
import statistics
import sys
import tempfile
import time
import tracemalloc
from contextlib import contextmanager
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HERMES_SOURCE = Path(os.environ.get("HERMES_SOURCE", Path.home() / ".hermes" / "hermes-agent"))


def _timeit(fn, *, repeat: int, number: int) -> float:
    """Median microseconds per call."""
    samples = []
    for _ in range(repeat):
        start = time.perf_counter_ns()
        for _ in range(number):
            fn()
        samples.append((time.perf_counter_ns() - start) / number / 1000)
    return statistics.median(samples)


def _alloc(fn) -> int:
    """Peak bytes allocated by one call."""
    gc.collect()
    tracemalloc.start()
    fn()
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return peak


def _catalog(path: str | None) -> bytes:
    if path:
        return Path(path).read_bytes()
    ids = []
    for major in (4, 5, 6):
        for minor in range(0, 8):
            ids += [f"gpt-{major}.{minor}", f"gpt-{major}.{minor}-luna", f"gpt-{major}.{minor}-mini"]
    for family in ("opus", "sonnet", "haiku"):
        for minor in range(0, 9):
            ids += [f"claude-{family}-4-{minor}", f"claude-4-{minor}-{family}", f"claude-{family}-4-{minor}-bedrock"]
    ids += [f"gemini-3.{n}-flash" for n in range(8)] + ["text-embedding-3", "dall-e-image"]
    return json.dumps({"data": [{"id": i, "mode": "chat"} for i in ids]}).encode()


class _Response(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@contextmanager
def _hermes_home():
    with tempfile.TemporaryDirectory(prefix="bonzai-bench-") as home:
        os.environ["HERMES_HOME"] = home
        (Path(home) / ".env").write_text("BONZAI_API_KEY=synthetic-bench-key-0000\n")
        yield Path(home)


def bench_import() -> dict:
    """Marginal import cost once Hermes' SDK is already loaded."""
    import providers  # noqa: F401  (pre-load the SDK like a real process)
    import providers.base  # noqa: F401
    path = REPO / "bonzai" / "__init__.py"
    samples = []
    for index in range(15):
        spec = importlib.util.spec_from_file_location(f"bonzai_bench_{index}", path)
        module = importlib.util.module_from_spec(spec)
        start = time.perf_counter_ns()
        spec.loader.exec_module(module)
        samples.append((time.perf_counter_ns() - start) / 1e6)
    return {"import_ms_median": round(statistics.median(samples[1:]), 3)}


def bench_provider(raw: bytes) -> dict:
    spec = importlib.util.spec_from_file_location("bonzai_bench", REPO / "bonzai" / "__init__.py")
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    items = json.loads(raw)
    items = items if isinstance(items, list) else items.get("data", [])
    ids = [item["id"] for item in items]

    opened = {"n": 0}

    def fake_open(request, *, timeout, ssl_context):
        opened["n"] += 1
        return _Response(raw)

    plugin._open_catalog = fake_open
    profile = plugin.bonzai
    key = "synthetic-bench-key-0000"

    def cold():
        plugin._CACHE.clear()
        profile.fetch_models(api_key=key)

    def warm():
        profile.fetch_models(api_key=key)

    def offline():
        plugin._load_offline_models(api_key=key)

    models = ids[:40] + ["gpt-4o-2024-08-06", None]
    state = {"i": 0}

    def max_tokens():
        state["i"] += 1
        profile.get_max_tokens(models[state["i"] % len(models)])

    cold()
    warm()
    return {
        "catalog_items": len(ids),
        "shortlist_len": len(profile.fetch_models(api_key=key)),
        "shortlist_us": round(_timeit(lambda: plugin._build_smart_shortlist(ids), repeat=7, number=50), 1),
        "shortlist_peak_kb": round(_alloc(lambda: plugin._build_smart_shortlist(ids)) / 1024, 1),
        "fetch_cold_us": round(_timeit(cold, repeat=5, number=10), 1),
        "fetch_cold_peak_kb": round(_alloc(cold) / 1024, 1),
        "fetch_warm_us": round(_timeit(warm, repeat=7, number=2000), 2),
        "offline_load_us": round(_timeit(offline, repeat=7, number=200), 1),
        "get_max_tokens_us": round(_timeit(max_tokens, repeat=7, number=20000), 3),
    }


def bench_backend(home: Path) -> dict:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    spec = importlib.util.spec_from_file_location("bonzai_key_manager_bench", REPO / "key-manager" / "dashboard" / "plugin_api.py")
    api = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = api
    spec.loader.exec_module(api)
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)

    # Realistic profile: a few client keys and a dozen bound chats.
    for name in ("Landal", "Heineken", "KLM"):
        assert client.post("/credentials", json={"label": name, "api_key": f"synthetic-{name}-key-0000"}).status_code == 201
    for index in range(12):
        client.post(f"/sessions/stored-{index}", json={"slug": ("landal", "klm", "io")[index % 3]})

    return {
        "list_credentials_us": round(_timeit(lambda: client.get("/credentials"), repeat=5, number=50), 1),
        "list_credentials_direct_us": round(_timeit(api.list_credentials, repeat=5, number=50), 1),
        "sessions_poll_us": round(_timeit(lambda: client.get("/sessions"), repeat=5, number=100), 1),
        "sessions_direct_us": round(_timeit(api.get_all_session_keys, repeat=5, number=200), 1),
    }


def main() -> None:
    sys.path.insert(0, str(HERMES_SOURCE))
    raw = _catalog(sys.argv[1] if len(sys.argv) > 1 else None)
    with _hermes_home() as home:
        result = {"python": sys.version.split()[0]}
        result.update(bench_import())
        result.update(bench_provider(raw))
        result.update(bench_backend(home))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
