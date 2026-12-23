"""\
Copyright (c) 2023-2025, Flagstaff Solutions, LLC
All rights reserved.

"""
# pylint: disable=protected-access, ungrouped-imports

import io
from base64 import b64encode
import itertools
import json
import os
import pickle
import platform
import sys
import warnings
from contextlib import contextmanager
from uuid import uuid4

import PIL

from gofigr.compat import get_ipython, ipython_display as display, ipython_update_display, \
    PY3DMOL_AVAILABLE, PLOTNINE_AVAILABLE

import gofigr
from gofigr import MeasureExecution, is_notebook_name, is_session
from gofigr.annotators import CellIdAnnotator, SystemAnnotator, CellCodeAnnotator, \
    PipFreezeAnnotator, NotebookMetadataAnnotator, EnvironmentAnnotator, BackendAnnotator, HistoryAnnotator, \
    GitAnnotator, Annotator, ScriptAnnotator, IPythonAnnotator
from gofigr.backends import get_backend, GoFigrBackend
from gofigr.backends.matplotlib import MatplotlibBackend
from gofigr.backends.plotly import PlotlyBackend
from gofigr.cleanroom import serialize_params
from gofigr.mime import GOFIGR_FIGURE_MIME, build_figure_payload
from gofigr.models import CodeLanguage
from gofigr.reproducible import _reproducible_context
from gofigr.short_id import make_short_id
from gofigr.watermarks import DefaultWatermark
from gofigr.widget import DetailedWidget

if PY3DMOL_AVAILABLE:
    from gofigr.backends.py3dmol import Py3DmolBackend

if PLOTNINE_AVAILABLE:
    from gofigr.backends.plotnine import PlotnineBackend

DEFAULT_ANNOTATORS = (NotebookMetadataAnnotator, EnvironmentAnnotator, CellIdAnnotator, CellCodeAnnotator,
                      SystemAnnotator, PipFreezeAnnotator, BackendAnnotator, HistoryAnnotator,
                      GitAnnotator, ScriptAnnotator)
DEFAULT_BACKENDS = (MatplotlibBackend, PlotlyBackend)
if PY3DMOL_AVAILABLE:
    DEFAULT_BACKENDS = DEFAULT_BACKENDS + (Py3DmolBackend,)  # pylint: disable=possibly-used-before-assignment

if PLOTNINE_AVAILABLE:
    DEFAULT_BACKENDS = (PlotnineBackend,) + DEFAULT_BACKENDS  # pylint: disable=possibly-used-before-assignment


def _mark_as_published(fig):
    """Marks the figure as published so that it won't be re-published again."""
    fig._gf_is_published = True
    return fig


def suppress(fig):
    """Suppresses the figure from being auto-published. You can still publish it by calling publish()."""
    fig._gf_is_suppressed = True
    return fig


def is_suppressed(fig):
    """Determines if the figure is suppressed from publication"""
    return getattr(fig, "_gf_is_suppressed", False)


def is_published(fig):
    """Returns True iff the figure has already been published"""
    return getattr(fig, "_gf_is_published", False)


def infer_figure_and_backend(fig, backend, enabled_backends):
    """\
    Given a figure and a backend where one of the values could be null, returns a complete set
    of a figure to publish and a matching backend.

    :param fig: figure to publish. None to publish the default for the backend
    :param backend: backend to use. If None, will infer from figure
    :param enabled_backends: list of enabled backends to use when inferring the backend
    :return: tuple of figure and backend
    """
    if fig is None and backend is None:
        raise ValueError("You did not specify a figure to publish.")
    elif fig is not None and backend is not None:
        return fig, backend
    elif fig is None and backend is not None:
        fig = backend.get_default_figure()

        if fig is None:
            raise ValueError("You did not specify a figure to publish, and the backend does not have "
                             "a default.")
    else:
        backend = get_backend(fig, enabled_backends)

    return fig, backend


# pylint: disable=too-many-instance-attributes
def _is_tight_bbox_artifact(func):
    """True if func is one of the local lambdas matplotlib's
    _tight_bbox.adjust_bbox temporarily installs during
    savefig(bbox_inches='tight')."""
    return callable(func) and \
        getattr(func, '__qualname__', '').startswith('adjust_bbox')


def _has_tight_bbox_artifacts(fig):
    """True if the figure is currently mid-render inside a tight-bbox
    savefig — e.g. we were invoked from within IPython's inline display
    pipeline, which renders with bbox_inches='tight' (and, for retina,
    a transiently doubled dpi)."""
    for ax in (getattr(fig, 'axes', None) or []):
        if _is_tight_bbox_artifact(getattr(ax, '__dict__', {}).get('apply_aspect')):
            return True
        if hasattr(ax, 'get_axes_locator') and _is_tight_bbox_artifact(ax.get_axes_locator()):
            return True
    return False




@contextmanager
def _tight_bbox_artifacts_removed(fig):
    """Temporarily strip the per-axes patches (axes locators and apply_aspect
    overrides) left by matplotlib's adjust_bbox, restoring them exactly as
    found on exit. They are unpicklable local lambdas; removing them for the
    duration of a pickle is safe because they only exist to serve an
    in-flight tight-bbox render, which we put back untouched."""
    removed_aspects = []   # (ax, override)
    removed_locators = []  # (ax, locator)
    for ax in (getattr(fig, 'axes', None) or []):
        aspect_override = getattr(ax, '__dict__', {}).get('apply_aspect')
        if _is_tight_bbox_artifact(aspect_override):
            removed_aspects.append((ax, ax.__dict__.pop('apply_aspect')))
        locator = ax.get_axes_locator() if hasattr(ax, 'get_axes_locator') else None
        if _is_tight_bbox_artifact(locator):
            removed_locators.append((ax, locator))
            ax.set_axes_locator(None)
    try:
        yield
    finally:
        for ax, locator in removed_locators:
            ax.set_axes_locator(locator)
        for ax, aspect_override in removed_aspects:
            ax.apply_aspect = aspect_override


class Publisher:
    """\
    Publishes revisions to the GoFigr server.
    """
    # pylint: disable=too-many-arguments, too-many-instance-attributes, too-many-locals
    def __init__(self,
                 gf=None,
                 workspace=None,
                 analysis=None,
                 annotators=None,
                 backends=None,
                 watermark=None,
                 show_watermark=True,
                 image_formats=("png", "eps", "svg"),
                 interactive=True,
                 default_metadata=None,
                 clear=False,
                 save_pickle=True,
                 widget_class=DetailedWidget,
                 auto_assign=False,
                 session=None):
        """

        :param gf: GoFigr client or Session. Not needed when session is given.
        :param workspace: workspace to publish to, if not the session's. See Session for the accepted forms.
        :param analysis: analysis to publish to, if not the session's. See Session for the accepted forms.
        :param session: Session to publish through. The publisher takes its client, workspace, analysis and
               asset log from it. If omitted, one is made from gf, workspace and analysis; with no gf either,
               the active session (see gofigr.get_session) supplies the client and the asset log.
        :param annotators: revision annotators
        :param backends: figure backends, e.g. MatplotlibBackend
        :param watermark: watermark generator, e.g. QRWatermark()
        :param show_watermark: True to show watermarked figures instead of original.
               False to always display the unmodified figure. Default True.
        :param image_formats: image formats to save by default
        :param interactive: whether to publish figure HTML if available
        :param clear: whether to close the original figures after publication
        :param save_pickle: if True, will save the figure in pickle format in addition to any of the image formats
        :param widget_class: Widget type to show, e.g. DetailedWidget or CompactWidget. It will appear below the
               published figure
        :param auto_assign: if True, the server will use AI to automatically assign revisions
               to the correct figure based on image content. Default False.

        """
        self.session = self._make_session(session if session is not None else gf, workspace, analysis)
        self.gf = self.session.gf
        if self.session._publisher is None:  # pylint: disable=protected-access
            self.session.publisher = self  # session.publish() then goes through this publisher
        self.watermark = watermark or DefaultWatermark()
        self.show_watermark = show_watermark
        self.annotators = [_make_annotator(ann) for ann in (annotators or DEFAULT_ANNOTATORS)]
        self.backends = [_make_backend(bck) for bck in (backends or DEFAULT_BACKENDS)]
        self.image_formats = image_formats
        self.interactive = interactive
        self.clear = clear
        self.default_metadata = default_metadata
        self.save_pickle = save_pickle
        self.widget_class = widget_class
        self.auto_assign = auto_assign

        # Reserve a short ID prefix for compact QR codes
        self._short_id_prefix = None
        self._short_id_counter = itertools.count()
        try:
            self._short_id_prefix = self.gf.reserve_short_id_prefix()
        except Exception:  # pylint: disable=broad-exception-caught
            pass  # Server may not support short IDs yet; fall back to UUIDs

        # Check if AI is enabled on the server when auto_assign is requested
        if self.auto_assign:
            ai_enabled = self.gf.server_info().get('ai_enabled')
            if ai_enabled is False:
                warnings.warn(
                    "auto_assign=True but AI is disabled on the server. "
                    "We will use figure titles instead.",
                    stacklevel=2,
                )
                self.auto_assign = False

    @staticmethod
    def _make_session(source, workspace, analysis):
        """Turns the constructor's arguments into the one Session the publisher works through."""
        if source is None:
            source = gofigr.get_session()  # share the active session's client and asset log, if there is one

        if is_session(source):
            if workspace is None and analysis is None:
                return source
            return source.at(workspace=workspace, analysis=analysis)

        # Only what was given is passed on, so that Session can fill in the rest from the configuration
        given = {name: value for name, value in (("workspace", workspace), ("analysis", analysis))
                 if value is not None}
        return gofigr.Session(gf=source, **given)  # looked up now: the class changes on %reload_ext

    @property
    def workspace(self):
        """The session's workspace."""
        return self.session.workspace

    @property
    def analysis(self):
        """The session's analysis. Assigning it re-points the whole session, asset sync included."""
        return self.session.analysis

    @analysis.setter
    def analysis(self, value):
        self.session.analysis = value

    def _next_short_id(self):
        """Generate the next short ID using the reserved prefix, or None if unavailable."""
        if self._short_id_prefix is None:
            return None
        return make_short_id(self._short_id_prefix, next(self._short_id_counter))

    def _check_analysis(self):
        if self.analysis is None:
            print("You did not specify an analysis to publish under. Please call "
                  "configure(...) and specify one. See "
                  "https://gofigr.io/docs/gofigr-python/latest/gofigr.html#gofigr.jupyter.configure.",
                  file=sys.stderr)
            return None
        elif is_notebook_name(self.analysis):
            print("Your analysis is set to the name of this notebook, but the name could "
                  "not be inferred. Please call "
                  "configure(...) and specify the analysis manually. See "
                  "https://gofigr.io/docs/gofigr-python/latest/gofigr.html#gofigr.jupyter.configure.",
                  file=sys.stderr)
            return None
        else:
            return self.analysis

    def _resolve_target(self, fig, target, backend):
        analysis = self._check_analysis()
        if analysis is None:
            return None

        if target is None:
            # Try to get the figure's title
            fig_name = backend.get_title(fig)
            if fig_name is None:
                print("Your figure doesn't have a title and will be published as 'Anonymous Figure'. "
                      "To avoid this warning, set a figure title or manually call publish() with a target figure. "
                      "See https://gofigr.io/docs/gofigr-python/latest/start.html#publishing-your-first-figure for "
                      "an example.", file=sys.stderr)
                fig_name = "Anonymous Figure"

            sys.stdout.flush()
            return analysis.get_figure(fig_name, create=True)
        else:
            return self.gf.find_figure(analysis, target)

    def _get_pickle_data(self, gf, fig, target):
        if not self.save_pickle:
            return []

        try:
            try:
                data = pickle.dumps(fig)
            except (TypeError, AttributeError, pickle.PicklingError):
                # matplotlib's savefig(bbox_inches="tight") temporarily patches
                # every axes with local lambdas (see _tight_bbox.adjust_bbox);
                # if we observe the figure while such state lingers, pickling
                # fails with "Can't get local object 'adjust_bbox...'". Strip
                # the patches for the duration of the pickle, then put them
                # back exactly as found.
                with _tight_bbox_artifacts_removed(fig):
                    data = pickle.dumps(fig)

            pickle_name = target.name if target is not None else "figure"
            return [gf.FileData(name=f"{pickle_name}.pickle", data=data)]
        except Exception as e: # pylint: disable=broad-exception-caught
            print(f"WARNING: We could not obtain the figure in pickle format: {e}", file=sys.stderr)
            return []

    def _get_image_data(self, gf, backend, fig, rev, target, image_options, watermark_offset=None):
        """\
        Extracts ImageData in various formats.

        :param gf: GoFigr instance
        :param backend: backend to use
        :param fig: figure object
        :param rev: gf.Revision object
        :param target: gf.Figure object
        :param image_options: backend-specific parameters
        :param watermark_offset: see publish()
        :return: tuple of: list of ImageData objects, watermarked image to display

        """
        # pylint: disable=too-many-locals

        if image_options is None:
            image_options = {}

        image_to_display = None
        image_data = []
        for fmt in self.image_formats:
            if fmt.lower() not in backend.get_supported_image_formats():
                continue

            if fmt.lower() == "png":
                img = PIL.Image.open(io.BytesIO(backend.figure_to_bytes(fig, fmt, image_options)))
                img.load()
                watermarked_img = self.watermark.apply(img, rev)
            else:
                watermarked_img = None

            # First, save the image without the watermark
            try:
                image_data.append(gf.ImageData(name="figure",
                                               format=fmt,
                                               data=backend.figure_to_bytes(fig, fmt, image_options),
                                               is_watermarked=False))
            except Exception as e:  # pylint: disable=broad-exception-caught
                print(f"WARNING: We could not obtain the figure in {fmt.upper()} format: {e}", file=sys.stderr)
                continue

            # Now, save the watermarked version (if available)
            if watermarked_img is not None:
                bio = io.BytesIO()
                watermarked_img.save(bio, format=fmt)
                img_data = gf.ImageData(name="figure", format=fmt, data=bio.getvalue(),
                                        is_watermarked=True)
                image_data.append(img_data)

                if fmt.lower() == 'png':
                    image_to_display = img_data

        if self.interactive and backend.is_interactive(fig):
            image_data.append(gf.ImageData(name="figure", format="html",
                                           data=backend.figure_to_html(fig).encode('utf-8'),
                                           is_watermarked=False))

            # Only passed when given, so that backends which predate the option keep working
            offset_args = {} if watermark_offset is None else {'offset': watermark_offset}
            wfig = backend.add_interactive_watermark(fig, rev, self.watermark, **offset_args)
            html_with_watermark = gf.ImageData(name="figure", format="html",
                                               data=backend.figure_to_html(wfig).encode('utf-8'),
                                               is_watermarked=True)
            image_data.append(html_with_watermark)
            image_to_display = wfig  # display the native Figure

        image_data.extend(self._get_pickle_data(gf, fig, target))

        return image_data, image_to_display

    @property
    def _non_ipython_annotators(self):
        if self.annotators is None:
            return []

        return [ann for ann in self.annotators if not isinstance(ann, IPythonAnnotator)]

    def annotate(self, rev, annotators=None):
        """
        Annotates a FigureRevision using self.annotators.
        :param rev: revision to annotate
        :param annotators: list of annotators to use. Defaults to self.annotators
        :return: annotated revision

        """
        if annotators is None:
            annotators = self._non_ipython_annotators if get_ipython() is None else self.annotators

        for annotator in annotators:
            with MeasureExecution(annotator.__class__.__name__):
                annotator.annotate(rev)

        # Add data annotations
        rev.assets = [self.gf.AssetLinkedToFigure(figure_revision=rev,
                                                  asset_revision=data_rev,
                                                  use_type="indirect") for data_rev in self.session.asset_log.values()]
        return rev

    def _prepare_files(self, gf, files):
        if not isinstance(files, dict):
            files = {os.path.basename(p): p for p in files}

        data = []
        for name, filelike in files.items():
            if isinstance(filelike, str): # path
                with open(filelike, 'rb') as f:
                    data.append(gf.FileData(data=f.read(), name=name, path=filelike))
            else:  # stream
                data.append(gf.FileData(data=filelike.read(), name=name, path=None))

        return data

    def _attach_clean_room_data(self, rev, ctx):
        """\
        Attach clean room source code, manifest, and DataFrame parameters to a revision.

        :param rev: the Revision being built
        :param ctx: ReproducibleContext from the @reproducible decorator
        """
        # Source code
        code = self.gf.CodeData(
            name="Clean Room Source",
            language=CodeLanguage.PYTHON,
            format="clean_room",
            contents=ctx.source_code,
            is_clean_room=True,
        )
        code.metadata["function_name"] = ctx.function_name
        rev.data.append(code)

        # Serialize parameters
        bundle = serialize_params(ctx.parameters,
                                  param_descriptors=ctx.param_descriptors)

        # Capture matplotlib rendering settings so Pyodide can match them
        rendering = {}
        try:
            import matplotlib  # pylint: disable=import-outside-toplevel
            rendering["dpi"] = matplotlib.rcParams.get("figure.dpi", 100)
        except ImportError:
            pass

        # Build manifest with packages and parameters
        manifest = {
            "language": "python",
            "language_version": platform.python_version(),
            "function_name": ctx.function_name,
            "packages": ctx.package_versions,
            "imports": ctx.imports,
            "parameters": bundle.manifest,
            "rendering": rendering,
        }

        manifest_text = self.gf.TextData(
            name="Clean Room Manifest",
            format="json",
            contents=json.dumps(manifest, ensure_ascii=False),
            is_clean_room=True,
        )
        manifest_text.metadata["role"] = "manifest"
        rev.data.append(manifest_text)

        # DataFrame parameters as Parquet TableData
        for param_name, parquet_bytes in bundle.dataframes.items():
            td = self.gf.TableData(
                name=param_name,
                format="parquet",
                data=parquet_bytes,
                is_clean_room=True,
            )
            rev.data.append(td)

        # Flag the revision itself
        rev.is_clean_room = True

    def publish(self, fig=None, target=None, dataframes=None, metadata=None,
                backend=None, image_options=None, suppress_display=None, files=None,
                annotators=None, auto_assign=None, watermark_offset=None):
        """\
        Publishes a revision to the server.

        :param fig: figure to publish. If None, we'll use plt.gcf()
        :param target: Target figure to publish this revision under. Can be a gf.Figure instance, an API ID, \
               or a FindByName instance. Ignored when auto_assign=True.
        :param dataframes: dictionary of dataframes to associate & publish with the figure
        :param metadata: metadata (JSON) to attach to this revision
        :param backend: backend to use, e.g. MatplotlibBackend. If None it will be inferred automatically based on \
               figure type
        :param image_options: backend-specific params passed to backend.figure_to_bytes
        :param suppress_display: if used in an auto-publish hook, this will contain a callable which will
               suppress the display of this figure using the native IPython backend.
        :param files: either (a) list of file paths or (b) dictionary of name to file path/file obj
        :param annotators: list of annotators to use. Defaults to self.annotators
        :param auto_assign: if True, the server will use AI to automatically assign the revision
               to the correct figure. The revision will have is_processing=True until assignment
               completes. Use revision.wait_for_processing() to wait for completion.
               If None, uses the publisher's default (self.auto_assign).
        :param watermark_offset: moves the watermark strip of an interactive (Plotly) figure, for figures
               whose axis labels run into it: pixels down, or a (right, down) pair. Static images are
               not affected; their strip is always below the whole image.

        :return: FigureRevision instance

        """
        # pylint: disable=too-many-branches, too-many-locals, too-many-statements
        if auto_assign is None:
            auto_assign = self.auto_assign

        ctx = _reproducible_context.get()
        fig, backend = infer_figure_and_backend(fig, backend, self.backends)

        if not auto_assign:
            with MeasureExecution("Resolve target"):
                target = self._resolve_target(fig, target, backend)
                if getattr(target, 'revisions', None) is None:
                    target.fetch()

        combined_meta = dict(self.default_metadata) if self.default_metadata is not None else {}
        if metadata is not None:
            combined_meta.update(metadata)

        if auto_assign:
            rev = self.gf.Revision(metadata=combined_meta, backend=backend)
        else:
            rev = self.gf.Revision(figure=target, metadata=combined_meta, backend=backend)

        # Generate UUID client-side so we can prepare watermarks before the server call
        rev.api_id = str(uuid4())
        rev._client_id = rev.api_id

        # Generate a short ID for compact QR codes
        rev._short_id = self._next_short_id()

        with MeasureExecution("Annotators"):
            # Annotate the revision
            self.annotate(rev, annotators=annotators)

        with MeasureExecution("Image data"):
            rev.image_data, image_to_display = self._get_image_data(
                self.gf, backend, fig, rev, target, image_options, watermark_offset=watermark_offset)

        # Show the (watermarked) figure right away, under a display id, so the
        # output can be enriched in place once the revision exists on the
        # server (see _update_figure_display). Inside an ipywidgets Output
        # capture (`with out:`, e.g. reproducible(interactive=True)) the
        # frontends' Output widgets drop update_display_data, so there the
        # single, complete output is shown after the revision is created.
        display_handle = None
        deferred_display = False
        if image_to_display is not None and self.show_watermark:
            if _inside_output_widget():
                deferred_display = True
            else:
                shown = image_to_display.image if isinstance(image_to_display, self.gf.ImageData) else image_to_display
                display_handle = display(shown, display_id=True)

            if suppress_display is not None:
                suppress_display()

        if dataframes is not None:
            table_data = []
            for name, frame in dataframes.items():
                table_data.append(self.gf.TableData(name=name, dataframe=frame))

            rev.table_data = table_data

        if files is not None:
            rev.file_data = self._prepare_files(self.gf, files)

        if ctx is not None:
            self._attach_clean_room_data(rev, ctx)

        with MeasureExecution("Create revision"):
            if auto_assign:
                analysis = self._check_analysis()
                if analysis is None:
                    return None

                rev._create_auto_assign(analysis)
            else:
                target.revisions.create(rev)

                # Calling .create() above will update internal properties based on the response from the server.
                # In our case, this will result in rev.figure becoming a shallow object with just the API ID. Here
                # we restore it from our cached copy, to avoid a separate API call.
                rev.figure = target

        _mark_as_published(fig)

        if self.clear and self.show_watermark:
            backend.close(fig)

        widget = self.widget_class(rev)
        if deferred_display:
            shown = self._display_figure_bundle(rev, backend, fig, image_to_display, widget)
        else:
            shown = self._update_figure_display(display_handle, rev, backend, fig, image_to_display, widget)
        if not shown:
            widget.show()
        return rev

    def _display_figure_bundle(self, rev, backend, fig, image_to_display, widget):
        """Deferred variant of _update_figure_display: one fresh display of
        the complete bundle (used inside an Output widget capture)."""
        if display is None:
            return False
        try:
            bundle = self._figure_bundle(rev, backend, fig, image_to_display, widget)
            if bundle is None:
                return False
            data, metadata = bundle
            display(data, metadata=metadata, raw=True)
            return True
        except Exception as e:  # pylint: disable=broad-exception-caught
            print(f"WARNING: could not display the figure output: {e}", file=sys.stderr)
            return False

    def _update_figure_display(self, handle, rev, backend, fig, image_to_display, widget):
        """\
        Replace the figure output shown during publish with one bundle that
        carries, side by side:

        - image/png: the watermarked figure (what vanilla Jupyter and an
          .ipynb export keep showing),
        - text/html: that image plus the published-revision widget, so a
          plain Jupyter frontend renders exactly what it did before, in
          one output,
        - application/vnd.gofigr.figure+json: the revision's identity, the
          raw (unwatermarked) image and the watermark parameters, so a
          GoFigr-aware frontend renders the figure and its controls itself.

        Returns False when there is nothing to update (no display handle,
        no IPython) so the caller shows the widget the old way.
        """
        if handle is None or ipython_update_display is None or not hasattr(handle, 'display_id'):
            return False
        try:
            bundle = self._figure_bundle(rev, backend, fig, image_to_display, widget)
            if bundle is None:
                return False
            data, metadata = bundle
            ipython_update_display(data, metadata=metadata, display_id=handle.display_id, raw=True)
            return True
        except Exception as e:  # pylint: disable=broad-exception-caught
            print(f"WARNING: could not update the figure output: {e}", file=sys.stderr)
            return False

    def _figure_bundle(self, rev, backend, fig, image_to_display, widget):
        """(data, metadata) for the figure's display bundle, or None when the
        revision has no PNG to show."""
        watermarked = next((d for d in rev.image_data
                            if d.format and d.format.lower() == 'png' and d.is_watermarked), None)
        raw = next((d for d in rev.image_data
                    if d.format and d.format.lower() == 'png' and not d.is_watermarked), None)
        if watermarked is None and raw is None:
            return None
        data, metadata = {}, {}
        try:
            widget_html = widget.html() if hasattr(widget, 'html') else ''
        except Exception as e:  # pylint: disable=broad-exception-caught
            print(f"WARNING: could not render the revision widget: {e}", file=sys.stderr)
            widget_html = ''
        interactive = None
        if isinstance(backend, PlotlyBackend) and backend.is_interactive(fig) and image_to_display is not None \
                and not isinstance(image_to_display, self.gf.ImageData):
            # Interactive: keep plotly's own representations (the html
            # bundle plus application/vnd.plotly.v1+json) and add ours.
            try:
                bundle = image_to_display._repr_mimebundle_()  # pylint: disable=protected-access
                if isinstance(bundle, tuple):
                    bundle, metadata = bundle
                data.update(bundle or {})
            except Exception:  # pylint: disable=broad-exception-caught
                pass
            try:
                interactive = {"kind": "plotly",
                               "figure": json.loads(fig.to_json())}
            except Exception:  # pylint: disable=broad-exception-caught
                interactive = None
            data['text/html'] = (data.get('text/html') or '') + widget_html
        else:
            shown = watermarked or raw
            b64 = b64encode(shown.data).decode('ascii')
            data['image/png'] = b64
            data['text/html'] = (f'<img src="data:image/png;base64,{b64}" '
                                 f'style="max-width: 100%; height: auto;"/>' + widget_html)
        size = None
        if raw is not None:
            try:
                img = PIL.Image.open(io.BytesIO(raw.data))
                size = img.size
            except Exception:  # pylint: disable=broad-exception-caught
                size = None
        data[GOFIGR_FIGURE_MIME] = build_figure_payload(
            rev, raw_png=raw.data if raw is not None else None, watermark=self.watermark,
            interactive=interactive, image_size=size)
        data.setdefault('text/plain', f'<GoFigr figure {rev.revision_url}>')
        return data, metadata


def _inside_output_widget():
    """True when the current cell execution is being captured by an
    ipywidgets Output widget (`with out:`): its msg_id equals the parent
    message of the running cell."""
    try:
        from ipywidgets import Widget  # pylint: disable=import-outside-toplevel
        from ipywidgets.widgets.widget_output import Output  # pylint: disable=import-outside-toplevel
    except ImportError:
        return False
    try:
        ip = get_ipython()
        kernel = getattr(ip, 'kernel', None)
        if kernel is None:
            return False
        if hasattr(kernel, 'get_parent'):
            parent = kernel.get_parent('shell')
        else:
            parent = getattr(kernel, '_parent_header', None)
        msg_id = (parent or {}).get('header', {}).get('msg_id')
        if not msg_id:
            return False
        registry = dict(getattr(Widget, '_active_widgets', None) or getattr(Widget, 'widgets', None) or {})
        return any(isinstance(w, Output) and getattr(w, 'msg_id', '') == msg_id for w in registry.values())
    except Exception:  # pylint: disable=broad-exception-caught
        return False


def _make_backend(backend):
    if isinstance(backend, GoFigrBackend):
        return backend
    else:
        return backend()


def _make_annotator(annotator):
    if isinstance(annotator, Annotator):
        return annotator
    else:
        return annotator()
