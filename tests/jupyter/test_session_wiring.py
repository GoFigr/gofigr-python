"""\
Tests that the Jupyter extension puts one Session behind everything: the injected gf, the publisher and
asset sync. Uses a fake client, so no server is needed.

Copyright (c) 2026, Flagstaff Solutions, LLC
All rights reserved.

"""
import os
from unittest import mock

import pytest

import gofigr
import gofigr.jupyter
import gofigr.settings
from gofigr.widget import StartupWidget
from tests.test_session import DEMO_ID, PRIMARY_ID, FakeAnalysis, FakeClient

CONFIGURE = "configure(username='tester', password='x', api_key=None, workspace={workspace}, analysis={analysis})"


class FetchableAnalysis(FakeAnalysis):
    def fetch(self):
        return self


@pytest.fixture
def wired(harness, monkeypatch):
    """A harness whose extension is loaded but not auto-configured, with the client replaced by a fake."""
    client = FakeClient()
    for workspace in client.workspaces:
        workspace.get_analysis = lambda name, description="", create=True, _ws=workspace: \
            FetchableAnalysis(name, _ws)

    # No config file and a clean environment, so a developer's own settings never reach the test
    monkeypatch.setattr(gofigr.settings, "find_config", lambda *args, **kwargs: None)
    for name in [name for name in os.environ if name.startswith("GF_") and not name.startswith("GF_TEST_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GF_AUTO_CONFIGURE", "false")

    def make_client(settings):
        client.settings = settings
        return client

    monkeypatch.setattr(gofigr.jupyter, "GoFigr", make_client)
    monkeypatch.setattr(StartupWidget, "show", lambda self: None)

    result = harness.run_cell("%load_ext gofigr")
    assert not result.error_in_exec
    harness.get_extension().resolver.enable_proxy = False
    return harness, client


def configure(harness, workspace="None", analysis="NotebookName()"):
    result = harness.run_cell(CONFIGURE.format(workspace=workspace, analysis=analysis))
    assert not result.error_in_exec, result.error_in_exec
    return harness.get_extension()


def test_one_session_behind_gf_publisher_and_sync(wired):
    harness, client = wired
    ext = configure(harness, analysis="'Explicit'")

    session = ext.session
    assert gofigr.is_session(session)
    assert harness.shell.user_ns["gf"] is session
    assert ext.gf is session
    assert ext.publisher.session is session
    assert session.publisher is ext.publisher
    assert session.gf is client
    assert session.asset_log is ext.asset_log
    assert type(session.sync).__name__ == "AssetSync"
    assert session.sync.workspace_id == PRIMARY_ID
    assert session.sync.analysis_id == session.analysis.api_id
    assert gofigr.get_session() is session
    # The injected gf still answers for the client
    assert harness.shell.user_ns["gf"].username == "tester"


def test_explicit_workspace_is_shared_by_figures_and_assets(wired):
    harness, client = wired
    ext = configure(harness, workspace=f"'{DEMO_ID}'", analysis="'Explicit'")

    assert ext.publisher.workspace is client.demo
    assert ext.session.sync.workspace_id == DEMO_ID
    assert ext.publisher.analysis.workspace is client.demo


def test_pending_analysis_resolves_for_publisher_and_sync_together(wired):
    harness, _ = wired
    ext = configure(harness)
    session = ext.session
    assert session.analysis_pending
    assert session.sync.analysis_id is None

    # A file synced before the notebook's name is known is deferred, not sent to the wrong place
    assert session.sync.sync_revision("data.csv") is None
    assert session.sync.deferred_syncs == ["data.csv"]

    harness.inject_notebook_metadata()
    with mock.patch.object(type(session.sync), "process_deferred_syncs") as process:
        harness.run_cell("1 + 1")  # post_run_cell resolves the analysis

    assert not session.analysis_pending
    assert ext.publisher.analysis is session.analysis
    assert session.analysis.name == harness.notebook_name.replace(".ipynb", "")
    assert session.sync.analysis_id == session.analysis.api_id
    process.assert_called_once()


def test_reconfigure_keeps_the_asset_log_and_replaces_the_session(wired):
    harness, _ = wired
    first = configure(harness, analysis="'One'").session
    first.asset_log["asset-1"] = "revision-1"

    second = configure(harness, analysis="'Two'").session
    assert second is not first
    assert second.asset_log == {"asset-1": "revision-1"}
    assert harness.shell.user_ns["gf"] is second


def test_settings_reach_the_session_and_publisher(wired, monkeypatch):
    harness, client = wired
    monkeypatch.setenv("GF_WORKSPACE", DEMO_ID)
    monkeypatch.setenv("GF_AUTO_PUBLISH", "false")
    monkeypatch.setenv("GF_SAVE_PICKLE", "false")

    result = harness.run_cell("configure(username='tester', password='x', analysis='Explicit')")
    assert not result.error_in_exec, result.error_in_exec
    ext = harness.get_extension()

    assert ext.session.settings is client.settings
    assert ext.session.settings.where("workspace") == "environment (GF_WORKSPACE)"
    assert ext.publisher.workspace is client.demo
    assert ext.auto_publish is False
    assert ext.publisher.save_pickle is False


def test_explicit_none_overrides_the_environment(wired, monkeypatch):
    harness, client = wired
    monkeypatch.setenv("GF_WORKSPACE", DEMO_ID)
    ext = configure(harness, workspace="None", analysis="'Explicit'")
    assert ext.publisher.workspace is client.primary


def test_analysis_defaults_to_the_notebook_name(wired):
    harness, _ = wired
    result = harness.run_cell("configure(username='tester', password='x')")
    assert not result.error_in_exec, result.error_in_exec
    assert harness.get_extension().session.analysis_pending


def test_survives_reloading_the_extension(wired):
    """%reload_ext re-creates the classes in the gofigr module while gofigr.publisher keeps the old ones."""
    harness, client = wired
    configure(harness, analysis="'Before'")

    result = harness.run_cell("%reload_ext gofigr")
    assert not result.error_in_exec, result.error_in_exec
    harness.get_extension().resolver.enable_proxy = False

    ext = configure(harness)
    session = ext.session
    assert gofigr.is_session(session)
    assert ext.publisher.session is session, "the publisher must not build a second session"
    assert session.gf is client
    assert session.analysis_pending
    assert session.sync.session is session
    assert harness.shell.user_ns["gf"] is session

    harness.inject_notebook_metadata()
    harness.run_cell("1 + 1")
    assert not session.analysis_pending
    assert ext.publisher.analysis is session.analysis
