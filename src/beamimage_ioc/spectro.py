"""Spectrometer: a screen after a dipole measures the beam's energy, and the dipole alone can bring the spot to the centre.

Configured per screen (``spectrometer`` in the device), all of it explicit so that any dipole and screen can be used:

- the dipole: one of the screen's ``elements`` (its readback gives the reference energy, its setpoint is moved);
- its calibration: the field integral against current, ``int_b = k * I`` with ``k`` given, or from a measured table
  (``current``, ``int_b``) as the mean of int_b / I (``method: ratio``, as ELI's calculation IOC) or interpolated
  (``method: interp``, for a magnet that saturates);
- the bending angle; the particle's mass; the constant c (299.792458 MeV/c per T m, 300 to match a rounded formula);
- on the screen: the centre ``x0`` (where the reference trajectory lands) and the ``dispersion``: how far the spot
  moves for a relative momentum change of 1 (100 %), signed, in the units of FIT:X (px when not calibrated).

From the dipole's readback: the reference momentum p0 = c * int_b / angle, and its kinetic energy E0. From the spot:

    delta  = (x - x0) / dispersion          relative momentum deviation of the beam from the reference
    p      = p0 * (1 + delta),  E = sqrt(p^2 + m^2) - m
    peak   = the same with x at the maximum of the X profile (the most frequent energy, not the mean)
    spread = sigma_delta = sqrt(sigma_x^2 - sigma0^2) / |dispersion|, as rms of E: (p / E_total) * p * sigma_delta

sigma0 is the size the spot would have with no energy spread (betatron size, optional). CENTER moves only the dipole,
in steps of at most MAX_STEP, until the spot is within TOL of x0: the current that centres it keeps int_b
proportional to the beam's momentum. It starts from the dipole's current value: with no light on the screen (the
dipole far from the beam's momentum, even at 0 A with the screen off the beam path) it first searches, raising the
dipole by SEARCH_STEP (``search_step``, default max_step) after each SETTLE towards its ``max``, until a spot appears;
none up to the max: it stops and puts the dipole back. Everything that blocks a scan blocks it, a fault stops it and puts the dipole
back; it needs scan_enable, and never runs with a scan.
"""
import math
import threading
import time

import numpy as np
from softioc import builder

NAN = float("nan")
NO_LIGHT, SATURATED, LIGHT = 4, 5, 6   # screen STATUS (ioc.STATES): a saturated spot still has a usable position
STATES = ("IDLE", "RUNNING", "DONE", "STOPPED", "FAILED")
IDLE, RUNNING, DONE, STOPPED, FAILED = range(5)


class SpectroError(Exception):
    pass


class Calibration:
    """Field integral [T m] against current [A] of a dipole, and the momentum it bends by an angle."""

    def __init__(self, spec):
        spec = dict(spec or {})
        cal = dict(spec.get("calibration") or {})
        self.angle = math.radians(float(spec.get("angle_deg", 0)))
        if not self.angle:
            raise ValueError("spectrometer: angle_deg is needed")
        self.mass = float(spec.get("mass_mev", 0.51099895))
        self.c = float(spec.get("c", 299.792458))      # MeV/c per T m
        self.method = cal.get("method", "ratio")
        if "k" in cal:
            self.k, self.method = float(cal["k"]), "ratio"
        else:
            i = np.asarray(cal.get("current") or [], float)
            b = np.asarray(cal.get("int_b") or [], float)
            if len(i) < 2 or len(i) != len(b) or np.any(i == 0):
                raise ValueError("spectrometer: calibration needs k, or current and int_b of the same length (no 0 A)")
            self.k = float(np.mean(b / i))
            if self.method == "interp":     # measured up and down: one value per current, the mean of the two
                currents = np.unique(np.abs(i))
                self.table = (np.concatenate([[0.0], currents]),
                              np.concatenate([[0.0], [np.mean(np.abs(b[np.abs(i) == c])) for c in currents]]))
                if np.any(np.diff(self.table[1]) <= 0):
                    raise ValueError("spectrometer: int_b must grow with the current for method interp")
            elif self.method != "ratio":
                raise ValueError(f"spectrometer: method {self.method!r}: ratio or interp")

    def int_b(self, current):
        if self.method == "interp":
            return math.copysign(float(np.interp(abs(current), *self.table)), current)
        return self.k * current

    def current(self, int_b):
        """The current giving this field integral."""
        if self.method == "interp":
            return math.copysign(float(np.interp(abs(int_b), self.table[1], self.table[0])), int_b)
        return int_b / self.k

    def momentum(self, current):
        """MeV/c of the particle the dipole bends by the angle (the reference trajectory)."""
        return self.c * self.int_b(current) / self.angle

    def kinetic(self, p):
        return math.sqrt(p * p + self.mass ** 2) - self.mass


class Spectrometer:
    """<screen>:SPEC:*, for a screen with a ``spectrometer`` configuration."""

    def __init__(self, screen, scan, channels, ioc):
        spec = dict(screen.conf.spectrometer)
        self.screen, self.scan, self.channels, self.ioc = screen, scan, channels, ioc
        self.cal = Calibration(spec)
        name = spec.get("dipole")
        self.dipole = next((e for e in screen.elements if e.name == name), None)
        if self.dipole is None:
            raise ValueError(f"{screen.name}: spectrometer dipole {name!r} is not one of its elements")
        if "x0" not in spec or not float(spec.get("dispersion", 0)):
            raise ValueError(f"{screen.name}: spectrometer needs x0 and a dispersion that is not 0")
        self.x0, self.dispersion = float(spec["x0"]), float(spec["dispersion"])
        self.sigma0 = float(spec.get("sigma0", 0))
        self.stop, self.thread = threading.Event(), None
        n, egu = screen.name + ":SPEC:", screen.egu
        mev = dict(EGU="MeV", PREC=3)
        self.rec = {
            "I": builder.aIn(n + "I", initial_value=NAN, EGU="A", PREC=3, DESC="Dipole readback"),
            "INT_B": builder.aIn(n + "INT_B", initial_value=NAN, EGU="T m", PREC=5, DESC="Its field integral"),
            "P0": builder.aIn(n + "P0", initial_value=NAN, EGU="MeV/c", PREC=3, DESC="Momentum of the centre"),
            "E0": builder.aIn(n + "E0", initial_value=NAN, DESC="Kinetic energy of the centre", **mev),
            "DELTA": builder.aIn(n + "DELTA", initial_value=NAN, EGU="%", PREC=3, DESC="Beam momentum vs centre"),
            "P": builder.aIn(n + "P", initial_value=NAN, EGU="MeV/c", PREC=3, DESC="Beam momentum, centroid"),
            "E": builder.aIn(n + "E", initial_value=NAN, DESC="Beam kinetic energy, centroid", **mev),
            "E_PEAK": builder.aIn(n + "E_PEAK", initial_value=NAN, DESC="Energy at the profile maximum", **mev),
            "SPREAD": builder.aIn(n + "SPREAD", initial_value=NAN, EGU="%", PREC=3, DESC="Energy spread, rms / E"),
            "SPREAD_MEV": builder.aIn(n + "SPREAD_MEV", initial_value=NAN, DESC="Energy spread, rms", **mev),
            "I_CENTER": builder.aIn(n + "I_CENTER", initial_value=NAN, EGU="A", PREC=3,
                                    DESC="Dipole current centring the spot"),
            "STATE": builder.mbbIn(n + "STATE", *STATES, initial_value=IDLE),
            "MSG": builder.longStringIn(n + "MSG", initial_value="", length=256),
        }
        self.x0_rec = builder.aIn(n + "X0", initial_value=self.x0, EGU=egu, PREC=1, DESC="Centre on the screen")
        self.disp_rec = builder.aIn(n + "DISPERSION", initial_value=self.dispersion, EGU=egu, PREC=0,
                                    DESC="Spot shift for delta = 1")
        self.tol = builder.aOut(n + "TOL", initial_value=float(spec.get("tolerance", 5)), EGU=egu, PREC=1,
                                DRVL=0, DESC="Centred when this close to X0")
        self.max_step = builder.aOut(n + "MAX_STEP", initial_value=float(spec.get("max_step", 1)), EGU="A",
                                     PREC=2, DRVL=0, DESC="Largest dipole move at once")
        self.settle = builder.aOut(n + "SETTLE", initial_value=float(spec.get("settle", 1)), EGU="s", PREC=1,
                                   DRVL=0, DESC="Wait after each move")
        self.search_step = builder.aOut(n + "SEARCH_STEP", initial_value=float(spec.get("search_step", spec.get("max_step", 1))),
                                        EGU="A", PREC=2, DRVL=0, DESC="Dipole step while no spot is seen")
        self.moves = int(spec.get("max_moves", 30))
        self.searching = False
        builder.Action(n + "CENTER", on_update=lambda _: self.start(), DESC="Centre the spot with the dipole")
        builder.Action(n + "STOP", on_update=lambda _: self.stop.set(), DESC="Stop, dipole back")

    # --- the energy, from the dipole and the spot
    def numbers(self):
        """dict of the records' values now (NaN what cannot be known)."""
        out = dict.fromkeys(("I", "INT_B", "P0", "E0", "DELTA", "P", "E", "E_PEAK", "SPREAD", "SPREAD_MEV",
                             "I_CENTER"), NAN)
        i = self.dipole.rb
        if i is None or not math.isfinite(i):
            return out
        p0 = self.cal.momentum(i)
        out.update(I=i, INT_B=self.cal.int_b(i), P0=p0, E0=self.cal.kinetic(abs(p0)))
        s = self.screen
        if s.values.get("STATUS") not in (LIGHT, SATURATED):
            return out
        x, sx = s.values.get("FIT:X", NAN), s.values.get("FIT:SX", NAN)
        if not math.isfinite(x):
            return out
        delta = (x - self.x0) / self.dispersion
        p = p0 * (1 + delta)
        e = self.cal.kinetic(abs(p))
        out.update(DELTA=100 * delta, P=p, E=e, I_CENTER=self.cal.current(self.cal.int_b(i) * (1 + delta)))
        peak = self.peak_x()
        if math.isfinite(peak):
            out["E_PEAK"] = self.cal.kinetic(abs(p0 * (1 + (peak - self.x0) / self.dispersion)))
        if math.isfinite(sx):
            sigma_delta = math.sqrt(max(sx * sx - self.sigma0 ** 2, 0.0)) / abs(self.dispersion)
            sigma_e = abs(p) / (e + self.cal.mass) * abs(p) * sigma_delta
            out.update(SPREAD=100 * sigma_e / e if e else NAN, SPREAD_MEV=sigma_e)
        return out

    def peak_x(self):
        """Position of the maximum of the X profile, between pixels by a parabola through the top three."""
        axis = np.asarray(self.screen.values.get("PROF:X", []), float)
        prof = np.asarray(self.screen.values.get("PROF:REAL_X", []), float)
        if len(prof) < 3 or len(prof) != len(axis) or not np.any(prof > 0):
            return NAN
        smooth = np.convolve(prof, np.ones(3) / 3, mode="same")
        k = int(np.clip(np.argmax(smooth), 1, len(prof) - 2))
        a, b, c = smooth[k - 1:k + 2]
        shift = 0.5 * (a - c) / (a - 2 * b + c) if (a - 2 * b + c) < 0 else 0.0
        return float(axis[k] + np.clip(shift, -1, 1) * (axis[k + 1] - axis[k]))

    def run(self):
        """The records, at the screen's rate."""
        while True:
            try:
                saturated = self.screen.values.get("STATUS") == SATURATED
                for k, v in self.numbers().items():
                    if k.startswith("SPREAD") and saturated:    # the fit's sigma, without the flat top: not reliable
                        self.rec[k].set(v, severity=1, alarm=7)
                    else:
                        self.rec[k].set(v)
            except Exception as e:
                print(f"{self.screen.name} spectrometer: {e!r}", flush=True)
            time.sleep(self.ioc.period)

    # --- centring
    def running(self):
        return bool(self.thread and self.thread.is_alive())

    def start(self):
        if self.running():
            self.rec["MSG"].set("already centring: stop it first")
            return
        if self.scan.thread and self.scan.thread.is_alive():
            self.rec["MSG"].set("a scan is running")
            return
        if any(o.running() for o in self.scan.movers if o is not self):
            self.rec["MSG"].set("another spectrometer is centring")
            return
        self.stop.clear()
        self.rec["STATE"].set(RUNNING)
        self.thread = threading.Thread(target=self.center, name=f"{self.screen.name}-center", daemon=True)
        self.thread.start()

    def _check(self, moving):
        found = self.scan.blockers(self.screen, self.dipole, moving=moving, saturated=True, dark=self.searching)
        if found:
            raise SpectroError(found[0])

    def _wait(self, seconds, moving=True):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self.stop.wait(min(0.1, max(0.0, end - time.monotonic()))):
                raise InterruptedError
            self._check(moving)

    def _x(self):
        """The spot's centroid on an image that arrived after now."""
        after, end = time.time(), time.monotonic() + self.ioc.scan_timeout
        while time.monotonic() < end:
            frame, arrived, status, fit = self.screen.latest
            if arrived > after and frame is not None:
                if status not in (LIGHT, SATURATED) or not math.isfinite(fit[0]):
                    raise SpectroError(f"no usable spot on {self.screen.name}")
                return float(fit[0])
            self._wait(0.05)
        raise SpectroError(f"no new image from {self.screen.name}")

    def _spot(self, images=2):
        """Whether the next images (arrived after now, all of them) have a usable spot: one at the edge of the screen,
        coming in, can come and go."""
        after, seen, end = time.time(), None, time.monotonic() + self.ioc.scan_timeout
        for _ in range(images):
            while True:
                frame, arrived, status, fit = self.screen.latest
                if arrived > after and frame is not None and frame != seen:
                    break
                if time.monotonic() > end:
                    raise SpectroError(f"no new image from {self.screen.name}")
                self._wait(0.05)
            seen = frame
            if status not in (LIGHT, SATURATED) or not math.isfinite(fit[0]):
                return False
        return True

    def _search(self, sp, high):
        """No light: raise the dipole from where it is, SEARCH_STEP at a time, until a spot is seen."""
        if not math.isfinite(high):
            raise SpectroError(f"no spot on {self.screen.name}, and {self.dipole.name} has no max to search up to")
        while not self._spot():
            now = self.dipole.sp
            step = self.search_step.get()
            new = float(min(now + step, high))
            if step <= 0 or new - now < 1e-6:
                raise SpectroError(f"no spot on {self.screen.name} with {self.dipole.name} up to {now:.4g}")
            self.rec["MSG"].set(f"searching: {self.dipole.name} {now:.4g} -> {new:.4g}, no spot on {self.screen.name}")
            self.wrote = True
            self.channels.put(sp, new)
            self._reach(new)
            self._wait(self.settle.get())

    def _reach(self, value):
        end = time.monotonic() + self.ioc.scan_timeout
        while time.monotonic() < end:
            rb = self.dipole.rb
            if rb is not None and abs(rb - value) <= self.ioc.element_tolerance + self.ioc.element_tolerance_rel * abs(value):
                return
            self._wait(0.1)
        raise SpectroError(f"{self.dipole.name} did not reach {value:.4g}")

    def center(self):
        sp = self.dipole.spec["pv"] + self.ioc.element_sp
        start, status, text, moved = self.dipole.sp, FAILED, "", False
        self.wrote = False          # the search wrote the dipole
        try:
            self.rec["MSG"].set("starting")
            self.searching = True       # from the dipole's current value: no light yet is no reason to refuse
            self._check(moving=False)
            low, high = self.dipole.spec.get("min", -math.inf), self.dipole.spec.get("max", math.inf)
            if self.screen.values["STATUS"] == NO_LIGHT:
                self._search(sp, high)
            self.searching = False
            for move in range(self.moves + 1):
                x = self._x()
                off = x - self.x0
                if abs(off) <= self.tol.get():
                    status, text = DONE, f"centred: {off:+.1f} from X0, {self.dipole.name} {self.dipole.rb:.4g}"
                    break
                if move == self.moves:
                    raise SpectroError(f"not centred after {self.moves} moves ({off:+.1f})")
                now = self.dipole.sp
                target = self.cal.current(self.cal.int_b(self.dipole.rb) * (1 + off / self.dispersion))
                step = float(np.clip(target - now, -self.max_step.get(), self.max_step.get()))
                new = float(np.clip(now + step, low, high))
                if abs(new - now) < 1e-6:
                    raise SpectroError(f"{self.dipole.name} at its limit {now:.4g}: the spot is {off:+.1f} off")
                self.rec["MSG"].set(f"move {move + 1}: {self.dipole.name} {now:.4g} -> {new:.4g} (spot {off:+.1f})")
                moved = True
                self.channels.put(sp, new)
                self._reach(new)
                self._wait(self.settle.get())
        except InterruptedError:
            status, text = STOPPED, "stopped"
        except SpectroError as e:
            text = str(e)
        except Exception as e:
            text = f"error: {e!r}"
            print(f"{self.screen.name} spectrometer: {e!r}", flush=True)
        finally:
            self.searching = False
            if (moved or self.wrote) and status != DONE and start is not None:     # refused before moving: nothing to put back
                try:
                    self.channels.put(sp, float(start))
                    text += f", {self.dipole.name} back to {start:.4g}"
                except Exception as e:
                    text, status = f"{self.dipole.name} NOT put back: {e!r}", FAILED
            self.rec["MSG"].set(text)
            self.rec["STATE"].set(status)
