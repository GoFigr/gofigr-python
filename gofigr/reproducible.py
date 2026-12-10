"""\
Copyright (c) 2024, Flagstaff Solutions, LLC
All rights reserved.

Reproducible decorator for executing functions in a clean room environment
with optional interactive widgets for parameter exploration.
"""
# pylint: disable=global-statement, import-outside-toplevel, import-error
import ast
import contextvars
import functools
import importlib
import inspect
import sys
import textwrap
import traceback
import types
import warnings
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, get_type_hints

from gofigr import ApiId, FindByName
from gofigr.cleanroom import (Param, SliderParam, DropdownParam, CheckboxParam,  # pylint: disable=unused-import  # noqa: F401
                               TextParam, StaticParam, infer_param)
from gofigr.utils import read_resource_text


@dataclass(frozen=True)
class ReproducibleContext:
    """Captures the execution context of a @reproducible function."""
    source_code: str
    function_name: str
    packages: Dict[str, str]
    imports: Dict[str, str]
    package_versions: Dict[str, str]
    parameters: Dict[str, Any]
    param_descriptors: Optional[Dict[str, Param]] = None


_reproducible_context: contextvars.ContextVar[Optional['ReproducibleContext']] = contextvars.ContextVar(
    '_reproducible_context', default=None
)


# Default package registry - common data science packages
DEFAULT_PACKAGES = {
    "pd": "pandas",
    "np": "numpy",
    "plt": "matplotlib.pyplot",
    "sns": "seaborn",
}

# Global default packages that can be modified by users
_global_default_packages: Dict[str, str] = DEFAULT_PACKAGES.copy()


def set_default_packages(packages: Dict[str, str], merge: bool = True) -> None:
    """
    Set the global default packages available in reproducible functions.

    :param packages: Dictionary mapping alias to module name, e.g. {"pd": "pandas"}
    :param merge: If True, merge with existing defaults. If False, replace entirely.

    Example:
        set_default_packages({"tf": "tensorflow", "torch": "torch"})
    """
    global _global_default_packages
    if merge:
        _global_default_packages.update(packages)
    else:
        _global_default_packages = packages.copy()


def get_default_packages() -> Dict[str, str]:
    """Return a copy of the current default packages."""
    return _global_default_packages.copy()


def reset_default_packages() -> None:
    """Reset default packages to the built-in defaults."""
    global _global_default_packages
    _global_default_packages = DEFAULT_PACKAGES.copy()


def _extract_function_body(func: Callable) -> str:
    """\
    Extract the body of a function as dedented source code, stripping the
    decorator(s) and ``def`` line.

    Uses ``ast.parse`` for robust extraction that handles multi-line decorators,
    docstrings, and arbitrary decorator syntax.

    :param func: The function whose body to extract.
    :return: The dedented source code of the function body.
    """
    source = inspect.getsource(func)
    dedented = textwrap.dedent(source)
    lines = dedented.splitlines(keepends=True)

    tree = ast.parse(dedented)
    func_node = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == func.__name__:
                func_node = node
                break
    if func_node is None:
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                func_node = node
                break

    if func_node is None or not func_node.body:
        return dedented

    body_start = func_node.body[0].lineno - 1
    body_end = func_node.body[-1].end_lineno
    body_lines = lines[body_start:body_end]

    return textwrap.dedent("".join(body_lines))


def _undeclared_imports(source_code: str, packages: Dict[str, str]) -> list:
    """\
    Find third-party modules that a function body imports without declaring them.

    A clean room function gets its packages from the ``packages`` argument of
    ``@reproducible``; those are what the manifest records and what GoFigr
    Studio installs before it re-runs the figure. An ``import`` inside the body
    works where the function was written, because the package happens to be
    installed there, but leaves no record: the figure then fails to re-run
    anywhere else.

    :param source_code: the function body
    :param packages: declared packages, mapping alias to module name
    :return: sorted top-level names of imported modules that are neither
        declared, part of the standard library, nor gofigr itself
    """
    stdlib = getattr(sys, "stdlib_module_names", None)
    if stdlib is None:  # Python < 3.10: no way to tell the standard library apart
        return []

    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return []

    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imported.add(node.module.split(".")[0])

    declared = {module_name.split(".")[0] for module_name in packages.values()}
    return sorted(imported - declared - set(stdlib) - {"gofigr"})


def _checked_function_body(func: Callable, packages: Dict[str, str]) -> str:
    """\
    Extract a function's body, warning if it imports packages that it does not declare.

    :param func: the decorated function
    :param packages: declared packages, mapping alias to module name
    :return: the function body, as _extract_function_body returns it
    """
    source_code = _extract_function_body(func)
    undeclared = _undeclared_imports(source_code, packages)
    if undeclared:
        names = ", ".join(undeclared)
        declaration = ", ".join(f'"{name}": "{name}"' for name in undeclared)
        warnings.warn(
            f"@reproducible on '{func.__name__}' imports {names} inside the function body "
            "without declaring it. Undeclared packages are not recorded with the figure, so it "
            "will not re-run in GoFigr Studio until they are installed there by hand. "
            f"Declare them instead: @reproducible(packages={{{declaration}}}).",
            stacklevel=3
        )
    return source_code


def _is_interactive_env() -> bool:
    """
    Detect if running in an interactive Jupyter/IPython environment.

    Returns True if:
    - Running in a Jupyter notebook (has kernel)
    - Running in IPython with a display capability

    Returns False if:
    - Running as a plain Python script
    - IPython is not available
    """
    try:
        from IPython import get_ipython
        ipy = get_ipython()
        if ipy is None:
            return False
        # Check if we have a kernel (Jupyter) or at least IPython
        return hasattr(ipy, 'kernel') or 'IPKernelApp' in ipy.config
    except ImportError:
        return False


def _resolve_package_versions(packages: Dict[str, str]) -> Dict[str, str]:
    """\
    Resolve installed versions for each package.

    Returns a dict mapping the *distribution* name (as known to pip/micropip)
    to its installed version. The distribution name may differ from the
    importable module name — e.g. ``import sklearn`` comes from the
    ``scikit-learn`` distribution, ``import cv2`` from ``opencv-python``.

    :param packages: Dictionary mapping alias to module name
    :return: Dictionary mapping distribution name to version string (or None)
    """
    from importlib.metadata import version, PackageNotFoundError

    try:
        from importlib.metadata import packages_distributions
        dist_map = packages_distributions()
    except ImportError:
        dist_map = {}

    result = {}
    for module_name in set(packages.values()):
        top_level = module_name.split(".")[0]

        # Prefer the distribution name (what pip/micropip uses), falling
        # back to the importable module name if no mapping is available.
        dist_name = top_level
        dists = dist_map.get(top_level, [])
        if dists:
            dist_name = dists[0]

        ver = None
        try:
            ver = version(dist_name)
        except PackageNotFoundError:
            try:
                ver = version(top_level)
            except PackageNotFoundError:
                pass

        result[dist_name] = ver

    return result


def _build_clean_globals(packages: Dict[str, str],
                         extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    Build a clean globals dictionary by importing the specified packages.

    :param packages: Dictionary mapping alias to module name
    :param extra: Additional entries to inject (e.g. publish function)
    :return: Dictionary suitable for use as function globals
    """
    clean = {"__builtins__": __builtins__}

    for alias, module_name in packages.items():
        try:
            clean[alias] = importlib.import_module(module_name)
        except ImportError as e:
            # Global defaults (e.g. seaborn) are best-effort conveniences the
            # user never asked for — skip them quietly when absent. A missing
            # explicitly-requested package still warns (and would surface as
            # a NameError inside the clean room regardless).
            if _global_default_packages.get(alias) == module_name:
                continue
            warnings.warn(f"Could not import {module_name} as {alias}: {e}")

    if extra:
        clean.update(extra)

    return clean


def _load_widget_js() -> str:
    """Load the widget JavaScript from the resources directory."""
    return read_resource_text("gofigr.resources", "reproducible_widget.js")


class ReproducibleWidget:
    """
    Lazy-loaded widget class that wraps anywidget.
    Only imports anywidget when actually instantiated.
    """
    _widget_class = None

    @classmethod
    def _get_widget_class(cls):
        if cls._widget_class is None:
            import anywidget
            import traitlets

            js_code = _load_widget_js()

            class _ReproducibleWidgetImpl(anywidget.AnyWidget):
                _esm = js_code
                params = traitlets.Dict().tag(sync=True)
                param_meta = traitlets.Dict().tag(sync=True)

                def __copy__(self):  # pylint: disable=useless-parent-delegation
                    return super().__copy__()

                def __deepcopy__(self, memo):  # pylint: disable=useless-parent-delegation
                    return super().__deepcopy__(memo)

            cls._widget_class = _ReproducibleWidgetImpl
        return cls._widget_class

    def __new__(cls, **kwargs):
        widget_class = cls._get_widget_class()
        return widget_class(**kwargs)  # pylint: disable=not-callable


def _run_clean(func: Callable, params: Dict[str, Any], packages: Dict[str, str],
               show_plot: bool = True, extra_globals: Optional[Dict[str, Any]] = None) -> Any:
    """
    Execute a function in a clean room environment with isolated globals.

    :param func: The function to execute
    :param params: Keyword arguments to pass to the function
    :param packages: Package mapping for the clean globals
    :param show_plot: Whether to call plt.show() after execution
    :param extra_globals: Additional entries to inject into the clean globals
    :return: The function's return value
    """
    clean_globals = _build_clean_globals(packages, extra=extra_globals)

    # Create isolated function with clean globals
    # Preserve closures if the function has any
    isolated_func = types.FunctionType(
        func.__code__,
        clean_globals,
        name=func.__name__,
        argdefs=func.__defaults__,
        closure=func.__closure__
    )

    # Copy over any function attributes
    isolated_func.__kwdefaults__ = func.__kwdefaults__
    isolated_func.__annotations__ = func.__annotations__

    result = isolated_func(**params)  # pylint: disable=not-callable

    # Show plot if matplotlib was used
    if show_plot and "plt" in clean_globals:
        plt = clean_globals["plt"]
        if plt.get_fignums():  # Only show if there are figures
            plt.show()

    return result


_ANYWIDGET_WARNING_HTML = (
    '<div style="padding:8px 12px;background:#fff3cd;border:1px solid #ffc107;'
    'border-radius:4px;margin:4px 0;font-family:sans-serif;font-size:13px;">'
    '<strong>&#9888; Interactive widgets unavailable.</strong> '
    'The figure is shown in non-interactive mode. '
    'To enable interactive controls, install the anywidget package and restart JupyterLab:<br>'
    '<code style="background:#f5f5f5;padding:2px 6px;border-radius:3px;">'
    'pip install anywidget</code>'
    '&nbsp;&rarr;&nbsp;restart kernel &amp; JupyterLab.'
    '<br>Run '
    '<code style="background:#f5f5f5;padding:2px 6px;border-radius:3px;">'
    'from gofigr.reproducible import check_anywidget_health; check_anywidget_health()'
    '</code> for a detailed health check.'
    '</div>'
)


def check_anywidget_health() -> bool:
    """
    Run a diagnostic health check for anywidget and print a report.

    Checks whether the anywidget Python package is installed and importable,
    whether traitlets is available, and whether the current environment is a
    Jupyter kernel. Also prints guidance for fixing the JupyterLab frontend
    extension, which cannot be verified from Python.

    :return: True if all Python-side checks pass, False otherwise.
    """
    from importlib.metadata import version as pkg_version, PackageNotFoundError  # pylint: disable=import-outside-toplevel

    ok = True
    lines = ["=== anywidget health check ===", ""]

    # Python package installed?
    try:
        v = pkg_version("anywidget")
        lines.append(f"[OK]   anywidget installed  (version {v})")
    except PackageNotFoundError:
        lines.append("[FAIL] anywidget NOT installed")
        lines.append("       Fix: pip install anywidget")
        ok = False

    # traitlets installed?
    try:
        v = pkg_version("traitlets")
        lines.append(f"[OK]   traitlets installed  (version {v})")
    except PackageNotFoundError:
        lines.append("[FAIL] traitlets NOT installed")
        lines.append("       Fix: pip install traitlets")
        ok = False

    # anywidget importable?
    if ok:
        try:
            import anywidget  # pylint: disable=import-outside-toplevel
            _ = anywidget  # suppress unused-import warning
            lines.append("[OK]   anywidget importable")
        except ImportError as e:
            lines.append(f"[FAIL] anywidget import failed: {e}")
            ok = False

    # Jupyter kernel present?
    if _is_interactive_env():
        lines.append("[OK]   Jupyter kernel detected")
    else:
        lines.append("[WARN] Jupyter kernel NOT detected — widgets require a live kernel")

    # Frontend extension guidance (cannot be verified from Python)
    lines += [
        "",
        "--- JupyterLab frontend extension ---",
        "The anywidget JupyterLab extension must be registered in the frontend.",
        "If you see 'No version of module anywidget is registered' in the browser",
        "console, the frontend extension is missing.  Try:",
        "  1. pip install anywidget --upgrade",
        "  2. Fully restart JupyterLab (not just the kernel)",
        "  3. Hard-reload the browser (Ctrl+Shift+R / Cmd+Shift+R)",
        "  4. If using a hosted JupyterLab, ask your admin to add anywidget",
        "     to the server environment and rebuild the lab.",
        "",
        "[All Python checks passed]" if ok else "[Some checks failed — see above]",
    ]

    print("\n".join(lines))
    return ok


def _run_interactive_fallback(func, bound_args, packages, base_ctx,  # pylint: disable=too-many-arguments
                              widgets, display, html_cls, exc,
                              extra_globals=None) -> None:
    """Show a warning banner and render the figure non-interactively."""
    warnings.warn(
        f"Interactive widgets unavailable ({exc}). "
        "Falling back to non-interactive mode. "
        "Install anywidget and restart JupyterLab to enable interactive controls: "
        "pip install anywidget. "
        "Run check_anywidget_health() from gofigr.reproducible for a detailed report.",
        stacklevel=4,
    )
    try:
        display(html_cls(_ANYWIDGET_WARNING_HTML))
    except Exception:  # pylint: disable=broad-exception-caught
        pass
    out = widgets.Output()
    display(out)
    with out:
        token = _reproducible_context.set(base_ctx) if base_ctx is not None else None
        try:
            _run_clean(func, bound_args, packages, show_plot=True,
                       extra_globals=extra_globals)
        except Exception as run_e:  # pylint: disable=broad-exception-caught
            print(f"Error: {run_e}")
            traceback.print_exc()
        finally:
            if token is not None:
                _reproducible_context.reset(token)


def _run_interactive(func: Callable, bound_args: Dict[str, Any],  # pylint: disable=too-many-locals,too-many-arguments
                     packages: Dict[str, str],
                     base_ctx: Optional['ReproducibleContext'] = None,
                     extra_globals: Optional[Dict[str, Any]] = None) -> None:
    """
    Run function with interactive widgets for parameter exploration.

    :param func: The decorated function
    :param bound_args: All bound arguments
    :param packages: Package mapping for clean globals
    :param base_ctx: ReproducibleContext from the wrapper, used to set context var on each re-render
    :param extra_globals: Additional globals to inject into the clean namespace (e.g. ``publish``)
    """
    # Lazy imports for interactive mode
    import ipywidgets as widgets
    from IPython.display import display, clear_output, HTML

    # Build widget metadata from Param descriptors stored in the context
    descriptors = (base_ctx.param_descriptors or {}) if base_ctx else {}
    param_meta = {}
    for name, value in bound_args.items():
        desc = descriptors.get(name)
        if desc is None:
            desc = infer_param(name, value)
        meta = desc.to_widget_meta()
        meta["value"] = value
        meta["name"] = name
        param_meta[name] = meta

    # Separate interactive params from static ones
    interactive_params = {k: v["value"] for k, v in param_meta.items()
                          if v["type"] != "static"}
    static_params = {k: v["value"] for k, v in param_meta.items()
                     if v["type"] == "static"}

    # Filter metadata to only interactive params
    interactive_meta = {k: v for k, v in param_meta.items()
                        if v["type"] != "static"}

    # Attempt to create the anywidget.  Fall back gracefully if the package is
    # missing or the frontend extension is not registered.
    try:
        widget = ReproducibleWidget(params=interactive_params, param_meta=interactive_meta)
    except Exception as e:  # pylint: disable=broad-exception-caught
        _run_interactive_fallback(func, bound_args, packages, base_ctx, widgets, display, HTML, e,  # noqa: E501
                                  extra_globals=extra_globals)
        return

    # Output widget to capture plots and prints
    out = widgets.Output()

    def on_change(change):
        with out:
            clear_output(wait=True)
            merged_params = {**static_params, **change['new']}
            ctx = ReproducibleContext(
                source_code=base_ctx.source_code,
                function_name=base_ctx.function_name,
                packages=base_ctx.packages,
                imports=base_ctx.imports,
                package_versions=base_ctx.package_versions,
                parameters=merged_params,
                param_descriptors=base_ctx.param_descriptors,
            ) if base_ctx is not None else None
            token = _reproducible_context.set(ctx) if ctx is not None else None
            try:
                _run_clean(func, merged_params, packages, show_plot=True,
                           extra_globals=extra_globals)
            except Exception as e:  # pylint: disable=broad-exception-caught
                print(f"Error: {e}")
                traceback.print_exc()
            finally:
                if token is not None:
                    _reproducible_context.reset(token)

    widget.observe(on_change, names='params')  # pylint: disable=no-member

    display(widget)
    display(out)

    # Initial render
    with out:
        token = _reproducible_context.set(base_ctx) if base_ctx is not None else None
        try:
            _run_clean(func, bound_args, packages, show_plot=True,
                       extra_globals=extra_globals)
        except Exception as e:  # pylint: disable=broad-exception-caught
            print(f"Error: {e}")
            traceback.print_exc()
        finally:
            if token is not None:
                _reproducible_context.reset(token)


def reproducible(_func: Optional[Callable] = None,  # pylint: disable=too-many-statements
                 *,
                 interactive: bool = False,
                 packages: Optional[Dict[str, str]] = None,
                 merge_packages: bool = True,
                 publisher=None) -> Callable:
    """\
    Decorator that executes functions in a clean room environment.

    The decorated function runs with an isolated globals namespace containing
    only the specified packages, ensuring reproducibility by preventing
    accidental dependencies on external state.

    Can be used with or without arguments::

        @reproducible
        def my_plot(): ...

        @reproducible()
        def my_plot(): ...

        @reproducible(interactive=True)
        def my_plot(): ...

    :param interactive: If True, display interactive widgets for numeric, boolean,
                       and categorical parameters. Only works in Jupyter notebooks.
    :param packages: Dictionary mapping alias to module name, e.g. {"pd": "pandas"}.
                    If None, uses the global default packages.
    :param merge_packages: If True, merge provided packages with defaults.
                          If False, use only the provided packages.
    :param publisher: Optional Publisher instance. When provided, ``publish`` is
                     injected into the clean room globals so figures can be
                     published from inside the decorated function. If omitted
                     and the gofigr Jupyter extension is configured, the active
                     extension's publisher is used automatically.

    ``FindByName`` and ``ApiId`` are always injected into the clean room
    globals so they can be used as ``publish(target=...)`` arguments without
    an explicit import.

    Example::

        pub = Publisher(workspace="Demo", analysis="Analysis")

        @reproducible(publisher=pub)
        def my_plot(data, bins: int = 20):
            sns.histplot(data=data, x='value', bins=bins)
            publish(plt.gcf(), target="Histogram")

        @reproducible(packages={"pd": "pandas", "px": "plotly.express"})
        def plotly_chart(df):
            return px.scatter(df, x='x', y='y')
    """
    from gofigr.cleanroom import (validate_params, round_trip_params,
                                  check_clean_room_size)

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(*args, **kwargs) -> Any:  # pylint: disable=too-many-branches,too-many-locals,too-many-statements
            # Build effective packages
            if packages is None:
                effective_packages = get_default_packages()
            elif merge_packages:
                effective_packages = get_default_packages()
                effective_packages.update(packages)
            else:
                effective_packages = packages.copy()

            # Bind arguments
            sig = inspect.signature(func)
            bound = sig.bind(*args, **kwargs)
            bound.apply_defaults()

            # Unwrap Param defaults and build param_descriptors
            try:
                type_hints = get_type_hints(func)
            except Exception:  # pylint: disable=broad-exception-caught
                type_hints = {}

            param_descriptors: Dict[str, Param] = {}
            for name, value in list(bound.arguments.items()):
                if isinstance(value, Param):
                    param_descriptors[name] = value
                    bound.arguments[name] = value.default
                else:
                    param_descriptors[name] = infer_param(name, value, type_hints)

            # Determine effective interactive mode
            effective_interactive = interactive and _is_interactive_env()

            if interactive and not effective_interactive:
                warnings.warn(
                    f"@reproducible(interactive=True) on '{func.__name__}' is ignored "
                    "because we're not in an interactive environment. "
                    "Running in non-interactive mode.",
                    stacklevel=2
                )

            # Validate parameter types
            try:
                validate_params(bound.arguments)
            except Exception:  # pylint: disable=broad-exception-caught
                warnings.warn(
                    f"@reproducible on '{func.__name__}': parameters contain unsupported types. "
                    "Falling back to direct execution without clean room.",
                    stacklevel=2
                )
                return func(*args, **kwargs)

            # Check DataFrame memory limits
            if not check_clean_room_size(bound.arguments):
                return func(*args, **kwargs)

            # Round-trip parameters through serialization
            rt_args = round_trip_params(bound.arguments)

            # Resolve package versions
            pkg_versions = _resolve_package_versions(effective_packages)

            # Build extra globals for the clean room
            # FindByName and ApiId are always available so publish(target=...)
            # can be called idiomatically inside the sandbox. The studio's
            # Pyodide worker injects the same names for browser re-execution.
            # Auto-inject publish() from the active jupyter extension if no
            # publisher was explicitly provided. This matches the R reproducible()
            # behavior, where publish() is always available inside the sandbox.
            extra = {"FindByName": FindByName, "ApiId": ApiId}
            effective_publisher = publisher
            if effective_publisher is None:
                try:
                    from gofigr.jupyter import get_extension
                    ext = get_extension()
                    if getattr(ext, "publisher", None) is not None:
                        effective_publisher = ext.publisher
                except Exception:  # pylint: disable=broad-exception-caught
                    pass
            if effective_publisher is not None:
                extra["publish"] = effective_publisher.publish

            ctx = ReproducibleContext(
                source_code=_checked_function_body(func, effective_packages),
                function_name=func.__name__,
                packages=effective_packages,
                imports=effective_packages,
                package_versions=pkg_versions,
                parameters=rt_args,
                param_descriptors=param_descriptors,
            )
            token = _reproducible_context.set(ctx)
            try:
                if effective_interactive:
                    _run_interactive(func, rt_args, effective_packages, ctx,
                                     extra_globals=extra)
                    return None  # Interactive mode doesn't return values
                else:
                    return _run_clean(func, rt_args, effective_packages,
                                     extra_globals=extra)
            finally:
                _reproducible_context.reset(token)

        return wrapper

    if _func is not None:
        return decorator(_func)
    return decorator
