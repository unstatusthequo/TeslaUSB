"""Tests for scripts/web/blueprints/cloud_archive.py POST /settings.

Phase 1 item 1.3 + PR #96 review fix: the save_settings handler must NOT
write ``cloud_archive.delete_unsynced`` to config.yaml when no provider
is connected. Browsers do not submit disabled checkboxes, so the
template's disabled "Keep clips until backed up" toggle would always
look like ``False`` (i.e. ``delete_unsynced=True``) on POST. Persisting
that value would silently override the documented null/auto-default and
break the auto-protection promised when the user later connects a
provider.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
import yaml


@pytest.fixture
def captured_updates():
    """Mutable holder so the patched _update_config_yaml records its call."""
    return {'last': None, 'count': 0}


@pytest.fixture
def app(captured_updates, monkeypatch):
    """Build a minimal Flask app with just the cloud_archive blueprint.

    Stubs ``_update_config_yaml`` so the test never touches the real
    config.yaml on disk. Stubs ``_get_cloud_config_cached`` per-test so
    different provider states can be exercised. Patches
    ``os.path.isfile`` per-test so the creds-file check resolves to the
    desired connected/not-connected state.
    """
    from flask import Flask
    from blueprints.cloud_archive import cloud_archive_bp
    import blueprints.cloud_archive as ca_bp

    def fake_update(updates):
        captured_updates['last'] = dict(updates)
        captured_updates['count'] += 1

    monkeypatch.setattr(ca_bp, '_update_config_yaml', fake_update)

    flask_app = Flask(__name__)
    flask_app.secret_key = 'test-only'
    flask_app.register_blueprint(cloud_archive_bp)
    flask_app.config['TESTING'] = True
    return flask_app


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def base_form():
    """Minimum form fields the route needs to not crash on coercion."""
    return {
        'sync_folders': 'SentryClips',
        'priority_order': 'event,trip',
        'max_upload_mbps': '5',
        'cloud_reserve_gb': '1',
        'cloud_min_retention_days': '30',
    }


@pytest.fixture
def cloud_page(tmp_path, monkeypatch, synchronized_clock):
    import config
    from flask import Flask
    from jinja2 import ChoiceLoader, DictLoader
    from blueprints import cloud_archive as page
    from helpers import config_updater
    from services import cloud_archive_service as cloud, cloud_rclone_service as rclone

    settings = tmp_path / "config.yaml"
    settings.write_text("cloud_archive: {provider: dropbox, delete_unsynced: null}")
    credentials = tmp_path / "credentials"
    for module in (config, config_updater, page):
        monkeypatch.setattr(module, "CONFIG_YAML", str(settings))
    for module in (config, rclone, page):
        monkeypatch.setattr(module, "CLOUD_PROVIDER_CREDS_PATH", str(credentials))
    monkeypatch.setattr(page, "_cloud_config_cache", {})
    monkeypatch.setattr(page, "get_base_context", lambda: {})
    monkeypatch.setattr(cloud, "get_sync_status", lambda: {})
    monkeypatch.setattr(cloud, "get_sync_stats", lambda db: {})
    monkeypatch.setattr(cloud, "get_sync_history", lambda db: [])
    monkeypatch.setattr(rclone, "get_connection_status", lambda: {})
    templates = Path(config.__file__).parent / "templates"
    app = Flask(__name__, template_folder=str(templates))
    app.jinja_loader = ChoiceLoader([
        DictLoader({"base.html": "{% block content %}{% endblock %}{% block scripts %}{% endblock %}"}), app.jinja_loader,
    ])
    app.secret_key = "test-only"
    app.register_blueprint(page.cloud_archive_bp)
    app.testing = True
    return app.test_client(), settings, credentials


def test_disabled_form_cannot_opt_out_after_reconnect(cloud_page, base_form):
    client, settings, credentials = cloud_page
    html = client.get("/cloud/").get_data(as_text=True)
    checkbox = html.split('name="keep_clips_until_synced"', 1)[1].split(">", 1)[0]
    assert "checked" in checkbox and "disabled" in checkbox
    assert 'name="retention_provider"' not in html
    credentials.touch()
    response = client.post("/cloud/settings", data=base_form)
    assert response.status_code == 302
    assert yaml.safe_load(settings.read_text())["cloud_archive"]["delete_unsynced"] is None
    assert 'name="retention_provider" value="dropbox"' in client.get("/cloud/").get_data(as_text=True)


def test_saving_other_settings_cannot_normalize_ambiguous_opt_out(cloud_page, base_form):
    client, settings, credentials = cloud_page
    credentials.touch()
    ambiguous = "cloud_archive: {provider: dropbox, delete_unsynced: false, delete_unsynced: true}"
    settings.write_text(ambiguous)
    assert client.post("/cloud/settings", data=base_form).status_code == 302
    assert settings.read_text() == ambiguous


@pytest.mark.parametrize("writer", ["sync", "migration", "access_point"])
def test_config_rewrite_cannot_turn_ambiguous_policy_into_opt_out(cloud_page, monkeypatch, writer):
    from services import ap_service, archive_watchdog, cleanup_service

    client, settings, _ = cloud_page
    ambiguous = "cloud_archive: {provider: dropbox, delete_unsynced: on, archived_clips_retention_days: 8}"
    settings.write_text(ambiguous)
    assert not archive_watchdog._resolve_delete_unsynced()
    if writer == "sync":
        response = client.post("/cloud/api/toggle_sync", json={"enabled": False})
        assert not response.get_json()["success"]
    elif writer == "migration":
        cleanup_service.migrate_legacy_cleanup_config(str(settings.parent), config_yaml_path=str(settings))
    else:
        monkeypatch.setattr(ap_service, "CONFIG_YAML", str(settings))
        with patch.object(ap_service.subprocess, "run") as command:
            with pytest.raises(RuntimeError, match="delete_unsynced"):
                ap_service.update_ap_config("sample", "")
            command.assert_not_called()
    assert settings.read_text() == ambiguous
    assert not archive_watchdog._resolve_delete_unsynced()


def _assert_cleanup_keeps_clip(tmp_path, monkeypatch):
    import os
    from types import SimpleNamespace
    from services import archive_watchdog as watchdog
    from services.mapping_service import _init_db

    db = str(tmp_path / "geodata.db")
    _init_db(db).close()
    archive = tmp_path / "archive"
    archive.mkdir()
    clip = archive / "old.mp4"
    clip.write_bytes(b"only local copy")
    os.utime(clip, (1000, 1000))
    monkeypatch.setattr("config.CLOUD_ARCHIVE_DB_PATH", str(tmp_path / "missing.db"))
    monkeypatch.setattr(watchdog, "_resolve_free_space_target_pct", lambda: 10)
    monkeypatch.setattr(watchdog, "_safe_disk_usage", lambda _: SimpleNamespace(total=1000, free=0))
    age = watchdog._run_retention_prune(str(archive), db, 30)
    capacity = watchdog._run_capacity_prune(str(archive), db)
    assert clip.read_bytes() == b"only local copy"
    assert age["kept_unsynced_count"] == capacity["capacity_kept_unsynced_count"] == 1


@pytest.mark.parametrize("duplicate", ["provider: ''", "delete_unsynced: false, delete_unsynced: true"])
def test_sync_toggle_cannot_silently_resolve_duplicate_keys(cloud_page, tmp_path, monkeypatch, duplicate):
    client, settings, _ = cloud_page
    original = "cloud_archive: {provider: dropbox, " + duplicate + "}"
    settings.write_text(original)
    response = client.post("/cloud/api/toggle_sync", json={"enabled": False})
    assert not response.get_json()["success"]
    assert settings.read_text() == original
    _assert_cleanup_keeps_clip(tmp_path, monkeypatch)


@pytest.mark.parametrize("change", ["provider", "credentials"])
def test_opt_out_rechecks_connection_at_save(cloud_page, base_form, tmp_path, monkeypatch, change):
    from blueprints import cloud_archive as page
    from helpers.config_updater import update_config_yaml

    client, settings, credentials = cloud_page
    credentials.touch()
    assert 'name="retention_provider" value="dropbox"' in client.get("/cloud/").get_data(as_text=True)
    save = page._update_config_yaml

    def change_before_commit(*args, **kwargs):
        if change == "provider":
            update_config_yaml({"cloud_archive.provider": "onedrive", "cloud_archive.delete_unsynced": False})
        else:
            credentials.unlink()
        return save(*args, **kwargs)

    monkeypatch.setattr(page, "_update_config_yaml", change_before_commit)
    form = dict(base_form, retention_provider="dropbox")
    assert client.post("/cloud/settings", data=form).status_code == 302
    saved = yaml.safe_load(settings.read_text())["cloud_archive"]
    if change == "provider":
        assert saved["provider"] == "onedrive"
        assert saved["delete_unsynced"] is False
    else:
        assert not credentials.exists()
        assert saved["delete_unsynced"] is None
    _assert_cleanup_keeps_clip(tmp_path, monkeypatch)


def test_access_point_save_cannot_revert_keep(cloud_page, base_form, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from types import SimpleNamespace
    from blueprints import cloud_archive as page
    from helpers.config_updater import config_update_lock
    from services import ap_service

    client, settings, credentials = cloud_page
    settings.write_text("cloud_archive: {provider: dropbox, delete_unsynced: true}")
    credentials.touch()
    monkeypatch.setattr(ap_service, "CONFIG_YAML", str(settings))
    read, resume = Event(), Event()
    load = ap_service.load_config_yaml
    save = page._update_config_yaml

    def pause_after_read(stream):
        cfg = load(stream)
        read.set()
        assert resume.wait(5)
        return cfg

    def save_keep(*args, **kwargs):
        # Let a serialized writer finish before waiting for its lock.
        if config_update_lock.locked():
            resume.set()
        return save(*args, **kwargs)

    def simulate(command, **kwargs):
        if command[:3] == ["sudo", "-n", "mv"]:
            assert Path(command[4]) == settings
            Path(command[3]).replace(settings)
        return SimpleNamespace(returncode=0, stdout="{}")

    monkeypatch.setattr(ap_service, "load_config_yaml", pause_after_read)
    monkeypatch.setattr(page, "_update_config_yaml", save_keep)
    monkeypatch.setattr(ap_service.subprocess, "run", simulate)
    form = dict(base_form, retention_provider="dropbox", keep_clips_until_synced="on")
    with ThreadPoolExecutor(max_workers=1) as pool:
        ap = pool.submit(ap_service.update_ap_config, "sample", "")
        try:
            assert read.wait(5)
            assert client.post("/cloud/settings", data=form).status_code == 302
        finally:
            resume.set()
        assert ap.result(timeout=5)
    saved = yaml.safe_load(settings.read_text())
    assert saved["offline_ap"]["ssid"] == "sample"
    assert saved["cloud_archive"]["delete_unsynced"] is False
    _assert_cleanup_keeps_clip(tmp_path, monkeypatch)


@pytest.mark.parametrize("updated,keep", [
    ("cloud_archive: {provider: '', delete_unsynced: null}", False),
    ("cloud_archive: {provider: '', delete_unsynced: false}", True),
    ("cloud_archive: {provider: dropbox, delete_unsynced: true}", False),
    ("cloud_archive: {provider: dropbox, delete_unsynced: 'false'}", True),
    ("cloud_archive: [", True),
])
def test_dashboard_uses_live_cleanup_policy(cloud_page, updated, keep):
    from services import archive_watchdog

    client, settings, credentials = cloud_page
    credentials.touch()
    assert client.get("/cloud/").status_code == 200
    settings.write_text(updated)
    html = client.get("/cloud/").get_data(as_text=True)
    checkbox = html.split('name="keep_clips_until_synced"', 1)[1].split(">", 1)[0]
    assert ("checked" in checkbox) is keep
    assert archive_watchdog.get_status()["retention"]["delete_unsynced"] is not keep
    if "provider: ''" in updated:
        assert "disabled" in checkbox


@pytest.mark.parametrize("policy", ["null", "false"])
def test_disconnect_interrupted_before_provider_clear(cloud_page, tmp_path, monkeypatch, policy):
    import config
    import errno
    import os
    import subprocess
    import sys
    from hashlib import sha256
    from services import archive_watchdog

    client, settings, credentials = cloud_page
    settings.write_text(f"cloud_archive: {{provider: dropbox, delete_unsynced: {policy}}}")
    credentials.touch()
    archive = tmp_path / "archive"
    archive.mkdir()
    clip = archive / "old.mp4"
    clip.write_bytes(b"keep across restarts")
    digest = sha256(clip.read_bytes()).digest()
    os.utime(clip, (1000, 1000))

    replace = os.replace

    def no_space(source, dest):
        if Path(dest) == settings.with_suffix('.yaml.previous'):
            return replace(source, dest)
        assert Path(dest) == settings
        raise OSError(errno.ENOSPC, "disk full")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(os, "replace", no_space)
        assert client.post("/cloud/api/disconnect").status_code == 500
    assert settings.with_suffix('.yaml.previous').read_bytes() == settings.read_bytes()
    assert not credentials.exists()
    html = client.get("/cloud/").get_data(as_text=True)
    assert "Finish disconnect" in html
    assert ("Automatic protection ends" in html) is (policy == "null")
    assert yaml.safe_load(settings.read_text())["cloud_archive"]["provider"] == "dropbox"
    failed = client.post("/cloud/api/connect", json={"provider": "dropbox", "token": "invalid"})
    assert failed.status_code == 400
    restart = """
import config, sys
from types import SimpleNamespace
from services import archive_watchdog as watchdog
from services.mapping_service import _init_db

config.CONFIG_YAML, config.CLOUD_PROVIDER_CREDS_PATH, config.CLOUD_ARCHIVE_DB_PATH = sys.argv[1:4]
from helpers import session
from pathlib import Path
session.SYNCED = Path(config.CONFIG_YAML).parent / "synchronized"
assert session.SYNCED.exists()
watchdog._archive_root, watchdog._db_path = sys.argv[4:]
_init_db(watchdog._db_path).close()
watchdog._resolve_free_space_target_pct = lambda: 10
watchdog._safe_disk_usage = lambda _: SimpleNamespace(total=1000, free=0)
result = watchdog.force_prune_now()
assert result['kept_unsynced_count'] == 1
assert result['capacity']['capacity_kept_unsynced_count'] == 1
"""
    for _ in range(2):
        subprocess.run([sys.executable, "-c", restart, settings, credentials,
                        tmp_path / "cloud.db", archive, tmp_path / "geo.db"],
                       cwd=Path(config.__file__).parent, check=True, timeout=20)
        assert sha256(clip.read_bytes()).digest() == digest
    assert client.post("/cloud/api/disconnect").get_json()["success"]
    assert yaml.safe_load(settings.read_text())["cloud_archive"]["provider"] == ""
    assert archive_watchdog._resolve_delete_unsynced() is (policy == "null")


class TestSaveSettingsCloudProtectionPersistence:
    """PR #96 review fix: persistence of ``delete_unsynced`` must depend on
    whether a provider is currently connected."""

    def test_no_provider_skips_writing_delete_unsynced(
        self, client, base_form, captured_updates,
    ):
        """When no provider is configured, the form's missing
        ``keep_clips_until_synced`` must NOT cause ``delete_unsynced=True``
        to be written. The config key must be omitted entirely so the
        documented null/auto-default is preserved.
        """
        with patch(
            'blueprints.cloud_archive._get_cloud_config_cached',
            return_value={'provider': ''},
        ), patch(
            'blueprints.cloud_archive.os.path.isfile', return_value=False,
        ):
            r = client.post('/cloud/settings',
                            data=base_form,
                            follow_redirects=False)
        assert r.status_code in (302, 303)
        last = captured_updates['last']
        assert last is not None
        assert 'cloud_archive.delete_unsynced' not in last, (
            "delete_unsynced must NOT be written when provider is not "
            "connected (would override the null/auto-default)"
        )
        assert last['cloud_archive.max_upload_mbps'] == 5

    def test_credentials_lost_after_page_load_cannot_opt_out(self, cloud_page, base_form):
        client, settings, credentials = cloud_page
        credentials.touch()
        assert 'name="retention_provider"' in client.get("/cloud/").get_data(as_text=True)
        credentials.unlink()
        form = dict(base_form, retention_provider="dropbox", max_upload_mbps="15")
        assert client.post("/cloud/settings", data=form).status_code == 302
        saved = yaml.safe_load(settings.read_text())["cloud_archive"]
        assert saved["delete_unsynced"] is None
        assert saved["max_upload_mbps"] == 15

    @pytest.mark.parametrize("checked", [False, True])
    def test_connected_toggle_persists_explicit_policy(self, cloud_page, base_form, checked):
        client, settings, credentials = cloud_page
        credentials.touch()
        form = dict(base_form, retention_provider="dropbox")
        if checked:
            form["keep_clips_until_synced"] = "on"
        response = client.post("/cloud/settings", data=form)
        assert response.status_code == 302
        assert yaml.safe_load(settings.read_text())["cloud_archive"]["delete_unsynced"] is not checked

    def test_form_for_previous_provider_cannot_override_keep(self, cloud_page, base_form):
        client, settings, credentials = cloud_page
        credentials.touch()
        settings.write_text("cloud_archive: {provider: onedrive, delete_unsynced: false}")
        response = client.post("/cloud/settings", data=dict(base_form, retention_provider="dropbox"))
        assert response.status_code == 302
        assert yaml.safe_load(settings.read_text())["cloud_archive"]["delete_unsynced"] is False

    def test_no_provider_other_settings_still_persist(
        self, client, base_form, captured_updates,
    ):
        """Skipping ``delete_unsynced`` MUST NOT block the other fields
        on the form from being saved. Regression guard against an
        accidental short-circuit.
        """
        form = dict(base_form)
        form['max_upload_mbps'] = '15'
        form['cloud_min_retention_days'] = '45'
        with patch(
            'blueprints.cloud_archive._get_cloud_config_cached',
            return_value={'provider': ''},
        ), patch(
            'blueprints.cloud_archive.os.path.isfile', return_value=False,
        ):
            r = client.post('/cloud/settings',
                            data=form,
                            follow_redirects=False)
        assert r.status_code in (302, 303)
        last = captured_updates['last']
        assert last['cloud_archive.max_upload_mbps'] == 15
        assert last['cloud_archive.cloud_min_retention_days'] == 45


class TestSaveSettingsRetryCapClamping:
    """Phase 2.6: ``cloud_retry_max_attempts`` must be clamped to 1-20
    on POST. Out-of-range or non-numeric input must fall back to the
    documented default (5) — never crash the form handler.
    """

    def test_in_range_value_persists(
        self, client, base_form, captured_updates,
    ):
        form = dict(base_form)
        form['cloud_retry_max_attempts'] = '7'
        with patch(
            'blueprints.cloud_archive._get_cloud_config_cached',
            return_value={'provider': ''},
        ), patch(
            'blueprints.cloud_archive.os.path.isfile', return_value=False,
        ):
            r = client.post('/cloud/settings',
                            data=form,
                            follow_redirects=False)
        assert r.status_code in (302, 303)
        last = captured_updates['last']
        assert last['cloud_archive.retry_max_attempts'] == 7

    def test_above_max_clamped_to_twenty(
        self, client, base_form, captured_updates,
    ):
        form = dict(base_form)
        form['cloud_retry_max_attempts'] = '99'
        with patch(
            'blueprints.cloud_archive._get_cloud_config_cached',
            return_value={'provider': ''},
        ), patch(
            'blueprints.cloud_archive.os.path.isfile', return_value=False,
        ):
            r = client.post('/cloud/settings',
                            data=form,
                            follow_redirects=False)
        assert r.status_code in (302, 303)
        last = captured_updates['last']
        assert last['cloud_archive.retry_max_attempts'] == 20

    def test_below_min_clamped_to_one(
        self, client, base_form, captured_updates,
    ):
        form = dict(base_form)
        form['cloud_retry_max_attempts'] = '0'
        with patch(
            'blueprints.cloud_archive._get_cloud_config_cached',
            return_value={'provider': ''},
        ), patch(
            'blueprints.cloud_archive.os.path.isfile', return_value=False,
        ):
            r = client.post('/cloud/settings',
                            data=form,
                            follow_redirects=False)
        assert r.status_code in (302, 303)
        last = captured_updates['last']
        assert last['cloud_archive.retry_max_attempts'] == 1

    def test_negative_clamped_to_one(
        self, client, base_form, captured_updates,
    ):
        form = dict(base_form)
        form['cloud_retry_max_attempts'] = '-5'
        with patch(
            'blueprints.cloud_archive._get_cloud_config_cached',
            return_value={'provider': ''},
        ), patch(
            'blueprints.cloud_archive.os.path.isfile', return_value=False,
        ):
            r = client.post('/cloud/settings',
                            data=form,
                            follow_redirects=False)
        assert r.status_code in (302, 303)
        last = captured_updates['last']
        assert last['cloud_archive.retry_max_attempts'] == 1

    def test_non_numeric_falls_back_to_default(
        self, client, base_form, captured_updates,
    ):
        form = dict(base_form)
        form['cloud_retry_max_attempts'] = 'abc'
        with patch(
            'blueprints.cloud_archive._get_cloud_config_cached',
            return_value={'provider': ''},
        ), patch(
            'blueprints.cloud_archive.os.path.isfile', return_value=False,
        ):
            r = client.post('/cloud/settings',
                            data=form,
                            follow_redirects=False)
        assert r.status_code in (302, 303)
        last = captured_updates['last']
        # Default is 5 (matches config.yaml seed).
        assert last['cloud_archive.retry_max_attempts'] == 5

    def test_missing_field_falls_back_to_default(
        self, client, base_form, captured_updates,
    ):
        # base_form does NOT include cloud_retry_max_attempts at all —
        # POST handler must still write the default rather than crash
        # or skip the key.
        with patch(
            'blueprints.cloud_archive._get_cloud_config_cached',
            return_value={'provider': ''},
        ), patch(
            'blueprints.cloud_archive.os.path.isfile', return_value=False,
        ):
            r = client.post('/cloud/settings',
                            data=base_form,
                            follow_redirects=False)
        assert r.status_code in (302, 303)
        last = captured_updates['last']
        assert last['cloud_archive.retry_max_attempts'] == 5


class TestArchiveCleanupHttpContract:
    """Phase 3a.1 (#98 / closes #91) post-review fix: ``POST /api/archive_cleanup``
    must preserve the legacy 500-on-error HTTP contract that the endpoint
    advertised before the refactor.

    Before the refactor: ``trigger_archive_cleanup`` raised on watchdog
    failure; the blueprint's outer ``try/except`` produced HTTP 500.
    After the refactor: the shim swallows watchdog exceptions and
    returns ``{'error': '...'}``; the blueprint must convert that
    structured error back into an HTTP 500 so external automation /
    front-end code that keys on the status code keeps working.

    Successful runs (including the watchdog's ``status='already_running'``
    short-circuit, which is normal control flow, not an error) MUST
    return HTTP 200.
    """

    def test_successful_prune_returns_200(self, client):
        with patch(
            'services.video_archive_service.trigger_archive_cleanup',
            return_value={
                'deleted_count': 7,
                'freed_bytes': 1_400_000,
                'scanned': 100,
                'kept_unsynced_count': 0,
                'duration_seconds': 0.42,
            },
        ):
            r = client.post('/cloud/api/archive_cleanup')
        assert r.status_code == 200
        body = r.get_json()
        assert body['success'] is True
        assert body['result']['deleted_count'] == 7
        assert body['result']['freed_bytes'] == 1_400_000

    def test_already_running_returns_200(self, client):
        # The watchdog's ``_retention_running`` guard short-circuits with
        # a synthetic summary carrying ``status='already_running'``.
        # That's a normal control-flow signal — NOT an error — so the
        # endpoint MUST return 200 so the front end can render
        # "Cleanup already in progress" instead of an error toast.
        with patch(
            'services.video_archive_service.trigger_archive_cleanup',
            return_value={
                'deleted_count': 0,
                'freed_bytes': 0,
                'scanned': 0,
                'status': 'already_running',
                'duration_seconds': 0.001,
            },
        ):
            r = client.post('/cloud/api/archive_cleanup')
        assert r.status_code == 200
        body = r.get_json()
        assert body['success'] is True
        assert body['result']['status'] == 'already_running'

    def test_watchdog_error_dict_returns_500(self, client):
        # The shim catches watchdog exceptions and converts them to
        # ``{'error': '<exc>', ...}``. The blueprint MUST translate
        # that back into an HTTP 500 + ``success=False`` so the legacy
        # contract is preserved. Without this translation, callers
        # would treat watchdog crashes as silent successes.
        with patch(
            'services.video_archive_service.trigger_archive_cleanup',
            return_value={
                'deleted_count': 0,
                'freed_bytes': 0,
                'scanned': 0,
                'error': 'watchdog raised: synthetic',
            },
        ):
            r = client.post('/cloud/api/archive_cleanup')
        assert r.status_code == 500
        body = r.get_json()
        assert body['success'] is False
        assert 'synthetic' in body['message']
        # The structured error dict is preserved in the response so
        # debuggers can see the full context (cutoff, scanned, etc.).
        assert body['result']['error'] == 'watchdog raised: synthetic'

    def test_watchdog_not_started_returns_500(self, client):
        # ``force_prune_now`` returns ``{'error': 'watchdog not started', ...}``
        # without raising when the daemon isn't running. Per the legacy
        # contract this is still an error condition (the user clicked
        # "Run cleanup now" and nothing happened), so 500 is correct.
        with patch(
            'services.video_archive_service.trigger_archive_cleanup',
            return_value={
                'deleted_count': 0,
                'freed_bytes': 0,
                'scanned': 0,
                'error': 'watchdog not started',
            },
        ):
            r = client.post('/cloud/api/archive_cleanup')
        assert r.status_code == 500
        body = r.get_json()
        assert body['success'] is False
        assert body['message'] == 'watchdog not started'

    def test_unexpected_exception_returns_500(self, client):
        # Defense in depth: even if the shim itself raises (e.g.
        # ImportError on the local import), the endpoint's outer
        # try/except must still return a clean 500 rather than
        # leaking a traceback.
        with patch(
            'services.video_archive_service.trigger_archive_cleanup',
            side_effect=RuntimeError("synthetic"),
        ):
            r = client.post('/cloud/api/archive_cleanup')
        assert r.status_code == 500
        body = r.get_json()
        assert body['success'] is False
        assert 'synthetic' in body['message']
