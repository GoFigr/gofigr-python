"""\
Copyright (c) 2023, Flagstaff Solutions, LLC
All rights reserved.

"""
import inspect
import io
import sys
from base64 import b64encode

import PIL.Image
import plotly.graph_objects as go

from gofigr.backends import GoFigrBackend, get_all_function_arguments


# Plotly's own defaults, used where the figure does not set a value
PLOTLY_DEFAULT_HEIGHT = 450
PLOTLY_DEFAULT_MARGIN_TOP = 100
PLOTLY_DEFAULT_MARGIN_BOTTOM = 80

# The watermark strip under interactive figures. Sizes are in CSS pixels and match the strip on
# static images at its reference scale.
WATERMARK_FONT_FAMILY = "'Courier New', Courier, monospace"
WATERMARK_FONT_SIZE = 14
WATERMARK_CHAR_WIDTH_EM = 0.6   # advance width of a monospace character, in font sizes
WATERMARK_GAP = 10              # between the URL and the QR code
WATERMARK_QR_RENDER_SCALE = 3   # the QR code is drawn larger than shown, to stay sharp on dense screens


def _first_set(value, default):
    return default if value is None else value


class PlotlyBackend(GoFigrBackend):
    """Plotly backend for GoFigr"""
    def get_backend_name(self):
        return "plotly"

    def is_compatible(self, fig):
        return isinstance(fig, go.Figure)

    def is_interactive(self, fig):
        return True

    def find_figures(self, shell, data):
        frames = inspect.stack()
        # Make sure there's an actual figure being published, as opposed to Plotly initialization scripts
        if 'application/vnd.plotly.v1+json' not in data.keys() and 'iframe_figures' not in data.get('text/html', ''):
            return

        # Walk through the stack in *reverse* order (from top to bottom), to find the first call
        # in case display() was called recursively
        for f in reversed(frames):
            if f.function == "show" and "plotly" in f.filename:
                for arg_value in get_all_function_arguments(f):
                    if self.is_compatible(arg_value):
                        yield arg_value

                break

    # pylint: disable=useless-return
    def get_default_figure(self, silent=False):
        if not silent:
            print("Plotly does not have a default figure. Please specify a figure to publish.", file=sys.stderr)

        return None

    def get_title(self, fig):
        title_text = None
        try:
            title = fig.layout.title
            if isinstance(title, go.layout.Title):
                title_text = title.text
            elif isinstance(title, str):
                title_text = title
        except Exception:  # pylint: disable=broad-exception-caught
            title_text = None

        return title_text

    def figure_to_bytes(self, fig, fmt, params):
        return fig.to_image(format=fmt, **params)

    def figure_to_html(self, fig):
        return fig.to_html(include_plotlyjs='cdn')

    @staticmethod
    def _watermark_offset(fig, offset):
        """\
        Resolves the offset of the watermark strip to (right, down) in pixels. An offset given to
        publish() wins; otherwise the figure may carry one in layout.meta, which also reaches
        figures published automatically:

            fig.update_layout(meta={"gofigr": {"watermark_offset": 40}})
        """
        if offset is None:
            meta = fig.layout.meta
            gofigr_meta = meta.get("gofigr") if isinstance(meta, dict) else None
            offset = gofigr_meta.get("watermark_offset") if isinstance(gofigr_meta, dict) else None
        if offset is None:
            return 0, 0
        if isinstance(offset, (int, float)):
            return 0, offset
        right, down = offset
        return right, down

    def add_interactive_watermark(self, fig, rev, watermark, offset=None):
        """\
        Adds the watermark to a copy of the figure, as a strip under the plot that mirrors the one on
        static images: the revision's URL in a monospace font and its QR code, centered as a group.

        The figure's own margins are kept. The strip gets its own space: the bottom margin and the
        height grow by the height of the strip. The URL is a text annotation, so it stays a link.

        The strip is placed assuming that the axis labels fit in the figure's bottom margin. Where they
        do not (long rotated tick labels), move it with `offset`: pixels down, or a (right, down) pair.
        Moving it down makes the figure taller by the same amount.
        """
        # pylint: disable=use-dict-literal, too-many-locals
        offset_right, offset_down = self._watermark_offset(fig, offset)
        try:
            url = watermark.get_url(rev) if hasattr(watermark, 'get_url') else rev.revision_url
        except AttributeError as e:
            print("Error generating watermark: ", e, file=sys.stderr)
            url = None

        text = f"<a href='{url}'>{url}</a>" if url else "GoFigr link unavailable"
        text_width = len(url or "GoFigr link unavailable") * WATERMARK_CHAR_WIDTH_EM * WATERMARK_FONT_SIZE

        qr_img = None
        if url and getattr(watermark, 'show_qr_code', True) and hasattr(watermark, 'get_qr_code'):
            qr_img = watermark.get_qr_code(url, scale=WATERMARK_QR_RENDER_SCALE)
        qr_size = qr_img.width / WATERMARK_QR_RENDER_SCALE if qr_img is not None else 0
        gap = WATERMARK_GAP if qr_img is not None else 0

        margin_y = getattr(watermark, 'margin_px', (10, 10))[1]
        strip_height = max(qr_size, WATERMARK_FONT_SIZE * 1.5) + 2 * margin_y

        height = fig.layout.height or PLOTLY_DEFAULT_HEIGHT
        margin_top = _first_set(fig.layout.margin.t, PLOTLY_DEFAULT_MARGIN_TOP)
        margin_bottom = _first_set(fig.layout.margin.b, PLOTLY_DEFAULT_MARGIN_BOTTOM)
        plot_height = max(height - margin_top - margin_bottom, 1)

        wfig = go.Figure(fig)
        wfig.update_layout(height=height + strip_height + max(offset_down, 0),
                           margin=dict(t=margin_top, b=margin_bottom + strip_height + max(offset_down, 0)))

        # Positions are in "paper" units, where 0..1 spans the plot area: negative y is below the plot.
        # The text ends, and the QR code begins, at the middle of the plot shifted right by `seam`, which
        # centers the two as a group.
        strip_center_y = -(margin_bottom + offset_down + strip_height / 2) / plot_height
        seam = (text_width - gap - qr_size) / 2 + offset_right

        wfig.add_annotation(dict(text=text,
                                 font=dict(family=WATERMARK_FONT_FAMILY, size=WATERMARK_FONT_SIZE, color='black'),
                                 showarrow=False,
                                 xref="paper", yref="paper",
                                 x=0.5, xanchor='right', xshift=seam,
                                 y=strip_center_y, yanchor='middle'))

        if qr_img is not None:
            # Images cannot be shifted by pixels the way annotations can, so the shift is part of the
            # image: transparent padding on its left.
            pad = max(round((seam + gap) * WATERMARK_QR_RENDER_SCALE), 0)
            padded = PIL.Image.new('RGBA', (pad + qr_img.width, qr_img.height), (0, 0, 0, 0))
            padded.paste(qr_img, (pad, 0))
            bio = io.BytesIO()
            padded.save(bio, format='png')

            wfig.add_layout_image(dict(source="data:image/png;base64," + b64encode(bio.getvalue()).decode('ascii'),
                                       xref="paper", yref="paper",
                                       x=0.5, xanchor='left',
                                       y=strip_center_y, yanchor='middle',
                                       sizex=1, sizey=qr_size / plot_height,
                                       sizing='contain', layer='above'))

        return wfig

    def close(self, fig):
        pass

    def get_supported_image_formats(self):
        return ["png", "jpeg", "jpg", "svg", "pdf", "tiff"]
