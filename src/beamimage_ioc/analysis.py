"""Real image against virtual image. Only numpy, no EPICS: see tests/test_analysis.py.

Coordinates and sizes are sensor pixels, with the centre of the first pixel at (0, 0), as areaDetector counts them.
"""
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class Gauss:
    """A tilted 2D Gaussian. xy is the correlation of x and y, -1..1 (areaDetector's SigmaXY)."""
    x: float
    y: float
    sx: float
    sy: float
    xy: float

    def valid(self):
        return bool(np.all(np.isfinite([self.x, self.y, self.sx, self.sy, self.xy]))
                    and self.sx > 0 and self.sy > 0 and abs(self.xy) < 1)

    def image(self, gx, gy):
        u, v = (gx - self.x) / self.sx, (gy - self.y) / self.sy
        return np.exp(-(u * u - 2 * self.xy * u * v + v * v) / (2 * (1 - self.xy ** 2)))

    def tilt(self):
        """Angle of the long axis from x, in degrees, -90..90 (y grows downwards, as in the image)."""
        c = self.xy * self.sx * self.sy
        return float(np.degrees(0.5 * np.arctan2(2 * c, self.sx ** 2 - self.sy ** 2)))


class Grid:
    """The reduced image: `binning` x `binning` pixels averaged into one, and the part of it that is looked at."""

    def __init__(self, width, height, binning, aperture=None):
        self.binning, self.nx, self.ny = binning, width // binning, height // binning
        self.x = np.arange(self.nx) * binning + (binning - 1) / 2
        self.y = np.arange(self.ny) * binning + (binning - 1) / 2
        self.gx, self.gy = np.meshgrid(self.x, self.y)
        self.mask = np.ones((self.ny, self.nx), bool)
        if aperture:
            ax, ay, r = aperture
            self.mask = (self.gx - ax) ** 2 + (self.gy - ay) ** 2 <= r ** 2

    def _blocks(self, frame):
        b = self.binning
        return frame[:self.ny * b, :self.nx * b].reshape(self.ny, b, self.nx, b)

    def reduce(self, frame):
        return self._blocks(frame).mean(axis=(1, 3), dtype=float)

    def saturated(self, frame, level):
        """For each reduced pixel, the fraction of its pixels that are at `level` or above."""
        return (self._blocks(frame) >= level).mean(axis=(1, 3))


def background(light):
    """Level and noise of the darker half: right as long as the beam fills less than half of the aperture."""
    level = float(np.median(light))
    low = light[light <= level]
    return level, max(float(np.sqrt(np.mean((low - level) ** 2))), 0.05)


def scale(signal, shape):
    """The brightness that brings `shape` closest to `signal`."""
    s = float((shape * shape).sum())
    return max(0.0, float((signal * shape).sum()) / s) if s > 0 else 0.0


def match(signal, model, noise):
    """0..100: the light the two images share, over all the light of the two. Pixels with only noise don't count."""
    floor = max(4 * noise, 0.02 * float(signal.max(initial=0.0)))
    used = (signal > floor) | (model > floor)
    if not used.any():
        return 0.0
    a, b = np.clip(signal[used], 0, None), model[used]
    return float(100 * np.minimum(a, b).sum() / np.maximum(a, b).sum())


def _start(signal, gx, gy, step):
    """First guess: the pixels above half of the peak."""
    core = signal > 0.5 * np.percentile(signal, 99.98)
    w, x, y = signal[core], gx[core], gy[core]
    mx, my = np.average(x, weights=w), np.average(y, weights=w)
    sx, sy = (max(1.5 * np.sqrt(np.average((a - m) ** 2, weights=w)), step / 2) for a, m in ((x, mx), (y, my)))
    return np.array([w.max(), mx, my, np.log(sx), np.log(sy), 0.0, 0.0])


def fit(signal, gx, gy, step, iterations=60):
    """Least squares fit (Levenberg-Marquardt) of a tilted Gaussian on a flat background. None if it fails."""
    if signal.size < 20 or not signal.max() > 0:
        return None
    p = _start(signal, gx, gy, step)

    def model(p, jacobian=False):
        a, x, y, sx, sy, r, c = p[0], p[1], p[2], np.exp(p[3]), np.exp(p[4]), np.tanh(p[5]), p[6]
        u, v, q = (gx - x) / sx, (gy - y) / sy, 1 - r * r
        e = np.exp(-(u * u - 2 * r * u * v + v * v) / (2 * q))
        if not jacobian:
            return a * e + c
        g, du, dv = a * e, (u - r * v) / q, (v - r * u) / q
        dr = u * v / q - r * (u * u - 2 * r * u * v + v * v) / q ** 2
        return a * e + c, np.stack([e, g * du / sx, g * dv / sy, g * du * u, g * dv * v, g * dr * q, np.ones_like(e)])

    damping, cost = 1e-3, np.inf
    with np.errstate(all="ignore"):
        for _ in range(iterations):
            m, j = model(p, True)
            res = signal - m
            cost = float(res @ res)
            h, g = j @ j.T, j @ res
            while damping < 1e8:
                try:
                    new = p + np.linalg.solve(h + damping * np.diag(np.diag(h) + 1e-12), g)
                except np.linalg.LinAlgError:
                    return None
                c = float(np.sum((signal - model(new)) ** 2))
                if np.isfinite(c) and c <= cost:
                    break
                damping *= 10
            else:
                break
            done = cost - c <= 1e-7 * cost
            p, damping = new, max(damping / 10, 1e-9)
            if done:
                break
    out = Gauss(float(p[1]), float(p[2]), float(np.exp(p[3])), float(np.exp(p[4])), float(np.tanh(p[5])))
    inside = gx.min() <= out.x <= gx.max() and gy.min() <= out.y <= gy.max()
    size = max(np.ptp(gx), np.ptp(gy))
    return out if out.valid() and p[0] > 0 and inside and max(out.sx, out.sy) < size else None


@dataclass
class Result:
    real: np.ndarray            # reduced image without background, 0 outside the aperture
    noise: float
    peak: float
    light: float                # sum over the sensor pixels looked at
    beam: bool
    saturated: float
    models: dict                # name: Gauss
    images: dict                # name: virtual image
    match: dict                 # name: 0..100


def analyse(frame, grid, camera=None, dark=None, saturation=255, min_signal=8.0):
    """camera: the Gauss of the camera's own statistics. dark: a reduced image to subtract.

    Saturated pixels are left out of the fit, and the virtual images are cut where the camera saturates.
    """
    reduced, m = grid.reduce(frame), grid.mask
    full = grid.saturated(frame, saturation)
    top = saturation - (dark if dark is not None else 0.0)
    good = m & (full == 0)
    if dark is not None:
        reduced = reduced - dark
    level, noise = background(reduced[m])
    real = np.where(m, reduced - level, 0.0)
    signal = real[m]
    peak = float(np.percentile(signal, 99.98))
    beam = peak > max(min_signal, 6 * noise)
    models = {"CAM": camera} if camera and camera.valid() else {}
    if beam:
        found = fit(real[good], grid.gx[good], grid.gy[good], grid.binning)
        if found:
            models["FIT"] = found
    images, matches = {}, {}
    for name, g in models.items():
        shape = g.image(grid.gx, grid.gy) * m
        images[name] = np.minimum(shape * scale(real[good], shape[good]), np.maximum(top - level, 0)) * m
        matches[name] = match(signal, images[name][m], noise) if beam else 0.0
    return Result(real, noise, peak, float(signal.sum()) * grid.binning ** 2, beam,
                  float(full[m].mean()), models, images, matches)
