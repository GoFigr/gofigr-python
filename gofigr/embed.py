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

"""
import html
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


def embed_html(revision, alt=None, watermarked=True, include_script=True):
    """\
    Returns HTML which embeds a published figure revision in a report, with its review status.

    The result is self-contained: paste it into the body of any HTML page. See the module
    documentation for how it behaves without a network connection.

    :param revision: a published revision, e.g. as returned by Publisher.publish
    :param alt: alternative text for the image. Defaults to the figure's name.
    :param watermarked: whether to embed the watermarked image if the revision has one
    :param include_script: whether to include the script which refreshes the status. A page needs it \
    only once: pass False here and place embed_script() yourself to avoid repeating it for every figure.
    :return: HTML string
    """
    if revision.api_id is None:
        raise ValueError("Only a published revision can be embedded. Publish the figure first.")

    image = _find_image(revision, watermarked)
    if image is None:
        raise ValueError(f"Revision {revision.api_id} has no image that can be embedded "
                         f"(supported formats: {', '.join(sorted(set(IMAGE_MIME_TYPES)))}).")
    if image.is_shallow:
        image.fetch()

    review = get_review(revision)
    status_url = (review or {}).get('status_url')
    as_of = datetime.now(timezone.utc)

    if alt is None:
        figure = getattr(revision, 'figure', None)
        alt = getattr(figure, 'name', None) or "Figure"

    attributes = ['class="gofigr-figure"']
    if review is not None and review.get('status') in STATUS_LABELS:
        attributes.append(f'data-gofigr-status="{review["status"]}"')
        attributes.append(f'data-gofigr-as-of="{as_of.strftime("%Y-%m-%dT%H:%M:%SZ")}"')
        if status_url:
            attributes.append(f'data-gofigr-status-url="{html.escape(status_url, quote=True)}"')
    attributes.append(f'style="{FIGURE_STYLE}"')

    mime_type = IMAGE_MIME_TYPES[str(image.format).lower()]
    parts = [f'<figure {" ".join(attributes)}>',
             f'<img src="data:{mime_type};base64,{b64encode(image.data).decode("ascii")}" '
             f'alt="{html.escape(alt, quote=True)}" style="{IMAGE_STYLE}">',
             _band_html(revision, review, as_of),
             '</figure>']
    if include_script and status_url:
        parts.append(embed_script())
    return "\n".join(parts)
