from io import BytesIO

import pytest
from PIL import Image, ImageDraw

from freefall.privacy import box_around, check, lit_outside


def jpeg(draw):
    im = Image.new("RGB", (400, 300), "black")
    draw(ImageDraw.Draw(im))
    b = BytesIO()
    im.save(b, "JPEG", quality=90)
    return b.getvalue()


def app_only(d):
    d.rectangle((250, 150, 380, 280), fill="white")  # the target app's window


def whole_screen(d):
    app_only(d)
    d.rectangle((0, 0, 200, 120), fill="#3366cc")  # another app


def test_target_app_only_passes():
    box = box_around([(260, 160, 100, 20), (260, 240, 40, 20)], 20, 20)
    assert lit_outside(jpeg(app_only), box) < 0.01
    check(jpeg(app_only), box)


def test_other_apps_in_frame_fail():
    box = box_around([(260, 160, 100, 20), (260, 240, 40, 20)], 20, 20)
    assert lit_outside(jpeg(whole_screen), box) > 0.1
    with pytest.raises(RuntimeError):
        check(jpeg(whole_screen), box)
