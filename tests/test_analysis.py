import numpy as np
import pytest

from beamimage_ioc.analysis import Gauss, Grid, analyse

W, H = 960, 600
GRID = Grid(W, H, 4, aperture=(480, 300, 260))
GY, GX = np.mgrid[:H, :W]
RNG = np.random.default_rng(1)


def frame(*spots, level=3.0, noise=1.0, ring=False):
    """spots: (brightness, Gauss)."""
    im = level + RNG.normal(0, noise, (H, W))
    for a, g in spots:
        im += a * g.image(GX, GY)
    if ring:
        d = np.hypot(GX - 480, GY - 300)
        im[(d > 275) & (d < 280)] = 255
    return np.clip(np.round(im), 0, 255).astype(np.uint8)


BEAM = Gauss(520.0, 280.0, 45.0, 25.0, 0.4)


def test_the_fit_finds_the_beam_and_the_images_match():
    r = analyse(frame((150, BEAM)), GRID, camera=BEAM)
    f = r.models["FIT"]
    assert (f.x, f.y, f.sx, f.sy) == pytest.approx((520, 280, 45, 25), abs=0.5) and f.xy == pytest.approx(0.4, abs=0.02)
    assert r.beam and r.match["FIT"] > 95 and r.match["CAM"] > 95 and r.saturated == 0
    assert r.light == pytest.approx(150 * 2 * np.pi * 45 * 25 * np.sqrt(1 - 0.16), rel=0.03)


def test_light_outside_the_aperture_is_ignored():
    r = analyse(frame((150, BEAM), ring=True), GRID)
    assert r.saturated == 0 and r.match["FIT"] > 95 and r.models["FIT"].sx == pytest.approx(45, abs=0.5)


def test_wrong_camera_statistics_give_a_low_match():
    """Sigmas of the whole sensor, pulled by the light around the screen."""
    r = analyse(frame((150, BEAM)), GRID, camera=Gauss(480, 300, 180, 130, 0.0))
    assert r.match["CAM"] < 40 < 95 < r.match["FIT"]


def test_two_spots_and_halo_lower_the_match():
    two = analyse(frame((150, Gauss(400, 300, 20, 20, 0)), (150, Gauss(560, 300, 20, 20, 0))), GRID)
    halo = analyse(frame((120, Gauss(480, 300, 15, 15, 0)), (40, Gauss(480, 300, 60, 60, 0))), GRID)
    assert two.match.get("FIT", 0) < 70 and halo.match["FIT"] < 85


@pytest.mark.parametrize("noise", [0.0, 1.0, 3.0])
def test_no_beam(noise):
    r = analyse(frame(noise=noise), GRID, camera=BEAM)
    assert not r.beam and "FIT" not in r.models and r.match["CAM"] == 0


def test_saturated_pixels_are_counted():
    r = analyse(frame((600, BEAM)), GRID)
    assert 0.02 < r.saturated < 0.2


def test_a_saturated_beam_is_fitted_on_its_sides():
    """A flat top would make the beam look wider."""
    r = analyse(frame((600, BEAM)), GRID)
    f = r.models["FIT"]
    assert (f.x, f.y, f.sx, f.sy) == pytest.approx((520, 280, 45, 25), abs=0.5)
    assert r.match["FIT"] > 95 and r.images["FIT"].max() < 255


def test_a_dark_image_removes_fixed_light():
    lamp = Gauss(300, 400, 30, 30, 0)
    dark = GRID.reduce(frame((80, lamp)))
    r = analyse(frame((80, lamp), (150, BEAM)), GRID, dark=dark)
    assert r.match["FIT"] > 93 and r.models["FIT"].x == pytest.approx(520, abs=1)


def test_tilt():
    assert Gauss(0, 0, 10, 10, 0.5).tilt() == pytest.approx(45) and Gauss(0, 0, 20, 10, 0).tilt() == pytest.approx(0)
    assert Gauss(0, 0, 10, 20, 0).tilt() == pytest.approx(90)


def test_small_beam_of_two_pixels():
    r = analyse(frame((200, Gauss(480, 300, 5, 5, 0))), GRID)
    assert r.models["FIT"].sx == pytest.approx(5, abs=0.6)
