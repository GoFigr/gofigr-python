"""\
Copyright (c) 2026, Flagstaff Solutions, LLC
All rights reserved.

Settings: the one place where GoFigr's configuration is read and reconciled.

Every setting is looked up in the same order, most important first:

1. an argument given in code
2. an environment variable, GF_<NAME> (GF_API_KEY, GF_WORKSPACE, ...)
3. the Databricks secret manager, when running on Databricks
4. the config file that gfconfig writes (.gofigr, searched for from the current directory upwards, then
   in the home directory)
5. the built-in default

Nothing else in the package reads the environment or the config file. The client, the session and the
Jupyter extension are all handed a Settings object, which also remembers where each value came from.

"""
import dataclasses
import json
import os
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Optional

from gofigr.databricks import get_config as get_databricks_config

API_URL = "https://api.gofigr.io"
ENV_PREFIX = "GF_"
CONFIG_FILE_NAME = ".gofigr"


class _Unset:
    """Type of UNSET, the marker for "this argument was not given"."""
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self):
        return "UNSET"

    def __bool__(self):
        return False


#: Default of arguments that are settings. It is different from None: passing None says "no value, and do not
#: look one up", while leaving the argument out lets the environment and the config file supply it.
UNSET = _Unset()


class Source(str, Enum):
    """Where the value of a setting came from."""
    ARGUMENT = "argument"
    ENVIRONMENT = "environment"
    DATABRICKS = "Databricks secrets"
    CONFIG_FILE = "config file"
    DEFAULT = "default"


def find_config(current_dir=None, filename=CONFIG_FILE_NAME):
    """\
    Searches for the GoFigr configuration file starting in current_dir, then walking up the directory
    hierarchy. If one is not found, we then check the user's home directory.

    :param current_dir: start directory. Defaults to current directory.
    :param filename: filename to look for. Defaults to .gofigr.
    :return: path if found, or None

    """
    if current_dir is None:
        current_dir = os.getcwd()

    while True:
        file_path = os.path.join(current_dir, filename)
        if os.path.exists(file_path):
            return os.path.abspath(file_path)

        parent_dir = os.path.dirname(current_dir)
        if parent_dir == current_dir:  # reached the root
            break
        current_dir = parent_dir

    default_path = os.path.join(os.path.expanduser("~"), filename)
    return default_path if os.path.exists(default_path) else None


def _text(value):
    """Strings are trimmed and an empty one means no value. Anything else (a Workspace, FindByName...) is kept."""
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


def _boolean(value):
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "yes", "y", "1", "on"):
            return True
        if lowered in ("false", "no", "n", "0", "off"):
            return False
    raise ValueError(f"expected true or false, got {value!r}")


def _json_object(value):
    if isinstance(value, str):
        value = json.loads(value) if value.strip() else None
    if value is not None and not isinstance(value, dict):
        raise ValueError(f"expected a JSON object, got {value!r}")
    return value


# How each setting is read when it arrives as text (environment) or as stored JSON (config file, Databricks)
_PARSERS = {
    "auto_configure": _boolean,
    "auto_publish": _boolean,
    "auto_assign": _boolean,
    "save_pickle": _boolean,
    "show_watermark": _boolean,
    "default_metadata": _json_object,
}
_SECRET = ("password", "api_key")


def _read_json_file(path):
    with open(path, "r", encoding="utf-8") as f:
        try:
            contents = json.load(f)
        except Exception as e:
            raise RuntimeError(f"Error parsing configuration file {path}") from e
    if not isinstance(contents, dict):
        raise RuntimeError(f"Configuration file {path} must contain a JSON object")
    return contents


@dataclass(frozen=True)
class Settings:  # pylint: disable=too-many-instance-attributes
    """\
    GoFigr's configuration, resolved. Build one with Settings.load(); Settings() is the built-in defaults.

    """
    #: Credentials: either an API key, or a username and password
    username: Optional[str] = None
    password: Optional[str] = None
    api_key: Optional[str] = None
    #: API URL
    url: str = API_URL
    #: Default workspace: an API ID or a name
    workspace: Any = None
    #: Default analysis: an API ID or a name. "NotebookName" means the name of the running notebook.
    analysis: Any = None
    #: Jupyter: configure the extension as soon as it is loaded
    auto_configure: bool = True
    #: Jupyter: publish every figure without a call to publish()
    auto_publish: bool = True
    #: Let the server assign revisions to figures by image content
    auto_assign: bool = False
    #: Metadata saved with every revision
    default_metadata: Optional[dict] = None
    #: Jupyter: name and path of the notebook, if they should not be inferred
    notebook_name: Optional[str] = None
    notebook_path: Optional[str] = None
    #: Save a pickle of each figure next to its images
    save_pickle: bool = True
    #: Show the watermarked figure in place of the original
    show_watermark: bool = True

    #: Setting name -> Source. Settings not listed are defaults.
    sources: Mapping[str, Source] = field(default_factory=dict, compare=False, repr=False)
    #: The config file that was read, if any
    config_path: Optional[str] = field(default=None, compare=False, repr=False)

    @classmethod
    def names(cls):
        """Names of all settings."""
        return [f.name for f in dataclasses.fields(cls) if f.name not in ("sources", "config_path")]

    @classmethod
    def load(cls, config_path=UNSET, environ=None, databricks=UNSET, **arguments):
        """\
        Resolves every setting: arguments, then the environment, Databricks secrets, the config file and
        the defaults.

        :param config_path: config file to read. Defaults to the one find_config() finds; None reads no file.
        :param environ: environment to read. Defaults to os.environ.
        :param databricks: settings from the Databricks secret manager, as a dictionary. Defaults to looking
               them up, which finds nothing outside Databricks.
        :param arguments: settings given in code. One that is UNSET is treated as not given; one that is None
               is taken as given, so it stops the lookup: api_key=None means "no API key", whatever the
               environment and the config file say.
        :return: Settings

        """
        unknown = sorted(set(arguments) - set(cls.names()))
        if unknown:
            raise TypeError(f"Unknown setting(s): {', '.join(unknown)}")

        if config_path is UNSET:
            config_path = find_config()
        if environ is None:
            environ = os.environ
        if databricks is UNSET:
            databricks = get_databricks_config()

        stored = [(Source.DATABRICKS, databricks or {}),
                  (Source.CONFIG_FILE, _read_json_file(config_path) if config_path else {})]

        values, sources = {}, {}
        for name in cls.names():
            found = cls._lookup(name, arguments, environ, stored)
            if found is not None:
                sources[name], values[name] = found

        return cls(**values, sources=sources, config_path=config_path)

    @staticmethod
    def _lookup(name, arguments, environ, stored):
        """Returns (source, value) from the first place that has the setting, or None for the default."""
        parse = _PARSERS.get(name, _text)

        def parsed(source, raw):
            try:
                return source, parse(raw)
            except ValueError as e:
                where = f"{ENV_PREFIX}{name.upper()}" if source is Source.ENVIRONMENT else f"{name} ({source.value})"
                raise ValueError(f"Invalid GoFigr setting {where}: {e}") from e

        if arguments.get(name, UNSET) is not UNSET:
            return parsed(Source.ARGUMENT, arguments[name])

        from_env = environ.get(f"{ENV_PREFIX}{name.upper()}")
        if from_env is not None and from_env.strip() != "":
            return parsed(Source.ENVIRONMENT, from_env)

        for source, values in stored:
            if values.get(name) is not None:
                return parsed(source, values[name])
        return None

    def replace(self, **arguments):
        """\
        Returns a copy in which the given settings are overridden, as arguments. UNSET ones are left alone.

        """
        given = {name: value for name, value in arguments.items() if value is not UNSET}
        unknown = sorted(set(given) - set(self.names()))
        if unknown:
            raise TypeError(f"Unknown setting(s): {', '.join(unknown)}")
        if not given:
            return self

        parsed = {name: _PARSERS.get(name, _text)(value) for name, value in given.items()}
        sources = {**self.sources, **{name: Source.ARGUMENT for name in given}}
        return dataclasses.replace(self, **parsed, sources=sources)

    def source_of(self, name):
        """Where the value of a setting came from, as a Source."""
        if name not in self.names():
            raise KeyError(name)
        return self.sources.get(name, Source.DEFAULT)

    def is_explicit(self, name):
        """True if the setting was given as an argument, as opposed to looked up or defaulted."""
        return self.source_of(name) is Source.ARGUMENT

    def where(self, name):
        """Where the value of a setting came from, in words: 'environment (GF_WORKSPACE)', 'default'..."""
        source = self.source_of(name)
        if source is Source.ENVIRONMENT:
            return f"environment ({ENV_PREFIX}{name.upper()})"
        if source is Source.CONFIG_FILE:
            return f"config file ({self.config_path})"
        return source.value

    def describe(self):
        """\
        Lists every setting with its value and where it came from, for answering "why is it publishing
        there?". Secrets are masked.

        :return: list of (name, value, where) tuples

        """
        return [(name, "********" if name in _SECRET and getattr(self, name) else getattr(self, name),
                 self.where(name)) for name in self.names()]

    def __str__(self):
        return "\n".join(f"{name} = {value!r}  [{where}]" for name, value, where in self.describe())
