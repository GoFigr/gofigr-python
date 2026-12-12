"""\
Copyright (c) 2026, Flagstaff Solutions, LLC
All rights reserved.

The watermark strip under interactive Plotly figures.

"""
import io
from base64 import b64decode

import PIL.Image
import plotly.graph_objects as go
import pytest

from gofigr.backends.plotly import PlotlyBackend, WATERMARK_FONT_SIZE
from gofigr.watermarks import DefaultWatermark

URL = "https://gofigr.io/r/QDR6Lpb80"


@pytest.fixture
def rev(mock_gf):
    revision = mock_gf.Revision(api_id="7372fc16-ee27-4293-b6ba-5c15f7e5d3c2")
    revision._short_id = "QDR6Lpb80"
    return revision


@pytest.fixture
def fig():
    return go.Figure(go.Bar(x=list("ABC"), y=[3, 1, 4]))


def watermarked(fig, rev, watermark=None, **kwargs):
    return PlotlyBackend().add_interactive_watermark(fig, rev, watermark or DefaultWatermark(), **kwargs)


def strip(wfig):
    """The strip's annotation and image."""
    assert len(wfig.layout.annotations) == 1
    assert len(wfig.layout.images) <= 1
    return wfig.layout.annotations[0], (wfig.layout.images[0] if wfig.layout.images else None)


def qr_image(image):
    return PIL.Image.open(io.BytesIO(b64decode(image.source.split(",", 1)[1])))


def left_padding(img):
    """Width of the fully transparent columns on the left of an image."""
    return img.getchannel("A").getbbox()[0]


class TestStrip:
    def test_same_content_as_the_static_watermark(self, fig, rev):
        text, image = strip(watermarked(fig, rev))
        # The short URL, as on static images, and still a link
        assert text.text == f"<a href='{URL}'>{URL}</a>"
        assert "monospace" in text.font.family
        assert text.font.size == WATERMARK_FONT_SIZE
        assert image is not None and image.source.startswith("data:image/png;base64,")

    def test_original_figure_is_untouched(self, fig, rev):
        before = fig.to_dict()
        watermarked(fig, rev)
        assert fig.to_dict() == before

    def test_margins_are_kept_and_only_the_bottom_grows(self, rev):
        fig = go.Figure(go.Bar(x=list("AB"), y=[1, 2])).update_layout(
            width=520, height=320, margin=dict(l=40, r=20, t=50, b=40))
        wfig = watermarked(fig, rev)
        added = wfig.layout.height - 320

        assert added > 0
        assert (wfig.layout.margin.l, wfig.layout.margin.r, wfig.layout.margin.t) == (40, 20, 50)
        assert wfig.layout.margin.b == 40 + added
        assert wfig.layout.width == 520
        # ...so the plot area itself keeps its height
        assert wfig.layout.height - wfig.layout.margin.t - wfig.layout.margin.b == 320 - 50 - 40

    def test_plotly_defaults_are_assumed_where_the_figure_sets_nothing(self, fig, rev):
        wfig = watermarked(fig, rev)
        added = wfig.layout.height - 450
        assert added > 0
        assert wfig.layout.margin.t == 100
        assert wfig.layout.margin.b == 80 + added
        assert wfig.layout.margin.l is None and wfig.layout.margin.r is None

    def test_strip_sits_below_the_plot_centered_as_a_group(self, fig, rev):
        text, image = strip(watermarked(fig, rev))
        for part in (text, image):
            assert (part.xref, part.yref) == ("paper", "paper")
            assert part.x == 0.5
            assert part.yanchor == "middle"
        assert text.y == image.y < 0          # below the plot area
        assert text.y < -80 / (450 - 180)     # ...and below the original bottom margin
        assert text.xanchor == "right" and image.xanchor == "left"

        # Text ends where the (padded) QR code begins, and the pair is centered on x=0.5:
        # the text reaches `xshift` past the middle, the QR code starts a gap after that.
        qr = qr_image(image)
        scale = qr.height / (image.sizey * (450 - 180))
        qr_width = (qr.width - left_padding(qr)) / scale
        text_width = len(URL) * 0.6 * WATERMARK_FONT_SIZE
        gap = left_padding(qr) / scale - text.xshift
        assert gap == pytest.approx(10, abs=1)
        assert text.xshift == pytest.approx((text_width - gap - qr_width) / 2, abs=1)

    def test_without_qr_code(self, fig, rev):
        text, image = strip(watermarked(fig, rev, DefaultWatermark(show_qr_code=False)))
        assert image is None
        assert URL in text.text
        assert text.xshift == pytest.approx(len(URL) * 0.6 * WATERMARK_FONT_SIZE / 2)  # text alone, centered

    def test_revision_without_an_id(self, fig, mock_gf):
        class NoUrl:  # pylint: disable=too-few-public-methods
            show_qr_code = True

            @staticmethod
            def get_url(revision):
                raise AttributeError("no id yet")

        text, image = strip(watermarked(fig, mock_gf.Revision(), NoUrl()))
        assert text.text == "GoFigr link unavailable"
        assert image is None

    def test_renders_to_html(self, fig, rev):
        html = PlotlyBackend().figure_to_html(watermarked(fig, rev))
        assert "QDR6Lpb80" in html  # slashes in the URL are escaped in the figure JSON
        assert "data:image\\/png;base64," in html or "data:image/png;base64," in html


class TestOffset:
    def test_down(self, fig, rev):
        base, moved = watermarked(fig, rev), watermarked(fig, rev, offset=40)
        assert moved.layout.height == base.layout.height + 40
        assert moved.layout.margin.b == base.layout.margin.b + 40
        plot_height = 450 - 180
        for part, base_part in zip(strip(moved), strip(base)):
            assert part.y == pytest.approx(base_part.y - 40 / plot_height)
            assert part.x == base_part.x
        assert strip(moved)[0].xshift == strip(base)[0].xshift

    def test_right_and_down(self, fig, rev):
        base, moved = watermarked(fig, rev), watermarked(fig, rev, offset=(120, 40))
        assert moved.layout.height == base.layout.height + 40
        assert strip(moved)[0].xshift == strip(base)[0].xshift + 120
        # The QR code moves with the text: its padding grows by the same amount
        scale = qr_image(strip(base)[1]).height / (strip(base)[1].sizey * (450 - 180))
        shift = left_padding(qr_image(strip(moved)[1])) - left_padding(qr_image(strip(base)[1]))
        assert shift / scale == pytest.approx(120, abs=1)

    def test_up_does_not_shrink_the_figure(self, fig, rev):
        base, moved = watermarked(fig, rev), watermarked(fig, rev, offset=-20)
        assert moved.layout.height == base.layout.height
        assert strip(moved)[0].y > strip(base)[0].y

    def test_far_left_is_capped_for_the_qr_code(self, fig, rev):
        _, image = strip(watermarked(fig, rev, offset=(-1000, 0)))
        assert left_padding(qr_image(image)) == 0

    def test_from_the_figure_itself(self, fig, rev):
        """layout.meta carries the offset to figures that are published automatically."""
        fig.update_layout(meta={"gofigr": {"watermark_offset": 40}, "mine": 1})
        assert watermarked(fig, rev).layout.height == 450 + 40 + (watermarked(go.Figure(fig.data), rev).layout.height - 450)

        fig.update_layout(meta={"gofigr": {"watermark_offset": [120, 40]}})
        assert strip(watermarked(fig, rev))[0].xshift == strip(watermarked(go.Figure(fig.data), rev))[0].xshift + 120

    def test_argument_wins_over_the_figure(self, fig, rev):
        fig.update_layout(meta={"gofigr": {"watermark_offset": 40}})
        assert watermarked(fig, rev, offset=0).layout.height == watermarked(go.Figure(fig.data), rev).layout.height

    @pytest.mark.parametrize("meta", [None, "a note", {"other": 1}, {"gofigr": "x"}, {"gofigr": {}}])
    def test_unrelated_meta_is_ignored(self, fig, rev, meta):
        base = watermarked(fig, rev).layout.height
        fig.update_layout(meta=meta)
        assert watermarked(fig, rev).layout.height == base


class TestWatermarkUrl:
    def test_static_and_interactive_share_the_url(self, rev):
        assert DefaultWatermark.get_url(rev) == URL

    def test_falls_back_to_the_api_id(self, mock_gf):
        revision = mock_gf.Revision(api_id="7372fc16-ee27-4293-b6ba-5c15f7e5d3c2")
        assert DefaultWatermark.get_url(revision) == "https://gofigr.io/r/7372fc16-ee27-4293-b6ba-5c15f7e5d3c2"
