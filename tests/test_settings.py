"""\
Tests for Settings: the single place where arguments, the environment, Databricks secrets, the config file
and the defaults are reconciled. Nothing here reads the developer's own environment or config file.
"""
import json
import os
import tempfile
import unittest

from gofigr.settings import API_URL, UNSET, Settings, Source, find_config


def load(config=None, environ=None, databricks=None, **arguments):
    """Settings.load() with every outside source supplied by the test."""
    with tempfile.TemporaryDirectory() as tmp:
        path = None
        if config is not None:
            path = os.path.join(tmp, ".gofigr")
            with open(path, "w", encoding="utf-8") as f:
                f.write(config if isinstance(config, str) else json.dumps(config))
        return Settings.load(config_path=path, environ=environ or {}, databricks=databricks or {}, **arguments)


class TestPrecedence(unittest.TestCase):
    def test_defaults(self):
        settings = load()
        self.assertEqual(settings, Settings())
        self.assertEqual(settings.url, API_URL)
        self.assertIsNone(settings.workspace)
        self.assertTrue(settings.auto_publish)
        self.assertTrue(settings.auto_configure)
        self.assertFalse(settings.auto_assign)
        self.assertEqual(settings.source_of("workspace"), Source.DEFAULT)

    def test_each_source_alone(self):
        self.assertEqual(load(config={"workspace": "file"}).workspace, "file")
        self.assertEqual(load(databricks={"workspace": "dbx"}).workspace, "dbx")
        self.assertEqual(load(environ={"GF_WORKSPACE": "env"}).workspace, "env")
        self.assertEqual(load(workspace="arg").workspace, "arg")

    def test_order_argument_environment_databricks_file(self):
        everywhere = {"config": {"workspace": "file"}, "databricks": {"workspace": "dbx"},
                      "environ": {"GF_WORKSPACE": "env"}}
        settings = load(workspace="arg", **everywhere)
        self.assertEqual((settings.workspace, settings.source_of("workspace")), ("arg", Source.ARGUMENT))

        settings = load(**everywhere)
        self.assertEqual((settings.workspace, settings.source_of("workspace")), ("env", Source.ENVIRONMENT))

        del everywhere["environ"]
        settings = load(**everywhere)
        self.assertEqual((settings.workspace, settings.source_of("workspace")), ("dbx", Source.DATABRICKS))

        del everywhere["databricks"]
        settings = load(**everywhere)
        self.assertEqual((settings.workspace, settings.source_of("workspace")), ("file", Source.CONFIG_FILE))

    def test_settings_resolve_independently(self):
        settings = load(config={"api_key": "file-key", "workspace": "file-ws", "url": "https://file"},  # pragma: allowlist secret
                        environ={"GF_URL": "https://env"}, api_key="arg-key")  # pragma: allowlist secret
        self.assertEqual((settings.api_key, settings.url, settings.workspace),
                         ("arg-key", "https://env", "file-ws"))
        self.assertTrue(settings.is_explicit("api_key"))
        self.assertFalse(settings.is_explicit("url"))


class TestArguments(unittest.TestCase):
    def test_unset_means_not_given(self):
        settings = load(config={"api_key": "file-key"}, api_key=UNSET)
        self.assertEqual((settings.api_key, settings.source_of("api_key")), ("file-key", Source.CONFIG_FILE))

    def test_none_means_given_and_stops_the_lookup(self):
        settings = load(config={"api_key": "file-key"}, environ={"GF_API_KEY": "env-key"}, api_key=None)
        self.assertIsNone(settings.api_key)
        self.assertTrue(settings.is_explicit("api_key"))

    def test_objects_pass_through_untouched(self):
        marker = object()
        self.assertIs(load(workspace=marker).workspace, marker)

    def test_unknown_setting_is_an_error(self):
        with self.assertRaisesRegex(TypeError, "workspace_id"):
            load(workspace_id="x")

    def test_unset_is_falsy_and_a_singleton(self):
        self.assertFalse(UNSET)
        self.assertIs(type(UNSET)(), UNSET)
        self.assertEqual(repr(UNSET), "UNSET")


class TestParsing(unittest.TestCase):
    def test_booleans_from_the_environment(self):
        for text, expected in (("true", True), ("TRUE", True), ("yes", True), ("1", True),
                               ("false", False), ("False", False), ("no", False), ("0", False)):
            self.assertIs(load(environ={"GF_AUTO_PUBLISH": text}).auto_publish, expected, text)

    def test_every_boolean_setting_is_parsed(self):
        environ = {f"GF_{name.upper()}": "false" for name in
                   ("auto_configure", "auto_publish", "auto_assign", "save_pickle", "show_watermark")}
        settings = load(environ=environ)
        self.assertEqual([settings.auto_configure, settings.auto_publish, settings.auto_assign,
                          settings.save_pickle, settings.show_watermark], [False] * 5)

    def test_booleans_from_the_config_file_stay_booleans(self):
        self.assertIs(load(config={"auto_publish": False}).auto_publish, False)

    def test_bad_boolean_names_the_variable(self):
        with self.assertRaisesRegex(ValueError, "GF_AUTO_PUBLISH.*maybe"):
            load(environ={"GF_AUTO_PUBLISH": "maybe"})
        with self.assertRaisesRegex(ValueError, r"auto_publish \(config file\)"):
            load(config={"auto_publish": "maybe"})

    def test_empty_and_blank_text_is_no_value(self):
        settings = load(config={"workspace": "file"}, environ={"GF_WORKSPACE": "  ", "GF_ANALYSIS": ""})
        self.assertEqual(settings.workspace, "file")
        self.assertIsNone(settings.analysis)
        self.assertIsNone(load(workspace="").workspace)

    def test_text_is_trimmed(self):
        self.assertEqual(load(environ={"GF_WORKSPACE": " Demo "}).workspace, "Demo")

    def test_null_in_the_config_file_is_no_value(self):
        settings = load(config={"api_key": None, "default_metadata": None}, environ={"GF_API_KEY": "env-key"})
        self.assertEqual(settings.api_key, "env-key")
        self.assertIsNone(settings.default_metadata)

    def test_default_metadata(self):
        self.assertEqual(load(config={"default_metadata": {"study": "A"}}).default_metadata, {"study": "A"})
        self.assertEqual(load(environ={"GF_DEFAULT_METADATA": '{"study": "B"}'}).default_metadata, {"study": "B"})
        with self.assertRaisesRegex(ValueError, "GF_DEFAULT_METADATA"):
            load(environ={"GF_DEFAULT_METADATA": "[1, 2]"})

    def test_what_gfconfig_writes(self):
        settings = load(config={"api_key": "k", "url": "https://api.example", "auto_configure": True,
                                "auto_publish": False, "default_metadata": None, "workspace": "ws-id"})
        self.assertEqual((settings.api_key, settings.url, settings.auto_publish, settings.workspace),
                         ("k", "https://api.example", False, "ws-id"))


class TestConfigFile(unittest.TestCase):
    def test_broken_file_is_reported_with_its_path(self):
        with self.assertRaisesRegex(RuntimeError, r"Error parsing configuration file .*\.gofigr"):
            load(config="{not json")
        with self.assertRaisesRegex(RuntimeError, "must contain a JSON object"):
            load(config="[1, 2]")

    def test_no_file(self):
        self.assertIsNone(load().config_path)

    def test_find_config_walks_up_then_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = os.path.realpath(tmp)
            nested = os.path.join(tmp, "a", "b")
            os.makedirs(nested)
            self.assertNotEqual(find_config(nested), os.path.join(tmp, ".gofigr"))

            open(os.path.join(tmp, ".gofigr"), "w", encoding="utf-8").close()
            self.assertEqual(find_config(nested), os.path.join(tmp, ".gofigr"))

            open(os.path.join(nested, ".gofigr"), "w", encoding="utf-8").close()
            self.assertEqual(find_config(nested), os.path.join(nested, ".gofigr"))

    def test_unknown_keys_in_the_file_are_ignored(self):
        self.assertEqual(load(config={"something_else": 1, "workspace": "ws"}).workspace, "ws")


class TestProvenance(unittest.TestCase):
    def setUp(self):
        self.settings = load(config={"api_key": "secret-key", "workspace": "file-ws"},  # pragma: allowlist secret
                             environ={"GF_URL": "https://env"}, analysis="Explicit")

    def test_where(self):
        self.assertEqual(self.settings.where("url"), "environment (GF_URL)")
        self.assertRegex(self.settings.where("workspace"), r"^config file \(.*\.gofigr\)$")
        self.assertEqual(self.settings.where("analysis"), "argument")
        self.assertEqual(self.settings.where("auto_publish"), "default")
        with self.assertRaises(KeyError):
            self.settings.source_of("nonsense")

    def test_describe_lists_everything_and_masks_secrets(self):
        rows = {name: (value, where) for name, value, where in self.settings.describe()}
        self.assertEqual(set(rows), set(Settings.names()))
        self.assertEqual(rows["api_key"][0], "********")
        self.assertIsNone(rows["password"][0])
        self.assertNotIn("secret-key", str(self.settings))
        self.assertIn("workspace = 'file-ws'", str(self.settings))

    def test_replace_overrides_as_arguments_and_leaves_unset_alone(self):
        changed = self.settings.replace(workspace="other", api_key=UNSET, auto_publish="false")
        self.assertEqual((changed.workspace, changed.api_key, changed.auto_publish), ("other", "secret-key", False))
        self.assertTrue(changed.is_explicit("workspace"))
        self.assertEqual(changed.source_of("api_key"), Source.CONFIG_FILE)
        self.assertEqual(self.settings.workspace, "file-ws")
        self.assertIs(self.settings.replace(url=UNSET), self.settings)
        with self.assertRaises(TypeError):
            self.settings.replace(nonsense=1)

    def test_equality_ignores_where_values_came_from(self):
        self.assertEqual(load(workspace="ws"), load(environ={"GF_WORKSPACE": "ws"}))
