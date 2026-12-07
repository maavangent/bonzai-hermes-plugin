"""Real React stateful UI behavior against the plugin; mocked SDK transport boundary."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).parents[1]
PLUGIN = REPO / "key-manager/desktop/plugin.js"
HARNESS = REPO / "tests/js/run_plugin.mjs"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node required")


@pytest.fixture(scope="module")
def report():
    run = subprocess.run(
        ["node", "--no-warnings", str(HARNESS), str(PLUGIN)],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return json.loads(run.stdout)


def scenario(report, name):
    return next(s for s in report["scenarios"] if s["name"] == name)


def mutations(s):
    return [
        c
        for c in s["calls"]
        if c.get("method") in {"session.model", "config.set"}
        or (c["via"] == "rest" and c["method"] != "GET")
    ]


def test_contributions_target_redesign_safe_surfaces_without_sole_pane(report):
    areas = {item["id"]: item["area"] for item in report["registered"]}
    assert areas == {
        "composer-key": "composer.actions",
        "session-key-badge": "sessionRow.trailing",
        "focus": "palette",
    }
    assert "panes" not in areas.values()
    assert "titleBar.right" not in areas.values()
    assert report["settings"] is True


def _compiled_css() -> str | None:
    import os
    hermes = Path(os.environ.get("HERMES_SDK_SOURCE") or (Path.home() / ".hermes" / "hermes-agent"))
    assets = list((hermes / "apps/desktop/dist/assets").glob("*.css"))
    return "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in assets) if assets else None


def _plugin_class_tokens() -> set[str]:
    """Every token in the string literals of each className expression (incl. ternaries and arrays)."""
    import re
    source = PLUGIN.read_text(encoding="utf-8")
    tokens: set[str] = set()
    for match in re.finditer(r"className:\s*", source):
        # Walk the expression up to the comma/brace that ends this property.
        depth, i, in_str = 0, match.end(), False
        while i < len(source):
            ch = source[i]
            if in_str:
                if ch == "\\":
                    i += 1
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch in "([{":
                depth += 1
            elif ch in ")]}":
                if depth == 0:
                    break
                depth -= 1
            elif ch == "," and depth == 0:
                break
            i += 1
        for literal in re.findall(r'"([^"]*)"', source[match.end():i]):
            tokens.update(literal.split())
    # Class maps defined outside className (e.g. NOTICE_TONE = { bad: "…", warn: "…" }).
    for block in re.findall(r"const [A-Z_]*TONE = \{([^}]*)\}", source):
        for literal in re.findall(r'"([^"]*)"', block):
            tokens.update(literal.split())
    return tokens


def test_every_tailwind_class_exists_in_compiled_desktop_css():
    """Disk plugins are never scanned by Tailwind; every className token must exist in Hermes' CSS bundle."""
    import os
    import re
    css = _compiled_css()
    if css is None:
        if os.environ.get("CI"):
            pytest.fail("Compiled Hermes Desktop CSS bundle not present; set HERMES_SDK_SOURCE")
        pytest.skip("Compiled Hermes Desktop CSS bundle not present")

    def selector(cls: str) -> re.Pattern:
        escaped = "".join(("\\" + ch if ch in ".[]():/%,#" else ch) for ch in cls)
        # Whole-class match: `.gap-1` must not be satisfied by `.gap-1\.5`.
        return re.compile(re.escape("." + escaped) + r"(?![A-Za-z0-9_\\-])")

    tokens = _plugin_class_tokens()
    assert {"text-destructive", "overflow-y-auto", "shrink"} <= tokens  # extractor sees ternaries too
    missing = sorted(cls for cls in tokens if not selector(cls).search(css))
    assert missing == [], f"Uncompiled Tailwind classes in plugin.js: {missing}"


def test_manager_inside_composer_form_never_submits_the_chat_draft(report):
    """The popover renders inside the composer <form>; saving a key must not send the draft."""
    for name in ("add-inside-composer-form", "enter-inside-composer-form"):
        s = scenario(report, name)
        assert not any(c["via"] == "composer-submit" for c in s["calls"]), name
        assert any(c.get("path") == "/credentials" and c["method"] == "POST" for c in s["calls"]), name


def test_every_plugin_button_is_type_button():
    """Untyped <button> inside the composer <form> defaults to submit."""
    import re
    source = PLUGIN.read_text(encoding="utf-8")
    for match in re.finditer(r"jsxs?\(Button, \{", source):
        head = source[match.end():match.end() + 400].split("children:")[0]
        assert 'type: "button"' in head, source[match.start():match.start() + 120]
    assert '"form"' not in source


def test_switch_is_owner_routed_and_only_accepted_selection_is_recorded(report):
    s = scenario(report, "accepted")
    rpc = next(c for c in s["calls"] if c.get("method") == "session.model")
    assert rpc["route"] == {"connectionId": "local", "mode": "local", "profile": "default", "targetProfile": "default"}
    assert rpc["params"] == {"session_id": "chat-1", "payload": {"model": "gemini-3.7-flash", "provider": "custom:bonzai-key-landal"}}
    assert any(c.get("path") == "/sessions/stored-chat-1" and c["body"] == {"slug": "landal"} for c in s["calls"])
    assert not any(c.get("path", "").startswith("/sessions/") for c in scenario(report, "rejected")["calls"])
    assert any("Unknown model alias" in n["message"] for n in scenario(report, "rejected")["notices"])


def test_key_switch_keeps_chat_model(report):
    s = scenario(report, "preserve-model")
    rpc = next(c for c in s["calls"] if c.get("method") == "session.model")
    assert rpc["params"]["payload"] == {"model": "gpt-6.1-sol", "provider": "custom:bonzai-key-landal"}


def test_live_provider_drives_active_state_and_verified_badge(report):
    s = scenario(report, "named-client-status")
    assert "Landal" in s["text"]
    assert "In use · verified" in s["text"]
    assert "Inactive" not in s["text"]
    # The key in use leads the list; no separate status block repeats it.
    assert s["text"].index("Landal") < s["text"].index("iO (Personal)")
    assert "This Chat" not in s["text"] and "Route reflects" not in s["text"]


def test_drift_between_live_provider_and_saved_chat_key_is_flagged_with_rebind(report):
    s = scenario(report, "drift-detected")
    assert "not Landal" in s["text"]
    assert "Switch back to Landal" in s["text"]
    rebind = scenario(report, "drift-rebind")
    rpc = next(c for c in rebind["calls"] if c.get("method") == "session.model")
    assert rpc["params"]["payload"] == {"model": "gpt-6.1-sol", "provider": "custom:bonzai-key-landal"}


def test_credential_hint_mismatch_raises_warning_and_default_override_is_softer(report):
    s = scenario(report, "hint-mismatch")
    assert "key mismatch" in s["text"]
    assert "Verified" not in s["text"]
    default_override = scenario(report, "default-hint-override")
    assert "override key" in default_override["text"]
    assert "key mismatch" not in default_override["text"]


def test_compressed_session_lineage_preserves_drift_detection(report):
    s = scenario(report, "compressed-lineage-drift")
    assert "not Landal" in s["text"]
    assert "Switch back to Landal" in s["text"]


def test_partial_switch_failure_reports_warning_not_switch_error(report):
    s = scenario(report, "partial-switch-failure")
    assert any(n["kind"] == "warning" and "could not save the session label" in n["message"] for n in s["notices"])
    assert not any(n["kind"] == "error" for n in s["notices"])


def test_gateway_ready_event_refreshes_queries(report):
    s = scenario(report, "gateway-ready-event")
    assert any(c.get("path") == "/credentials" for c in s["calls"])
    assert any(c.get("path") == "/sessions" for c in s["calls"])


def test_default_provider_marks_io_active(report):
    s = scenario(report, "default-active")
    assert "iO (Personal)" in s["text"]
    assert "In use" in s["text"]
    assert s["text"].index("iO (Personal)") < s["text"].index("Landal")


def test_key_rows_do_not_imply_model_binding(report):
    assert "legacy-model" not in scenario(report, "key-model-hidden")["text"]


def test_missing_chat_model_uses_prepared_default(report):
    s = scenario(report, "no-current-model")
    assert next(c for c in s["calls"] if c.get("method") == "session.model")["params"]["payload"]["model"] == "gemini-3.7-flash"


def test_foreign_owner_cannot_mutate_even_using_retained_handler(report):
    assert mutations(scenario(report, "foreign-owner")) == []


def test_large_context_switch_requires_explicit_confirmation(report):
    required = scenario(report, "confirm-required")
    assert "Large context input cost" in required["text"]
    assert "Switch" in required["text"]
    assert not any(c.get("path", "").startswith("/sessions/") for c in required["calls"])
    confirmed = scenario(report, "confirm-switch")
    picks = [c for c in confirmed["calls"] if c.get("method") == "session.model"]
    assert len(picks) == 2
    assert picks[1]["params"]["confirm"] == "confirmation-token"
    assert picks[1]["params"]["payload"] == picks[0]["params"]["payload"]
    assert len([c for c in confirmed["calls"] if c.get("path") == "/credentials/landal/route"]) == 1
    assert any(c.get("path", "").startswith("/sessions/") for c in confirmed["calls"])
    for name in ("confirm-cancel", "confirm-focus-race"):
        assert len([c for c in scenario(report, name)["calls"] if c.get("method") == "session.model"]) == 1


def test_save_and_use_does_not_activate_a_chat_focused_during_save(report):
    s = scenario(report, "save-focus-race")
    assert any(c.get("path") == "/credentials" and c["method"] == "POST" for c in s["calls"])
    assert not any(c.get("method") in {"session.model", "config.set"} for c in s["calls"])


def test_profile_change_clears_secret_state(report):
    inputs = scenario(report, "profile-secret-clear")["inputs"]
    assert len(inputs) == 2
    assert all(i["value"] == "" for i in inputs)
    assert all(i["label"] for i in inputs)


def test_owner_info_determines_inactive_and_bare_custom_states(report):
    assert "Inactive" in scenario(report, "inactive")["text"]
    assert "Verified" not in scenario(report, "bare-custom")["text"]
    assert "In use" not in scenario(report, "bare-custom")["text"]


def test_deferred_switch_is_pending_not_confirmed_active(report):
    s = scenario(report, "deferred")
    assert "Pending" in s["text"]
    assert not any(n["kind"] == "success" for n in s["notices"])


def test_events_reconcile_and_unmount_cleans_listeners(report):
    assert "Inactive" in scenario(report, "event-reconcile")["text"]
    assert scenario(report, "event-reconcile")["events"] > 0
    changed = scenario(report, "plugin-changed-event")
    assert any(c.get("path") == "/credentials" for c in changed["calls"])
    assert any(c.get("path") == "/sessions" for c in changed["calls"])
    assert report["eventsAfterUnmount"] == 0


def test_session_row_badges_render_only_for_client_bound_chats(report):
    assert report["rowBadgeSnapshot"] == {"client": "Landal", "defaultRow": "", "unbound": ""}


def test_existing_rename_and_test_use_profile_scoped_backend(report):
    s = scenario(report, "rename")
    assert any(c.get("method") == "PATCH" and c["body"] == {"label": "Landal Updated"} for c in s["calls"])
    assert "Landal Updated" in s["text"]
    s = scenario(report, "test-stored")
    assert any(c.get("path") == "/credentials/test-stored" and c["body"] == {"id": "landal"} for c in s["calls"])


def test_retained_rename_and_test_handlers_refuse_foreign_scope(report):
    assert mutations(scenario(report, "late-foreign-actions")) == []
    assert mutations(scenario(report, "retained-profile-use")) == []
    assert mutations(scenario(report, "retained-profile-save")) == []


def test_blocked_deletion_reports_backend_error_and_no_fallback_copy(report):
    s = scenario(report, "delete-blocked")
    assert any("409" in n["message"] for n in s["notices"])
    assert "chats using it fall back to iO" not in s["text"]


def test_palette_opens_registered_settings_page(report):
    assert report["settings"]
    assert any(c["via"] == "navigate" for c in scenario(report, "palette")["calls"])


def test_focus_and_epoch_races_do_not_record_selection_or_retarget_rpc(report):
    assert not any(c.get("method") in {"session.model", "config.set"} for c in scenario(report, "route-race")["calls"])
    assert not any(c.get("method") in {"session.model", "config.set"} for c in scenario(report, "profile-route-race")["calls"])
    assert not any(c.get("path", "").startswith("/sessions/") for c in scenario(report, "epoch-race")["calls"])
    s = scenario(report, "rpc-race")
    assert [c["params"]["session_id"] for c in s["calls"] if c.get("method") in {"session.model", "config.set"}] == ["chat-1"]
    assert not any(c.get("path", "").startswith("/sessions/") for c in s["calls"])


def test_busy_chat_refuses_key_switch_before_and_after_route_lookup(report):
    for name in ("busy-switch", "busy-route-race"):
        s = scenario(report, name)
        assert not any(c.get("method") in {"session.model", "config.set"} for c in s["calls"])
        assert any("Wait until" in n["message"] for n in s["notices"])
    assert mutations(scenario(report, "busy-save")) == []


def test_accepted_idle_switch_clears_pending(report):
    assert "Pending" not in scenario(report, "pending-clear")["text"]
    assert scenario(report, "pending-clear")["storage"] == {}


def test_pending_deletion_protection_survives_reload(report):
    assert not any(c.get("method") == "DELETE" for c in scenario(report, "pending-reload")["calls"])


def test_pending_delete_guard_does_not_cross_profiles(report):
    assert any(c.get("method") == "DELETE" for c in scenario(report, "pending-other-profile")["calls"])


def test_wrong_durable_session_info_is_rejected(report):
    assert "Inactive" not in scenario(report, "stored-query-mismatch")["text"]
    assert "Inactive" not in scenario(report, "stored-event-mismatch")["text"]


def test_background_owner_event_cannot_change_status(report):
    assert "Inactive" not in scenario(report, "foreign-event")["text"]


def test_pending_alias_cannot_be_removed_before_deferred_switch_settles(report):
    s = scenario(report, "pending-remove")
    assert not any(c.get("method") == "DELETE" for c in s["calls"])
    assert not any(c.get("path", "").startswith("/sessions/") for c in s["calls"])


def test_background_polling_stays_within_safety_net_budget():
    """Event-driven updates with a slow 5-minute safety net (~24 calls/hr; opening Manager adds none)."""
    run = subprocess.run(
        ["node", "--no-warnings", str(REPO / "tests/js/measure_polling.mjs"), str(PLUGIN)],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    results = {r["label"]: r for r in json.loads(run.stdout)}
    assert results["composer control only"]["calls_per_hour"] <= 36
    assert results["composer + settings manager"]["calls_per_hour"] == results["composer control only"]["calls_per_hour"]


def test_compressed_tip_and_root_read_as_one_chat_for_switching(report):
    for name in ("compressed-tip-switch", "compressed-unbound-tip-switch"):
        s = scenario(report, name)
        assert any(c.get("method") == "session.model" for c in s["calls"]), name
        assert not any("another stored chat" in n["message"] for n in s["notices"]), name
    rejected = scenario(report, "unrelated-stored-chat-rejected")
    assert not any(c.get("method") == "session.model" for c in rejected["calls"])
    assert any("another stored chat" in n["message"] for n in rejected["notices"])


def test_foreign_profile_focus_shows_one_state_and_keeps_sidebar_badges(report):
    s = scenario(report, "foreign-owner")
    assert "Wrong profile" in s["text"]
    assert "Loading" not in s["text"]
    assert "Retry" not in s["text"]
    assert "Landal" in scenario(report, "foreign-focus-keeps-badges")["text"]


def test_only_the_focused_composer_shows_the_chip_and_polls(report):
    tiles = report["tileSnapshot"]
    assert "Landal" in tiles["main"]
    assert tiles["tile"] == ""
    assert tiles["timers"] == 2


def test_row_actions_live_in_the_kebab_menu_and_row_click_switches(report):
    s = scenario(report, "menu-actions")
    assert any(c.get("path") == "/credentials/test-stored" for c in s["calls"])
    # Use/Test/Rename/× are no longer inline buttons next to each row.
    assert "UseTest" not in s["text"] and "Rename✕" not in s["text"]
    switched = scenario(report, "row-click-switches")
    assert any(c.get("method") == "session.model" for c in switched["calls"])


def test_default_row_menu_only_offers_test(report):
    text = scenario(report, "menu-default-row")["text"]
    io_part = text[text.index("iO (Personal)"):]
    io_part = io_part[: io_part.index("Landal")] if "Landal" in io_part else io_part
    assert "Test key" in io_part and "Rename" not in io_part and "Remove" not in io_part
    assert "Personal" in io_part


def test_shared_key_is_flagged_but_not_refused(report):
    s = scenario(report, "shared-key-warning")
    assert "Duplicate key" in s["text"]
    assert "duplicate of iO (Personal)" in s["text"] and "billed there" in s["text"]


def test_backend_shared_key_marker_is_used_by_plugin():
    source = PLUGIN.read_text(encoding="utf-8")
    assert "same_key_as" in source
    for primitive in ("PanelRowMenu", "PanelPill", "PanelSectionLabel", "RowButton"):
        assert primitive in source, primitive


def test_make_personal_key_from_the_row_menu(report):
    s = scenario(report, "promote-via-menu")
    assert any(c.get("path") == "/credentials/landal/promote" and c["method"] == "POST" for c in s["calls"])
    assert any("now your personal key" in n["message"] and "iO (previous 261207)" in n["message"] for n in s["notices"])
    assert "iO (previous 261207)" in s["text"]


def test_add_key_can_replace_the_personal_key(report):
    s = scenario(report, "add-as-personal")
    posts = [c for c in s["calls"] if c.get("method") == "POST"]
    assert posts[0]["path"] == "/credentials" and posts[0]["body"]["label"] == "New personal key"
    assert any(c["path"] == "/credentials/new-client/promote" for c in posts)
    # Replacing the personal key does not also switch this chat to a project route.
    assert not any(c.get("method") == "session.model" for c in s["calls"])


def test_ui_says_project_key_and_hides_storage_details():
    source = PLUGIN.read_text(encoding="utf-8")
    import re
    visible = re.findall(r'["`]([^"`\n]*[Cc]lient [^"`\n]*)["`]', source)
    assert not [text for text in visible if "client" in text.lower() and "key" in text.lower()], visible
    assert "credential pool" not in source.split("export default")[0].split("function KeyRow")[1]
    assert "Make personal key" in source and "Replace current personal key" in source


def test_draft_chat_explains_the_new_tab_shortcut_instead_of_failing(report):
    s = scenario(report, "draft-chat")
    assert "has not started yet" in s["text"] and "T to pick a key" in s["text"]
    assert any(n["kind"] == "warning" and "T to pick a key" in n["message"] for n in s["notices"])
    assert not mutations(s)


def test_backend_without_version_route_is_reported_as_outdated(report):
    s = scenario(report, "backend-without-version")
    assert "backend is out of date" in s["text"] and "hermes gateway restart" in s["text"]
    # The raw Hermes fallback 404 never reaches the user.
    assert not any("Not Found" in n["message"] for n in s["notices"])
    assert any("out of date" in n["message"] for n in s["notices"])


def test_backend_version_mismatch_offers_a_restart(report):
    assert "backend is out of date" in scenario(report, "backend-old-version")["text"]
    assert {"via": "restart-gateway"} in scenario(report, "backend-restart-button")["calls"]
    assert "out of date" not in scenario(report, "backend-current")["text"]


def test_ui_and_backend_versions_match_the_manifests():
    import re
    ui = re.search(r'const BACKEND_VERSION = "([^"]+)"', PLUGIN.read_text(encoding="utf-8")).group(1)
    api = re.search(r'PLUGIN_VERSION = "([^"]+)"', (REPO / "key-manager/dashboard/plugin_api.py").read_text()).group(1)
    manifest = json.loads((REPO / "key-manager/dashboard/manifest.json").read_text())["version"]
    plugin_yaml = re.search(r"^version: (\S+)", (REPO / "key-manager/plugin.yaml").read_text(), re.M).group(1)
    assert ui == api == manifest == plugin_yaml
