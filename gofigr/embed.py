"""\
Copyright (c) 2026, Flagstaff Solutions, LLC
All rights reserved.

Embeds published figures in HTML reports together with their review status.

The figure goes into the page as a static image, so it shows without a network
connection and without JavaScript. Under it sits a band with the review status
as of the moment the page was generated (Unchecked, Approved or Approval
revoked) and a link to the revision in GoFigr. A small script, also embedded
in the page, asks GoFigr for the current status and updates the band. If that
request fails the band stays as generated, except that an approval is marked
"not verified live", because an approval is the one status that can be
withdrawn.

An interactive Plotly figure is embedded twice: as the static image, and as
its interactive version, which the same script loads into a frame and swaps
in for the image once it has rendered. The interactive version fetches the
Plotly library from a CDN, so a reader without a connection keeps the image.

"""
import html
import json
import re
from base64 import b64encode
from datetime import datetime, timezone
from http import HTTPStatus

from gofigr.utils import read_resource_text

IMAGE_MIME_TYPES = {'png': 'image/png',
                    'jpeg': 'image/jpeg',
                    'jpg': 'image/jpeg',
                    'svg': 'image/svg+xml',
                    'gif': 'image/gif',
                    'webp': 'image/webp'}

# Order in which image formats are tried
IMAGE_FORMAT_PREFERENCE = ('png', 'jpeg', 'jpg', 'svg', 'gif', 'webp')

STATUS_UNCHECKED = 'unchecked'
STATUS_APPROVED = 'approved'
STATUS_REVOKED = 'revoked'

STATUS_LABELS = {STATUS_UNCHECKED: 'Unchecked',
                 STATUS_APPROVED: 'Approved',
                 STATUS_REVOKED: 'Approval revoked'}

STATUS_COLORS = {STATUS_UNCHECKED: '#8c959f',
                 STATUS_APPROVED: '#1a7f37',
                 STATUS_REVOKED: '#cf222e'}

FIGURE_STYLE = ("display:inline-block;margin:1em 0;max-width:100%;border:1px solid #d0d7de;"
                "border-radius:6px;overflow:hidden;background:#ffffff")
IMAGE_STYLE = "display:block;max-width:100%;height:auto"
BAND_STYLE = ("display:flex;align-items:center;gap:8px;padding:6px 10px;border-top:1px solid #d0d7de;"
              "background:#f6f8fa;color:#24292f;"
              "font:12px/1.4 -apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif")
DOT_STYLE = "flex:none;width:8px;height:8px;border-radius:50%;background:{color}"
LABEL_STYLE = "font-weight:600"
DETAIL_STYLE = "color:#57606a"
LINK_STYLE = "margin-left:auto;color:#0969da;text-decoration:none;white-space:nowrap"


PLACEHOLDER_STYLE = ("display:flex;align-items:center;justify-content:center;box-sizing:border-box;"
                     "width:640px;max-width:100%;min-height:450px;padding:1em;color:#57606a;text-align:center;"
                     "font:14px/1.4 -apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif")

# How an interactive document is recognized as a Plotly figure
PLOTLY_MARKER = "Plotly.newPlot"

# Added to an interactive document before it is embedded. It tells the report
# that the document rendered, and how tall it is, so that the report can swap
# it in for the static image. The width matters for a figure of fixed width
# that is wider than its static image: the report widens the frame to fit. It
# stays silent if anything failed to load or
# threw, which is what happens when the Plotly library cannot be fetched, and
# if Plotly drew its "WebGL is not supported" notice in place of the plot. Sent
# a few times because the report may start listening after the first one.
#
# The style removes the page margin browsers add by default: the frame is as
# wide as the static image, so with a margin a figure of fixed width would be
# clipped on the right.
INTERACTIVE_READY_SCRIPT = """<style>html, body { margin: 0; }</style><script>
(function () {
  var failed = false;
  window.addEventListener('error', function () { failed = true; }, true);
  function report() {
    var plot = document.querySelector('.plotly-graph-div');
    if (failed || document.querySelector('.no-webgl')) { return; }
    if (plot && !plot.querySelector('.plot-container')) { return; }
    parent.postMessage({gofigr: 'interactive-ready',
                        height: Math.ceil(document.documentElement.getBoundingClientRect().height),
                        width: Math.ceil(document.documentElement.scrollWidth)}, '*');
  }
  window.addEventListener('load', function () {
    [0, 300, 1000, 3000].forEach(function (delay) { setTimeout(report, delay); });
  });
})();
</script>"""


def embed_script():
    """\
    Returns the <script> element that keeps the review status of embedded figures current.
    A page needs it once, however many figures it embeds; including it again is harmless.

    :return: HTML string
    """
    return f"<script>\n{read_resource_text('gofigr.resources', 'embed_status.js')}</script>"


def _format_day(when):
    """Formats a date for the band, e.g. 5 Dec 2026."""
    return f"{when.day} {when.strftime('%b %Y')}"


def get_review(revision):
    """\
    Reads a revision's review status from the server.

    :param revision: a published revision
    :return: dictionary with status, reviewed_by, reviewed_at and status_url, or None if the server \
    does not support review status
    """
    # pylint: disable=protected-access
    response = revision._gf._get(f"revision/{revision.api_id}/review/", throw_exception=False)
    if response.status_code == HTTPStatus.NOT_FOUND:
        return None  # a server from before review status existed
    if response.status_code != HTTPStatus.OK:
        raise RuntimeError(f"Could not read the review status of revision {revision.api_id}: "
                           f"HTTP {response.status_code}")
    return response.json()['review']


def _find_image(revision, watermarked):
    """Picks the image to embed: the wanted watermark state first, in order of format preference."""
    images = [img for img in (revision.image_data or [])
              if str(img.format or '').lower() in IMAGE_MIME_TYPES]
    for wanted in (watermarked, not watermarked):
        for fmt in IMAGE_FORMAT_PREFERENCE:
            for img in images:
                if bool(img.is_watermarked) == wanted and str(img.format).lower() == fmt:
                    return img
    return None


def _find_interactive(revision, watermarked):
    """Picks the interactive (HTML) version of the figure, the wanted watermark state first."""
    documents = [img for img in (revision.image_data or []) if str(img.format or '').lower() == 'html']
    for wanted in (watermarked, not watermarked):
        for doc in documents:
            if bool(doc.is_watermarked) == wanted:
                return doc
    return None


def _interactive_html(document):
    """\
    Returns the element which carries the interactive version of a figure into the report, or None if
    the document is not one we can embed.

    The document travels as inert text: a JSON string in a script element that browsers do not run. Nothing
    is fetched until the report's own script loads it into a frame.
    """
    if document.is_shallow:
        document.fetch()

    text = document.data.decode('utf-8', errors='replace') if isinstance(document.data, bytes) else str(document.data)
    if PLOTLY_MARKER not in text:
        return None  # only Plotly figures for now

    # The ready script has to run before the document's own scripts to see their errors
    head = re.search(r'<head[^>]*>', text, flags=re.IGNORECASE) or re.search(r'<html[^>]*>', text, flags=re.IGNORECASE)
    position = head.end() if head else 0
    text = text[:position] + INTERACTIVE_READY_SCRIPT + text[position:]

    # "<" is written as an escape so that nothing in the document can end the script element early
    payload = json.dumps(text).replace('<', '\\u003c')
    return f'<script type="application/json" data-gofigr-interactive>{payload}</script>'


def _band_html(revision, review, as_of):
    # The date is shown as the report's author saw it (local time); the exact moment is in data-gofigr-as-of.
    link = (f'<a href="{html.escape(revision.revision_url, quote=True)}" target="_blank" rel="noopener" '
            f'style="{LINK_STYLE}">View in GoFigr</a>')
    if review is None or review.get('status') not in STATUS_LABELS:
        return f'<figcaption style="{BAND_STYLE}">{link}</figcaption>'

    status = review['status']
    return (f'<figcaption style="{BAND_STYLE}">'
            f'<span data-gofigr-dot style="{DOT_STYLE.format(color=STATUS_COLORS[status])}"></span>'
            f'<strong data-gofigr-label style="{LABEL_STYLE}">{STATUS_LABELS[status]}</strong>'
            f'<span data-gofigr-detail style="{DETAIL_STYLE}">as of {_format_day(as_of.astimezone())}</span>'
            f'{link}'
            f'</figcaption>')


def _figure_tag(review, status_url, as_of):
    attributes = ['class="gofigr-figure"']
    if review is not None and review.get('status') in STATUS_LABELS:
        attributes.append(f'data-gofigr-status="{review["status"]}"')
        attributes.append(f'data-gofigr-as-of="{as_of.strftime("%Y-%m-%dT%H:%M:%SZ")}"')
        if status_url:
            attributes.append(f'data-gofigr-status-url="{html.escape(status_url, quote=True)}"')
    attributes.append(f'style="{FIGURE_STYLE}"')
    return f'<figure {" ".join(attributes)}>'


def _static_html(image, alt):
    """The part of the figure that shows without any script: the image, or a note where there is none."""
    if image is not None:
        mime_type = IMAGE_MIME_TYPES[str(image.format).lower()]
        return (f'<img data-gofigr-static src="data:{mime_type};base64,{b64encode(image.data).decode("ascii")}" '
                f'alt="{html.escape(alt, quote=True)}" style="{IMAGE_STYLE}">')

    # No static image was published (e.g. Plotly without kaleido): say so where the image would be
    return (f'<div data-gofigr-static role="img" aria-label="{html.escape(alt, quote=True)}" '
            f'style="{PLACEHOLDER_STYLE}">This figure is interactive and needs a network connection '
            f'to load. If it does not appear, open it in GoFigr.</div>')


def embed_html(revision, alt=None, watermarked=True, include_script=True, interactive=True):
    """\
    Returns HTML which embeds a published figure revision in a report, with its review status.

    The result is self-contained: paste it into the body of any HTML page. See the module
    documentation for how it behaves without a network connection.

    :param revision: a published revision, e.g. as returned by Publisher.publish
    :param alt: alternative text for the image. Defaults to the figure's name.
    :param watermarked: whether to embed the watermarked version of the figure if the revision has one
    :param include_script: whether to include the script which refreshes the status and loads the \
    interactive version. A page needs it only once: pass False here and place embed_script() yourself to \
    avoid repeating it for every figure.
    :param interactive: whether to also embed the interactive version of a Plotly figure. It replaces \
    the static image in the reader's browser once it has rendered. Pass False for the static image alone.
    :return: HTML string
    """
    if revision.api_id is None:
        raise ValueError("Only a published revision can be embedded. Publish the figure first.")

    image = _find_image(revision, watermarked)
    document = _find_interactive(revision, watermarked) if interactive else None
    interactive_html = _interactive_html(document) if document is not None else None
    if image is None and interactive_html is None:
        raise ValueError(f"Revision {revision.api_id} has no image that can be embedded "
                         f"(supported formats: {', '.join(sorted(set(IMAGE_MIME_TYPES)))}).")
    if image is not None and image.is_shallow:
        image.fetch()

    review = get_review(revision)
    status_url = (review or {}).get('status_url')
    as_of = datetime.now(timezone.utc)

    if alt is None:
        figure = getattr(revision, 'figure', None)
        alt = getattr(figure, 'name', None) or "Figure"

    parts = [_figure_tag(review, status_url, as_of), _static_html(image, alt)]
    if interactive_html is not None:
        parts.append(interactive_html)
    parts.extend([_band_html(revision, review, as_of), '</figure>'])
    if include_script and (status_url or interactive_html is not None):
        parts.append(embed_script())
    return "\n".join(parts)
