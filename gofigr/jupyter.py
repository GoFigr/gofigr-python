"""\
Copyright (c) 2022, Flagstaff Solutions, LLC
All rights reserved.

"""
# pylint: disable=cyclic-import, no-member, global-statement, protected-access
# pylint: disable=too-many-locals, ungrouped-imports

import io
import logging
import os
import pickle
import sys
import traceback
from functools import wraps
from pathlib import Path
from uuid import UUID

from gofigr.compat import get_ipython

import gofigr
from gofigr import GoFigr
from gofigr.resolver import NOTEBOOK_NAME, NOTEBOOK_PATH
from gofigr.publisher import Publisher, DEFAULT_ANNOTATORS, DEFAULT_BACKENDS, _mark_as_published, is_published, \
    is_suppressed, _has_tight_bbox_artifacts
import gofigr.cleanroom
import gofigr.reproducible
from gofigr.profile import MeasureExecution
from gofigr.resolver import NotebookResolver
from gofigr.trap import GfDisplayPublisher, SuppressDisplayTrap
from gofigr.settings import UNSET, Settings
from gofigr.models import blake3
from gofigr.widget import AssetWidget, DetailedWidget, StartupWidget


logger = logging.getLogger(__name__)


EXTENSION_NAME = "_GF_EXTENSION"

# pylint: disable=too-many-instance-attributes
class _GoFigrExtension:
    """\
    Implements the main Jupyter extension functionality. You will not want to instantiate this class directly.
    Instead, please call get_extension().
    """
    def __init__(self, ip,
                 auto_publish=False,
                 notebook_metadata=None,
                 configured=False,
                 asset_log=None):
        """\

        :param ip: iPython shell instance
        :param auto_publish: whether to auto-publish figures
        :param notebook_metadata: information about the running notebook, as a key-value dictionary

        """
        self.shell = ip
        self.auto_publish = auto_publish
        self.cell = None
        self.configured = configured
        self.resolver = NotebookResolver(ip, enable_proxy=True)

        if notebook_metadata is not None:
            self.resolver.metadata = notebook_metadata
        else:
            self.resolver.try_resolve_immediate()

        self.session = None  # active Session: client, workspace, analysis and asset log
        self.gf = None  # the same Session under its older name; it stands in for the client
        self.publisher = None  # current Publisher instance
        self.asset_log = asset_log if asset_log is not None else {}
        self.startup_widget_shown = False

        self.deferred_revisions = []
        # Figures whose auto-publish was deferred to post_run_cell because
        # they were caught mid-render (see Publisher.auto_publish_hook)
        self.deferred_publishes = []

    @property
    def notebook_metadata(self):
        """Returns resolved notebook metadata from the resolver."""
        return self.resolver.metadata

    @notebook_metadata.setter
    def notebook_metadata(self, value):
        """Sets notebook metadata on the resolver."""
        self.resolver.metadata = value

    @property
    def resolution(self):
        """Returns the resolution log from the resolver."""
        return self.resolver.resolution

    @property
    def is_ready(self):
        """True if the extension has been configured and ready for use."""
        return self.configured and self.resolver.is_resolved

    def resolve_analysis(self):
        """Gets the current analysis"""
        if self.publisher is None:
            return None

        if gofigr.is_notebook_name(self.publisher.analysis):
            meta = self.resolver.metadata

            if meta is not None:
                notebook_name = Path(meta[NOTEBOOK_NAME]).stem
                self.publisher.analysis = self.publisher.workspace.get_analysis(
                    name=notebook_name, create=True)
                self.publisher.analysis.fetch()

                if self.session._sync is not None:
                    self.session._sync.process_deferred_syncs()

        return self.publisher.analysis

    def display_trap(self, data, suppress_display):
        """\
         Called whenever *any* code inside the Jupyter session calls display().
        :param data: dictionary of MIME types
        :param suppress_display: callable with no arguments. Call to prevent the originating figure from being shown.
        :return: None

        """
        if self.publisher is None:
            logger.warning("No publisher configured. Did you call gofigr.configure()?")
            return

        if self.auto_publish:
            self.publisher.auto_publish_hook(self, data, suppress_display)

    def add_deferred_publish(self, fig, backend):
        """Queue a figure for publishing in the post_run_cell hook — used
        when auto-publish catches a figure mid-render (inline tight-bbox /
        retina savefig in flight), where a faithful export is impossible."""
        self.deferred_publishes.append((fig, backend))

    def process_deferred_publishes(self):
        """Publish figures whose auto-publish was deferred to post-cell,
        when matplotlib has restored their render state."""
        while self.publisher is not None and len(self.deferred_publishes) > 0:
            fig, backend = self.deferred_publishes.pop(0)
            try:
                if not is_published(fig):
                    self.publisher.publish(fig=fig, backend=backend)
            except Exception:  # pylint: disable=broad-exception-caught
                logger.exception("Deferred publish failed")

    def add_to_deferred(self, rev):
        """\
        Adds a revision to a list of deferred revisions. Such revisions will be annotated in the post_run_cell
        hook, and re-saved.

        This functionality exists because it's possible to load the GoFigr extension and publish figures in the same
        cell, in which case GoFigr will not receive the pre_run_cell hook and will not have access to cell information
        when the figure is published. This functionality allows us to obtain the cell information after it's run
        (in the post_run_cell hook), re-run annotators, and update the figure with full annotations.

        :param rev: revision to defer
        :return: None
        """
        if rev not in self.deferred_revisions:
            self.deferred_revisions.append(rev)

    def check_config(self):
        """Ensures the plugin has been configured for use"""
        if not self.configured:
            raise RuntimeError("GoFigr not configured. Please call configure() first.")

    def pre_run_cell(self, info):
        """\
        Default pre-run cell hook.

        :param info: Cell object
        :return:None

        """
        self.cell = info

    def _acquire_metadata(self, result):
        """Try all available mechanisms to acquire notebook metadata.

        Attempts synchronous resolution first (VSCode, Databricks, JPY_SESSION_NAME),
        then falls back to the JS proxy mechanism.
        """
        self.resolver.try_resolve_immediate()

        if not self.resolver.is_resolved and self.configured:
            self.resolver.try_resolve_proxy(self.gf, result)

    def post_run_cell(self, result):
        """Post run cell hook.

        :param result: ExecutionResult
        :return: None

        """
        self.cell = result.info

        if not self.resolver.is_resolved:
            self._acquire_metadata(result)

        self.resolve_analysis()
        if self.is_ready and not self.startup_widget_shown:
            StartupWidget(get_extension()).show()

        # Publish figures caught mid-render during the cell (self.cell is
        # still set here, so they get full annotations)
        self.process_deferred_publishes()

        while self.publisher is not None and len(self.deferred_revisions) > 0:
            rev = self.deferred_revisions.pop(0)
            rev = self.publisher.annotate(rev)
            rev.save(silent=True)

        self.cell = None

    def _register_handler(self, event_name, handler):
        """Inserts a handler at the beginning of the list while avoiding double-insertions"""
        handlers = [handler]
        for hnd in self.shell.events.callbacks[event_name]:
            self.shell.events.unregister(event_name, hnd)
            if hnd != handler:  # in case it's already registered, skip it
                handlers.append(hnd)

        for hnd in handlers:
            self.shell.events.register(event_name, hnd)

    def unregister(self):
        """\
        Unregisters all hooks, effectively disabling the plugin.

        """
        try:
            self.shell.events.unregister('pre_run_cell', self.pre_run_cell)
        except ValueError:
            pass

        try:
            self.shell.events.unregister('post_run_cell', self.post_run_cell)
        except ValueError:
            pass

    def register_hooks(self):
        """\
        Register all hooks with Jupyter.

        :return: None
        """
        self._register_handler('pre_run_cell', self.pre_run_cell)
        self._register_handler('post_run_cell', self.post_run_cell)

        native_display_publisher = self.shell.display_pub
        if isinstance(native_display_publisher, GfDisplayPublisher):
            native_display_publisher.display_trap = self.display_trap
        else:
            self.shell.display_pub = GfDisplayPublisher(native_display_publisher, display_trap=self.display_trap)


def require_configured(func):
    """\
    Decorator which throws an exception if configure() has not been called yet.

    :param func:
    :return:
    """
    @wraps(func)
    def wrapper(*args, **kwargs):
        ext = _get_extension_nocheck()
        if ext is None:
            raise RuntimeError("Please load the extension: %load_ext gofigr")

        ext.check_config()
        return func(*args, **kwargs)

    return wrapper


@require_configured
def get_extension():
    """Returns the GoFigr Jupyter extension instance"""
    return get_ipython().user_ns.get(EXTENSION_NAME)


def _get_extension_nocheck():
    """Returns the GoFigr Jupyter extension instance"""
    return get_ipython().user_ns.get(EXTENSION_NAME)



def _should_auto_configure():
    """Check if auto-configure is enabled via env var, config file, or Databricks secrets."""
    return Settings.load().auto_configure


def _load_ipython_extension(ip):
    """\
    Loads the Jupyter extension. Aliased to "load_ipython_extension" (no leading underscore) in the main init.py file.

    :param ip: IPython shell
    :return: None

    """
    ext = _get_extension_nocheck()
    if ext is not None:
        ext.unregister()

    ext = _GoFigrExtension(ip)
    ip.user_ns[EXTENSION_NAME] = ext
    ext.register_hooks()

    if _should_auto_configure():
        try:
            configure(_show_widget=False)
        except Exception as e:  # pylint: disable=broad-exception-caught
            if "auth" in str(e).lower() and "failed" in str(e).lower():
                print("GoFigr authentication failed. Please manually call configure(api_key=<YOUR API KEY>).",
                      file=sys.stderr)
            else:
                print(traceback.format_exc(), file=sys.stderr)
                print(f"Could not automatically configure GoFigr. Please call configure() manually. Error: {e}",
                      file=sys.stderr)

    ip.user_ns["configure"] = configure
    ip.user_ns["get_extension"] = get_extension
    ip.user_ns["publish"] = publish

    # These have to use the fully qualified reference or isinstance won't work correctly
    # after the extension is re-loaded. That's because gofigr.FindByName and gofigr.jupyter.FindByName (imported scope)
    # will contain different instantiations of the type.
    ip.user_ns["FindByName"] = gofigr.FindByName
    ip.user_ns["ApiId"] = gofigr.ApiId
    ip.user_ns["NotebookName"] = gofigr.NotebookName

    # Clean Room: inject the reproducible decorator and all parameter widget classes
    ip.user_ns["reproducible"] = gofigr.reproducible.reproducible
    ip.user_ns["SliderParam"] = gofigr.cleanroom.SliderParam
    ip.user_ns["DropdownParam"] = gofigr.cleanroom.DropdownParam
    ip.user_ns["CheckboxParam"] = gofigr.cleanroom.CheckboxParam
    ip.user_ns["TextParam"] = gofigr.cleanroom.TextParam
    ip.user_ns["StaticParam"] = gofigr.cleanroom.StaticParam


def parse_uuid(val):
    """\
    Attempts to parse a UUID, returning None if input is not a valid UUID.

    :param val: value to parse
    :return: UUID (as a string) or None

    """
    try:
        return str(UUID(val))
    except ValueError:
        return None


class JupyterPublisher(Publisher):
    """\
    Adds Jupyter-specific functionality to GoFigr's base Publisher class.

    """
    def __init__(self, *args, clear=True, **kwargs):
        super().__init__(*args, clear=clear, **kwargs)

    def auto_publish_hook(self, extension, data, suppress_display=None):
        """\
        Hook for automatically publishing figures without an explicit call to publish().

        :param extension: GoFigrExtension instance
        :param data: data being published. This will usually be a dictionary of mime formats.
        :param suppress_display: if used in an auto-publish hook, this will contain a callable which will
               suppress the display of this figure using the native IPython backend.

        :return: None
        """
        for backend in self.backends:
            compatible_figures = list(backend.find_figures(extension.shell, data))
            for fig in compatible_figures:
                if is_published(fig) or is_suppressed(fig):
                    continue
                if _has_tight_bbox_artifacts(fig):
                    # We were invoked from inside the inline renderer's own
                    # savefig (tight bbox, and retina's transiently doubled
                    # dpi): the figure cannot be exported faithfully right
                    # now. Suppress the native display and publish after the
                    # cell completes, when matplotlib has restored the
                    # figure — post_run_cell picks these up.
                    if suppress_display is not None:
                        suppress_display()
                    extension.add_deferred_publish(fig, backend)
                else:
                    self.publish(fig=fig, backend=backend, suppress_display=suppress_display)

            if len(compatible_figures) > 0:
                break

    def publish(self, *args, **kwargs):
        with SuppressDisplayTrap():
            ext = get_extension()

            if ext.cell is None:
                revision = super().publish(*args, annotators=self._non_ipython_annotators, **kwargs)
                ext.add_to_deferred(revision)
            else:
                revision = super().publish(*args, **kwargs)
            return revision


# pylint: disable=too-many-arguments, too-many-locals
def configure(username=UNSET,
              password=UNSET,
              api_key=UNSET,
              workspace=UNSET,
              analysis=UNSET,
              url=UNSET,
              default_metadata=UNSET, auto_publish=UNSET,
              watermark=None, annotators=DEFAULT_ANNOTATORS,
              notebook_name=UNSET, notebook_path=UNSET,
              backends=DEFAULT_BACKENDS,
              widget_class=DetailedWidget,
              save_pickle=UNSET,
              show_watermark=UNSET,
              auto_assign=UNSET,
              _show_widget=True):
    """\
    Configures the Jupyter plugin for use.

    Arguments whose default is UNSET are settings: left out, they are read from the environment (GF_<NAME>)
    and the config file, then fall back to the defaults documented below (see gofigr.Settings). Passing
    None for one stops that lookup.

    :param username: GoFigr username (if used instead of API key)
    :param password: GoFigr password (if used instead of API key)
    :param api_key: API Key (if used instead of username and password)
    :param url: API URL
    :param workspace: one of: API ID (string), ApiId instance, or FindByName instance
    :param analysis: one of: API ID (string), ApiId instance, FindByName, or NotebookName instance
    :param default_metadata: dictionary of default metadata values to save for each revision
    :param auto_publish: if True, all figures will be published automatically without needing to call publish()
    :param watermark: custom watermark instance (e.g. DefaultWatermark with custom arguments)
    :param annotators: list of annotators to use. Default: DEFAULT_ANNOTATORS
    :param notebook_name: name of the notebook (if you don't want it to be inferred automatically)
    :param notebook_path: path to the notebook (if you don't want it to be inferred automatically)
    :param backends: backends to use (e.g. MatplotlibBackend, PlotlyBackend)
    :param widget_class: Widget type to show, e.g. DetailedWidget or CompactWidget. It will appear below the
        published figure
    :param save_pickle: if True, will save the figure in pickle format in addition to any of the image formats
    :param show_watermark: True to show watermarked figures instead of original.
        False to always display the unmodified figure. Default True.
    :param auto_assign: if True, the server will use AI to automatically assign revisions to the
        correct figure based on image content. Default False.
    :return: None

    """
    extension = _get_extension_nocheck()
    if extension is None:
        raise RuntimeError("Please load the extension: %load_ext gofigr")

    # Clear stale state so that if configure() fails, the extension doesn't
    # appear ready (e.g. from a previous auto-configure that succeeded).
    extension.configured = False
    extension.session = None
    extension.gf = None
    extension.publisher = None
    extension.startup_widget_shown = False

    settings = Settings.load(username=username, password=password, api_key=api_key, url=url,
                             workspace=workspace, analysis=analysis, default_metadata=default_metadata,
                             auto_publish=auto_publish, auto_assign=auto_assign,
                             notebook_name=notebook_name, notebook_path=notebook_path,
                             save_pickle=save_pickle, show_watermark=show_watermark)
    notebook_name, notebook_path = settings.notebook_name, settings.notebook_path

    with MeasureExecution("Login"):
        gf = GoFigr(settings=settings)

    default_metadata = dict(settings.default_metadata or {})

    if notebook_path is not None:
        default_metadata[NOTEBOOK_PATH] = notebook_path

    if notebook_name is not None:
        default_metadata[NOTEBOOK_NAME] = notebook_name

    if notebook_name is not None or notebook_path is not None:
        extension.resolver.metadata = {
            NOTEBOOK_PATH: notebook_path or notebook_name,
            NOTEBOOK_NAME: notebook_name or os.path.basename(notebook_path),
        }
        extension.resolver.resolution.record(
            method="configure_init", success=True,
            detail="manual notebook_name/notebook_path")

    # In a notebook the analysis defaults to the notebook's own name
    session = gofigr.Session(gf, settings=settings, asset_log=extension.asset_log,
                             analysis=settings.analysis if settings.analysis is not None else gofigr.NotebookName())
    publisher = JupyterPublisher(session=session,
                                 default_metadata=default_metadata,
                                 watermark=watermark,
                                 annotators=[make_annotator() for make_annotator in annotators],
                                 backends=backends,
                                 widget_class=widget_class,
                                 save_pickle=settings.save_pickle,
                                 show_watermark=settings.show_watermark,
                                 auto_assign=settings.auto_assign)
    extension.session = session
    extension.gf = session
    extension.publisher = publisher
    extension.auto_publish = settings.auto_publish
    extension.resolver._loader_shown = False
    extension.configured = True

    extension.resolve_analysis()

    # A Session answers to everything the client does, plus open(), the read_* readers and sync
    extension.shell.user_ns["gf"] = session

    if _show_widget and extension.is_ready:
        StartupWidget(extension).show()


def _base_publish(ext, fig=None, backend=None, **kwargs):
    """
    Publishes a figure using the provided extension and backend. If neither a figure
    nor a backend is supplied, it publishes default figures across all available
    backends supported by the extension. The function handles publication based on
    the provided or determined inputs.

    :param ext: The extension object containing the publisher to handle the publishing process.
    :param fig: Optional; The figure object to be published. If None, the method attempts
        to use default figures from the available backends.
    :param backend: Optional; The backend to be used for publishing. If None, the method
        attempts to publish using all backends available within the extension's publisher.
    :param kwargs: Additional keyword arguments to customize the publishing process.
    :return: None if no figure is provided or publish process fails; otherwise returns
        the result of the publish process as managed by the extension's publisher.

    """
    if fig is None and backend is None:
        # If no figure and no backend supplied, publish default figures across all available backends
        for available_backend in ext.publisher.backends:
            fig = available_backend.get_default_figure(silent=True)
            if fig is not None:
                return ext.publisher.publish(fig=fig, backend=available_backend, **kwargs)

        return None
    else:
        return ext.publisher.publish(fig=fig, backend=backend, **kwargs)


@require_configured
def publish(fig=None, backend=None, **kwargs):
    """\
    Publishes a figure. See :func:`gofigr.jupyter.Publisher.publish` for a list of arguments. If figure and backend
    are both None, will publish default figures across all available backends.

    :param fig: figure to publish
    :param backend: backend to use
    :param kwargs:
    :return:

    """
    return _base_publish(ext=get_extension(), fig=fig, backend=backend, **kwargs)



@require_configured
def get_gofigr():
    """Gets the active Session, which can be used as a GoFigr client."""
    return get_extension().gf


@require_configured
def load_pickled_figure(api_id):
    """\
    Unpickles a GoFigr revision and returns it as a backend-specific Python object, e.g. a plt.Figure if
    the figure was generated with matplotlib. Throws a RuntimeException if the figure is not found or does
    not have pickle data.

    :param api_id: API ID of the revision
    :return: backend-dependent figure object, e.g. plt.Figure().

    """
    gf = get_gofigr()
    rev = gf.Revision(api_id=api_id).fetch(fetch_data=False)
    for data in rev.image_data:
        if data.format == "pickle":
            data.fetch()

            fig = pickle.load(io.BytesIO(data.data))
            return _mark_as_published(fig)

    raise RuntimeError("This revision doesn't have pickle data.")


def _blake3_of_file(path):
    """blake3 hex digest of a file, or None if blake3 is unavailable."""
    if blake3 is None:
        return None
    hasher = blake3(max_threads=blake3.AUTO)  # pylint: disable=not-callable
    hasher.update_mmap(path)
    return hasher.hexdigest()


@require_configured
def use_asset(revision, path=None, directory="data", quiet=False):
    """\
    Materializes a GoFigr asset revision as a local file and registers it as an input of every figure
    published afterwards -- the asset-first counterpart of gf.sync(path). Nothing is re-hashed or
    re-uploaded: the revision is already known, so the provenance link is exact.

    The file is written under `directory` (default ./data) with the name it was uploaded with, or at
    `path` if given. A file already there with the revision's blake3 digest is reused without
    downloading; a file with different contents is overwritten. The digest of what was written is
    verified against the server's.

    :param revision: AssetRevision instance or API ID
    :param path: where to write the file (default: <directory>/<original file name>)
    :param directory: directory for the default path (created if missing)
    :param quiet: suppress the Jupyter widget
    :return: path to the local file (str)

    """
    gf = get_gofigr()
    if isinstance(revision, gf.AssetRevision):
        rev = revision
        if not rev.data:
            rev.fetch(fetch_data=False)
    else:
        rev = gf.AssetRevision(api_id=revision).fetch(fetch_data=False)
    if not rev.data:
        raise RuntimeError(f"Asset revision {rev.api_id} has no file data.")
    if not rev.asset.name:
        rev.asset.fetch()
    datum = rev.data[0]
    file_name = datum.name or rev.asset.name or f"asset-{rev.api_id}"
    target = path or os.path.join(directory, file_name)
    target_dir = os.path.dirname(target)
    if target_dir:
        os.makedirs(target_dir, exist_ok=True)

    expected = datum.hash
    if os.path.exists(target) and expected and _blake3_of_file(target) == expected:
        logging.info(f"Using cached {target} for asset revision {rev.api_id}")
    else:
        if datum.is_shallow:
            datum.fetch()
        datum.write(target)
        actual = _blake3_of_file(target)
        if expected and actual and actual != expected:
            os.remove(target)
            raise RuntimeError(f"Downloaded data for asset revision {rev.api_id} did not match its "
                               f"digest ({actual} != {expected}).")

    gf.sync.register(rev)
    logging.info(f"Asset in use: {rev.app_url}")
    if not quiet:
        AssetWidget(rev).show()
    return target


@require_configured
def download_file(api_id, file_name, path):
    """\
    Downloads a file and saves it.

    :param api_id: API ID of the revision containing the file
    :param file_name: name of the file to download
    :param path: where to save the file (either existing directory or full path with the file name)
    :return: number of bytes written

    """
    if os.path.exists(path) and os.path.isdir(path):
        path = os.path.join(path, file_name)

    gf = get_gofigr()
    rev = gf.Revision(api_id=api_id).fetch(fetch_data=False)
    for data in rev.file_data:
        if data.name == file_name:
            data.fetch()
            data.write(path)
            return len(data.data)

    raise RuntimeError(f"Could not find file \"{file_name}\" in revision {api_id}.")


@require_configured
def download_all(api_id, path):
    """\
    Downloads all files attached to a revision

    :param api_id: API ID of the revision containing the files
    :param path: directory where to save the files
    :return: number of bytes written

    """
    if not os.path.exists(path) or not os.path.isdir(path):
        raise RuntimeError(f"{path} does not exist or is not a directory")

    gf = get_gofigr()
    rev = gf.Revision(api_id=api_id).fetch(fetch_data=False)
    num_bytes = 0
    for data in rev.file_data:
        data.fetch()
        data.write(os.path.join(path, data.name))
        num_bytes += len(data.data)

    return num_bytes
