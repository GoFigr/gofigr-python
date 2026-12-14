"""\
Copyright (c) 2026, Flagstaff Solutions, LLC
All rights reserved.

"""
import json
import re
from base64 import b64encode
from http import HTTPStatus
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from gofigr.embed import embed_html, embed_script, get_review

DATA_DIR = Path(__file__).parent / "data"
REVISION_ID = "7372fc16-ee27-4293-b6ba-5c15f7e5d3c2"
STATUS_URL = "https://api.example/api/embed/v1/status/k1.abc.def"


def make_response(status_code, review=None):
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = {'review': review, 'history': []}
    return response


def make_review(status='unchecked', status_url=STATUS_URL):
    return {'status': status, 'reviewed_by': None, 'reviewed_at': None, 'status_url': status_url}


@pytest.fixture
def png_bytes():
    with open(DATA_DIR / 'plot.png', 'rb') as f:
        return f.read()


@pytest.fixture
def gf(mock_gf):
    mock_gf._get = MagicMock(return_value=make_response(HTTPStatus.OK, make_review()))
    return mock_gf


@pytest.fixture
def revision(gf, png_bytes):
    rev = gf.Revision(api_id=REVISION_ID)
    rev.figure = gf.Figure(name='Volcano <plot> & "friends"')
    rev.data = [gf.ImageData(name='figure', format='png', data=png_bytes, is_watermarked=False),
                gf.ImageData(name='figure', format='png', data=b'watermarked-' + png_bytes, is_watermarked=True),
                gf.ImageData(name='figure', format='eps', data=b'%!PS', is_watermarked=True),
                gf.CodeData(name='code', language='python', contents='print(1)')]
    return rev


class TestEmbedHtml:
    def test_figure_is_embedded_statically(self, revision, png_bytes):
        html = embed_html(revision)
        # The watermarked image is embedded in full: nothing has to be fetched to show the figure
        assert f'src="data:image/png;base64,{b64encode(b"watermarked-" + png_bytes).decode()}"' in html
        assert not re.search(r'<img[^>]+src="https?:', html)
        assert html.startswith('<figure class="gofigr-figure"')

    def test_unwatermarked(self, revision, png_bytes):
        html = embed_html(revision, watermarked=False)
        assert f'src="data:image/png;base64,{b64encode(png_bytes).decode()}"' in html

    def test_falls_back_to_the_other_watermark_state(self, revision, png_bytes):
        revision.data = [dat for dat in revision.data if not getattr(dat, 'is_watermarked', False)]
        html = embed_html(revision, watermarked=True)
        assert f'src="data:image/png;base64,{b64encode(png_bytes).decode()}"' in html

    def test_band_carries_status_as_published(self, revision, gf):
        html = embed_html(revision)
        assert 'data-gofigr-status="unchecked"' in html
        assert '<strong data-gofigr-label style="font-weight:600">Unchecked</strong>' in html
        assert re.search(r'<span data-gofigr-detail[^>]*>as of \d{1,2} [A-Z][a-z]{2} \d{4}</span>', html)
        assert f'href="http://localhost/r/{REVISION_ID}"' in html
        gf._get.assert_called_once_with(f"revision/{REVISION_ID}/review/", throw_exception=False)

    @pytest.mark.parametrize("status,label,color", [("approved", "Approved", "#1a7f37"),
                                                    ("revoked", "Approval revoked", "#cf222e")])
    def test_other_statuses(self, revision, gf, status, label, color):
        gf._get.return_value = make_response(HTTPStatus.OK, make_review(status))
        html = embed_html(revision)
        assert f'data-gofigr-status="{status}"' in html
        assert f'>{label}</strong>' in html
        assert f'background:{color}' in html

    def test_live_status(self, revision):
        html = embed_html(revision)
        assert f'data-gofigr-status-url="{STATUS_URL}"' in html
        assert html.count('<script>') == 1
        assert 'data-gofigr-status-url' in embed_script()

    def test_script_can_be_left_out(self, revision):
        html = embed_html(revision, include_script=False)
        assert '<script' not in html
        assert f'data-gofigr-status-url="{STATUS_URL}"' in html

    def test_server_without_status_links(self, revision, gf):
        """The server reports a status but issues no link: the band is static and there is nothing to refresh."""
        gf._get.return_value = make_response(HTTPStatus.OK, make_review('approved', status_url=None))
        html = embed_html(revision)
        assert '>Approved</strong>' in html
        assert 'data-gofigr-status-url' not in html
        assert '<script' not in html

    def test_server_without_review(self, revision, gf):
        """A server from before review status existed: the figure and the link, no status."""
        gf._get.return_value = make_response(HTTPStatus.NOT_FOUND)
        html = embed_html(revision)
        assert 'data:image/png;base64,' in html
        assert 'View in GoFigr' in html
        assert 'data-gofigr-status' not in html
        assert 'data-gofigr-label' not in html
        assert '<script' not in html

    def test_unknown_status_is_not_guessed(self, revision, gf):
        gf._get.return_value = make_response(HTTPStatus.OK, make_review('under_investigation'))
        html = embed_html(revision)
        assert 'data-gofigr-label' not in html
        assert 'View in GoFigr' in html

    def test_server_error_is_raised(self, revision, gf):
        gf._get.return_value = make_response(HTTPStatus.FORBIDDEN)
        with pytest.raises(RuntimeError, match="HTTP 403"):
            embed_html(revision)

    def test_text_is_escaped(self, revision, gf):
        gf._get.return_value = make_response(HTTPStatus.OK, make_review(status_url='https://x/"><script>alert(1)</script>'))
        html = embed_html(revision, include_script=False)
        assert 'alt="Volcano &lt;plot&gt; &amp; &quot;friends&quot;"' in html
        assert '<script>alert(1)' not in html

        html = embed_html(revision, alt='A "quoted" <alt>', include_script=False)
        assert 'alt="A &quot;quoted&quot; &lt;alt&gt;"' in html

    def test_shallow_image_is_fetched(self, revision, gf, png_bytes):
        shallow = gf.ImageData(api_id="11111111-2222-3333-4444-555555555555", name='figure', format='png',
                               is_watermarked=True)
        assert shallow.is_shallow

        def fetch():
            shallow.data = png_bytes
            return shallow
        shallow.fetch = MagicMock(side_effect=fetch)
        revision.data = [shallow]

        html = embed_html(revision)
        shallow.fetch.assert_called_once()
        assert b64encode(png_bytes).decode() in html

    def test_unpublished_revision(self, gf):
        with pytest.raises(ValueError, match="published"):
            embed_html(gf.Revision())

    def test_no_embeddable_image(self, revision):
        revision.data = [dat for dat in revision.data if getattr(dat, 'format', None) == 'eps']
        with pytest.raises(ValueError, match="no image"):
            embed_html(revision)

    def test_method_on_revision(self, revision):
        assert revision.embed_html(include_script=False) == embed_html(revision, include_script=False)


PLOTLY_HTML = ('<html>\n<head><meta charset="utf-8" /></head>\n<body>\n<div>'
               '<script src="https://cdn.plot.ly/plotly-3.0.0.min.js"></script>'
               '<div id="abc" class="plotly-graph-div" style="height:100%; width:100%;"></div>'
               '<script type="text/javascript">Plotly.newPlot("abc", [{"x": [1, 2], "name": "</script><b>"}])</script>'
               '</div>\n</body>\n</html>')


def interactive_payload(html):
    """Extracts the interactive document from an embed, the way a browser would read it."""
    elements = re.findall(r'<script type="application/json" data-gofigr-interactive>(.*?)</script>', html, flags=re.S)
    assert len(elements) == 1
    return json.loads(elements[0])


@pytest.fixture
def plotly_revision(revision, gf):
    revision.data = revision.data + [
        gf.ImageData(name='figure', format='html', data=PLOTLY_HTML.encode(), is_watermarked=False),
        gf.ImageData(name='figure', format='html', data=PLOTLY_HTML.replace('abc', 'marked').encode(),
                     is_watermarked=True)]
    return revision


class TestInteractive:
    def test_static_image_stays_and_interactive_version_rides_along(self, plotly_revision, png_bytes):
        html = embed_html(plotly_revision)
        # The static image is still there, and it is what shows until the interactive version has rendered
        assert f'<img data-gofigr-static src="data:image/png;base64,{b64encode(b"watermarked-" + png_bytes).decode()}"' in html
        assert 'Plotly.newPlot("marked"' in interactive_payload(html)
        assert html.count('<script>') == 1  # the report's script; the document itself is inert

    def test_nothing_is_fetched_by_the_markup_itself(self, plotly_revision):
        """The document is text inside a script element browsers do not run: no frame, no CDN request."""
        html = embed_html(plotly_revision, include_script=False)
        assert '<iframe' not in html
        assert 'src="https://cdn.plot.ly' not in html
        assert '<script' in html and '<script>' not in html

    def test_document_cannot_break_out_of_its_element(self, plotly_revision):
        html = embed_html(plotly_revision, include_script=False)
        element = re.search(r'<script type="application/json" data-gofigr-interactive>(.*?)</script>', html, flags=re.S)
        assert '<' not in element.group(1)
        # ...and it comes back out exactly as published, plus the ready script
        assert '"name": "</script><b>"' in interactive_payload(html)

    def test_ready_script_runs_first(self, plotly_revision):
        document = interactive_payload(embed_html(plotly_revision))
        assert document.index("interactive-ready") < document.index("cdn.plot.ly")
        assert document.startswith('<html>\n<head><style>html, body { margin: 0; }</style><script>')
        assert "'.no-webgl'" in document  # a plot that could not draw is not reported as ready

    def test_ready_script_without_head(self, plotly_revision, gf):
        plotly_revision.data = [gf.ImageData(name='figure', format='html', is_watermarked=True,
                                             data=b'<div class="plotly-graph-div"></div><script>Plotly.newPlot()</script>')]
        document = interactive_payload(embed_html(plotly_revision))
        assert document.startswith('<style>')
        assert "interactive-ready" in document

    def test_watermark_choice_applies_to_interactive_version(self, plotly_revision):
        assert 'Plotly.newPlot("abc"' in interactive_payload(embed_html(plotly_revision, watermarked=False))

    def test_can_be_turned_off(self, plotly_revision):
        html = embed_html(plotly_revision, interactive=False, include_script=False)
        assert 'data-gofigr-interactive' not in html
        assert 'data:image/png;base64,' in html

    def test_without_static_image(self, plotly_revision):
        """Plotly without a static export: a note stands where the image would be."""
        plotly_revision.data = [dat for dat in plotly_revision.data if getattr(dat, 'format', None) == 'html']
        html = embed_html(plotly_revision, alt='Dose "response"')
        assert '<img' not in html
        assert '<div data-gofigr-static role="img" aria-label="Dose &quot;response&quot;"' in html
        assert 'needs a network connection' in html
        assert 'Plotly.newPlot' in interactive_payload(html)

        with pytest.raises(ValueError, match="no image"):
            embed_html(plotly_revision, interactive=False)

    def test_script_is_included_for_interactive_even_without_status_link(self, plotly_revision, gf):
        gf._get.return_value = make_response(HTTPStatus.NOT_FOUND)
        html = embed_html(plotly_revision)
        assert html.count('<script>') == 1
        assert 'data-gofigr-interactive' in html

    def test_other_interactive_documents_are_left_out(self, plotly_revision, gf):
        """Only Plotly for now: anything else keeps its static image."""
        plotly_revision.data = [dat for dat in plotly_revision.data if getattr(dat, 'format', None) != 'html']
        plotly_revision.data.append(gf.ImageData(name='figure', format='html', is_watermarked=True,
                                                 data=b'<html><body><script>$3Dmol.createViewer()</script></body></html>'))
        html = embed_html(plotly_revision, include_script=False)
        assert 'data-gofigr-interactive' not in html
        assert 'data:image/png;base64,' in html

    def test_shallow_document_is_fetched(self, plotly_revision, gf):
        shallow = gf.ImageData(api_id="11111111-2222-3333-4444-555555555555", name='figure', format='html',
                               is_watermarked=True)

        def fetch():
            shallow.data = PLOTLY_HTML.encode()
            return shallow
        shallow.fetch = MagicMock(side_effect=fetch)
        plotly_revision.data = [dat for dat in plotly_revision.data if getattr(dat, 'format', None) != 'html']
        plotly_revision.data.append(shallow)

        assert 'Plotly.newPlot' in interactive_payload(embed_html(plotly_revision))
        shallow.fetch.assert_called_once()

    def test_script_handles_interactive_figures(self):
        script = embed_script()
        assert 'data-gofigr-interactive' in script
        assert "sandbox" in script and "allow-same-origin" not in script.replace("No allow-same-origin", "")


class TestGetReview:
    def test_review(self, revision, gf):
        gf._get.return_value = make_response(HTTPStatus.OK, make_review('approved'))
        assert get_review(revision)['status'] == 'approved'

    def test_old_server(self, revision, gf):
        gf._get.return_value = make_response(HTTPStatus.NOT_FOUND)
        assert get_review(revision) is None
