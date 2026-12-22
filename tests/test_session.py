"""\
Tests for Session: the one object that knows the workspace, analysis and asset log, and what
Publisher and AssetSync take from it. No server needed.
"""
import os
import sys
import tempfile
import unittest
import warnings
from unittest import mock

import gofigr
from gofigr import AssetSync, GoFigr, NotebookName, Session, Settings
from gofigr.publisher import Publisher

PRIMARY_ID = "11111111-1111-4111-8111-111111111111"
DEMO_ID = "22222222-2222-4222-8222-222222222222"
ELSEWHERE_ID = "33333333-3333-4333-8333-333333333333"


class FakeAnalysis:
    def __init__(self, name, workspace):
        self.name = name
        self.workspace = workspace
        self.api_id = f"analysis:{workspace.name}:{name}"


class FakeWorkspace:
    def __init__(self, api_id, name, workspace_type="secondary"):
        self.api_id = api_id
        self.name = name
        self.workspace_type = workspace_type
        self.fetched = False

    def fetch(self):
        self.fetched = True
        return self

    def get_analysis(self, name, description="", create=True):  # pylint: disable=unused-argument
        return FakeAnalysis(name, self)


class FakeClient:
    """Stands in for GoFigr: an account with a primary workspace and one more."""

    def __init__(self, settings=None):
        self.settings = settings or Settings()
        self.primary = FakeWorkspace(PRIMARY_ID, "Scratchpad", "primary")
        self.demo = FakeWorkspace(DEMO_ID, "Demo")
        self.workspaces = [self.primary, self.demo]
        self.username = "tester"

    def find_workspace(self, query):
        if query is None:
            return self.primary
        if isinstance(query, FakeWorkspace):
            return query
        matches = [wx for wx in self.workspaces if query in (wx.api_id, wx.name)]
        if not matches:
            raise RuntimeError(f"No such workspace: {query}")
        return matches[0]

    def find_analysis(self, workspace, query):
        if isinstance(query, FakeAnalysis) or gofigr.is_notebook_name(query):
            return query
        return workspace.get_analysis(name=query)

    def reserve_short_id_prefix(self):
        raise RuntimeError("no server")


def configured(workspace=None, analysis=None):
    """Settings as if the environment named a workspace and analysis. A developer's own config is never read."""
    environ = {name: value for name, value in (("GF_WORKSPACE", workspace), ("GF_ANALYSIS", analysis)) if value}
    return Settings.load(config_path=None, environ=environ, databricks={})


class TestSessionWorkspace(unittest.TestCase):
    def setUp(self):
        self.gf = FakeClient()

    def test_explicit_id_name_and_object(self):
        settings = configured(workspace=PRIMARY_ID)
        for workspace in (DEMO_ID, "Demo", self.gf.demo):
            self.assertIs(Session(self.gf, workspace=workspace, analysis="A", settings=settings).workspace,
                          self.gf.demo)

    def test_explicit_workspace_must_exist(self):
        with self.assertRaises(RuntimeError):
            Session(self.gf, workspace=ELSEWHERE_ID, analysis="A")

    def test_configured_by_id_any_case_or_name(self):
        for value in (DEMO_ID, DEMO_ID.upper(), "Demo"):
            session = Session(self.gf, analysis="A", settings=configured(workspace=value))
            self.assertIs(session.workspace, self.gf.demo)
            self.assertTrue(session.workspace.fetched)

    def test_workspace_given_as_a_setting_argument(self):
        settings = Settings().replace(workspace=self.gf.demo)
        self.assertIs(Session(self.gf, analysis="A", settings=settings).workspace, self.gf.demo)

    def test_nothing_configured_uses_primary(self):
        self.assertIs(Session(self.gf, analysis="A", settings=Settings()).workspace, self.gf.primary)

    def test_unreachable_configured_workspace_stops_and_says_where_it_was_set(self):
        with self.assertRaisesRegex(ValueError, r"set by environment \(GF_WORKSPACE\), is not among the workspaces"):
            Session(self.gf, analysis="A", settings=configured(workspace=ELSEWHERE_ID))

    def test_ambiguous_configured_name_stops(self):
        self.gf.workspaces.append(FakeWorkspace(ELSEWHERE_ID, "Demo"))
        with self.assertRaisesRegex(ValueError, "matches 2 workspaces"):
            Session(self.gf, analysis="A", settings=configured(workspace="Demo"))

    def test_settings_default_to_the_clients(self):
        self.gf.settings = configured(workspace=DEMO_ID, analysis="Configured")
        session = Session(self.gf)
        self.assertIs(session.settings, self.gf.settings)
        self.assertIs(session.workspace, self.gf.demo)
        self.assertEqual(session.analysis.name, "Configured")


class TestSessionAnalysis(unittest.TestCase):
    def setUp(self):
        self.gf = FakeClient()

    def test_explicit_and_configured(self):
        settings = configured(analysis="Configured")
        self.assertEqual(Session(self.gf, analysis="Explicit", settings=settings).analysis.name, "Explicit")
        self.assertEqual(Session(self.gf, settings=settings).analysis.name, "Configured")

    def test_analysis_belongs_to_the_session_workspace(self):
        session = Session(self.gf, analysis="A", settings=configured(workspace=DEMO_ID))
        self.assertIs(session.analysis.workspace, self.gf.demo)

    def test_notebook_name_from_configuration_is_pending(self):
        session = Session(self.gf, settings=configured(analysis="NotebookName"))
        self.assertTrue(session.analysis_pending)
        self.assertIsNone(session.analysis_id)

    def test_defaults_to_the_running_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = os.path.join(tmp, "make_figures.py")
            open(script, "w", encoding="utf-8").close()
            with mock.patch.object(sys, "argv", [script]), \
                    mock.patch.object(gofigr, "get_ipython", return_value=None):
                session = Session(self.gf)
        self.assertEqual(session.analysis.name, "make_figures")
        self.assertEqual(session.analysis_id, "analysis:Scratchpad:make_figures")

    def test_no_script_to_name_it_after(self):
        with mock.patch.object(sys, "argv", [""]), \
                mock.patch.object(gofigr, "get_ipython", return_value=None), self.assertRaises(ValueError):
            Session(self.gf)

    def test_interactive_session_is_not_named_after_its_launcher(self):
        with mock.patch.object(sys, "argv", [__file__]), \
                mock.patch.object(gofigr, "get_ipython", return_value=object()), self.assertRaises(ValueError):
            Session(self.gf)


class TestSyncAndPublisherShareTheSession(unittest.TestCase):
    def setUp(self):
        self.gf = FakeClient(settings=configured(workspace=DEMO_ID))
        self.session = Session(self.gf, analysis="A")

    def test_sync_takes_everything_from_the_session(self):
        sync = self.session.sync
        self.assertEqual(type(sync).__name__, "AssetSync")
        self.assertIs(self.session.sync, sync)
        self.assertEqual(sync.workspace_id, DEMO_ID)
        self.assertEqual(sync.analysis_id, self.session.analysis.api_id)
        self.assertIs(sync.asset_log, self.session.asset_log)

    def test_sync_follows_the_session_when_its_analysis_is_resolved_later(self):
        self.session.analysis = NotebookName()
        sync = self.session.sync
        self.assertIsNone(sync.analysis_id)
        self.session.analysis = FakeAnalysis("notebook", self.gf.demo)
        self.assertEqual(sync.analysis_id, "analysis:Demo:notebook")

    def test_readers_and_open_go_through_the_session_sync(self):
        with mock.patch.object(self.session.sync, "read_csv", return_value="frame") as read_csv, \
                mock.patch.object(self.session.sync, "open", return_value="handle") as sync_open:
            self.assertEqual(self.session.read_csv("cohort.csv", sep="\t"), "frame")
            self.assertEqual(self.session.open("cohort.csv"), "handle")
        read_csv.assert_called_once_with("cohort.csv", sep="\t")
        sync_open.assert_called_once_with("cohort.csv")

    def test_asset_sync_refuses_a_bare_client(self):
        with self.assertRaisesRegex(TypeError, "takes a Session"):
            AssetSync(self.gf)

    def test_publisher_from_a_session(self):
        publisher = Publisher(session=self.session)
        self.assertIs(publisher.session, self.session)
        self.assertIs(publisher.gf, self.gf)
        self.assertIs(publisher.workspace, self.gf.demo)
        self.assertEqual(publisher.analysis.name, "A")
        self.assertIs(self.session.publisher, publisher)

    def test_session_accepted_where_a_client_was(self):
        self.assertIs(Publisher(self.session).session, self.session)

    def test_publisher_analysis_assignment_repoints_the_session(self):
        publisher = Publisher(session=self.session)
        publisher.analysis = FakeAnalysis("renamed", self.gf.demo)
        self.assertEqual(self.session.analysis.name, "renamed")
        self.assertEqual(self.session.sync.analysis_id, "analysis:Demo:renamed")

    def test_publisher_with_its_own_workspace_and_analysis_builds_a_session(self):
        publisher = Publisher(self.gf, workspace=PRIMARY_ID, analysis="Penguins")
        self.assertIs(publisher.workspace, self.gf.primary)
        self.assertEqual(publisher.analysis.name, "Penguins")
        self.assertEqual(publisher.session.sync.workspace_id, PRIMARY_ID)

    def test_publisher_without_a_workspace_uses_the_configured_one(self):
        publisher = Publisher(self.gf, analysis="Penguins")
        self.assertIs(publisher.workspace, self.gf.demo)

    def test_publisher_with_no_client_joins_the_active_session(self):
        with mock.patch.object(gofigr, "get_session", return_value=self.session):
            same = Publisher()
            derived = Publisher(workspace=PRIMARY_ID, analysis="Penguins")
        self.assertIs(same.session, self.session)
        self.assertIs(derived.session.asset_log, self.session.asset_log)
        self.assertIs(derived.workspace, self.gf.primary)

    def test_publisher_overrides_on_a_session_derive_a_new_one(self):
        publisher = Publisher(session=self.session, analysis="Other")
        self.assertIsNot(publisher.session, self.session)
        self.assertEqual(publisher.analysis.name, "Other")
        self.assertIs(publisher.session.asset_log, self.session.asset_log)
        self.assertEqual(self.session.analysis.name, "A")


class TestDerivedSessions(unittest.TestCase):
    def setUp(self):
        self.gf = FakeClient()
        self.session = Session(self.gf, analysis="A")

    def test_at_keeps_client_and_asset_log(self):
        other = self.session.at(workspace=DEMO_ID, analysis="B")
        self.assertIs(other.gf, self.gf)
        self.assertIs(other.asset_log, self.session.asset_log)
        self.assertIs(other.workspace, self.gf.demo)
        self.assertEqual(other.analysis.name, "B")
        self.assertIs(self.session.workspace, self.gf.primary)

    def test_at_another_analysis_in_the_same_workspace(self):
        other = self.session.at(analysis="B")
        self.assertIs(other.workspace, self.gf.primary)
        self.assertEqual(other.analysis.name, "B")

    def test_at_another_workspace_needs_an_analysis(self):
        with self.assertRaises(ValueError):
            self.session.at(workspace=DEMO_ID)

    def test_session_stands_in_for_the_client(self):
        self.assertEqual(self.session.username, "tester")
        self.assertIs(self.session.workspaces, self.gf.workspaces)
        with self.assertRaises(AttributeError):
            self.session.no_such_attribute  # pylint: disable=pointless-statement


class TestDefaultSession(unittest.TestCase):
    def tearDown(self):
        gofigr._DEFAULT_SESSION = None  # pylint: disable=protected-access

    def test_init_starts_the_default_session(self):
        self.assertIsNone(gofigr.get_session())
        session = gofigr.init(gf=FakeClient(), analysis="A")
        self.assertTrue(gofigr.is_session(session))
        self.assertIs(gofigr.get_session(), session)


class TestClientIsContextFree(unittest.TestCase):
    def setUp(self):
        self.gf = GoFigr(username="tester", password="x", authenticate=False, settings=Settings())

    def tearDown(self):
        gofigr._DEFAULT_SESSION = None  # pylint: disable=protected-access

    def test_moved_attributes_forward_to_the_default_session_with_a_warning(self):
        demo = FakeWorkspace(DEMO_ID, "Demo")
        with mock.patch.object(GoFigr, "find_workspace", return_value=demo), \
                mock.patch.object(GoFigr, "find_analysis", return_value=FakeAnalysis("A", demo)):
            session = gofigr.init(gf=self.gf, analysis="A")
        with self.assertWarnsRegex(DeprecationWarning, "moved to the session"):
            self.assertIs(self.gf.sync, session.sync)
        with self.assertWarns(DeprecationWarning):
            self.assertEqual(self.gf.workspace_id, DEMO_ID)
        with self.assertWarns(DeprecationWarning):
            self.assertIs(self.gf.asset_log, session.asset_log)

    def test_moved_attributes_explain_themselves_when_no_session_can_be_made(self):
        with mock.patch.object(GoFigr, "find_workspace", return_value=FakeWorkspace(DEMO_ID, "Demo")), \
                mock.patch.object(sys, "argv", [""]):
            with self.assertRaisesRegex(AttributeError, "moved to the session"):
                self.gf.read_csv  # pylint: disable=pointless-statement
        self.assertIsNone(gofigr.get_session())

    def test_unknown_attributes_are_plain_errors(self):
        with self.assertRaisesRegex(AttributeError, "no attribute 'nonsense'"):
            self.gf.nonsense  # pylint: disable=pointless-statement
        self.assertFalse(hasattr(self.gf, "nonsense"))

    def test_client_takes_no_workspace(self):
        with self.assertRaises(TypeError):
            GoFigr(authenticate=False, settings=Settings(), workspace_id=DEMO_ID)  # pylint: disable=unexpected-keyword-arg

    def test_client_takes_credentials_from_settings_unless_given(self):
        settings = Settings.load(config_path=None, databricks={},
                                 environ={"GF_API_KEY": "env-key", "GF_URL": "https://api.example"})  # pragma: allowlist secret
        gf = GoFigr(authenticate=False, settings=settings)
        self.assertEqual((gf.api_key, gf.service_url), ("env-key", "https://api.example"))
        self.assertIs(gf.settings, settings)

        gf = GoFigr(username="tester", password="x", api_key=None, authenticate=False, settings=settings)
        self.assertEqual((gf.username, gf.api_key, gf.service_url), ("tester", None, "https://api.example"))
        self.assertTrue(gf.settings.is_explicit("api_key"))


class TestLoginErrors(unittest.TestCase):
    """A login that fails says whether the credentials were refused or the server never checked them."""

    def _login(self, status_code):
        response = mock.Mock(status_code=status_code)
        with mock.patch("gofigr.requests.session") as session:
            session.return_value.post.return_value = response
            return GoFigr(username="tester", password="x", api_key=None, url="https://api.example",
                          settings=Settings())

    def test_refused_credentials(self):
        for status in (400, 401, 403):
            with self.assertRaisesRegex(RuntimeError, rf"Authentication failed \(HTTP {status}\).*api\.example"):
                self._login(status)

    def test_server_down_is_not_called_an_authentication_failure(self):
        for status in (502, 503):
            with self.assertRaises(RuntimeError) as raised:
                self._login(status)
            message = str(raised.exception)
            self.assertIn(f"HTTP {status}", message)
            self.assertIn("down or still starting up", message)
            # The Jupyter extension tells users to check their API key when it sees these two words
            self.assertFalse("auth" in message.lower() and "failed" in message.lower())

    def test_other_answers_point_at_the_url(self):
        with self.assertRaisesRegex(RuntimeError, "HTTP 404. Please check the API URL"):
            self._login(404)
