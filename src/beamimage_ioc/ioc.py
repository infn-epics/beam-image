"""Beam image IOC: the image of a screen camera next to the one its centroid and sigmas describe.

It reads the cameras over PV Access, the other PVs over Channel Access, or PV Access when written ``pva://<name>``.
It writes nothing, except the magnet of an automatic scan (scan.py), and only with ``scan_enable``; with ``simulate``
nothing real at all (sim.py). Each screen has its own thread; pythonSoftIOC's records can be set
from any thread. Besides the screens:

- ``ACTIVE:*`` shows the screen in use: in AUTO the first inserted one, in the order of ``devices`` (beam order: the
  beam stops there), in MANUAL the one chosen.
- each screen can have a charge PV: its last value, and the charge summed over the shots while the screen is in.
- each screen can list the magnets acting on the beam it sees: published for panels and clients (``ELEM:JSON``), their
  currents kept with the images (``ELEM:I``), and checked (off, not answering, readback far from setpoint).
"""
import asyncio
import json
import os
import threading
import time
from pathlib import Path

import aioca
import numpy as np
from p4p.client.thread import Context
from softioc import asyncio_dispatcher, builder, softioc

from .analysis import Gauss, Grid, analyse
from .scan import Scan
from .sim import Simulator
from .snap import Snapshot
from .spectro import Spectrometer

NAN = float("nan")
DISCONNECTED, WRONG_SIZE, STOPPED, SCREEN_OUT, NO_LIGHT, SATURATED, LIGHT = range(7)
STATES = (("DISCONNECTED", 3), ("WRONG SIZE", 3), ("CAMERA STOPPED", 1), ("SCREEN OUT", 1), ("NO LIGHT", 0),
          ("SATURATED", 1), ("LIGHT", 0))
MODELS = ("CAM", "FIT")
MAX_SATURATED = 1e-4        # part of the aperture: more than this and the sigmas are not right
MAX_SHOTS = 1000            # a trigger counter jumping more than this was reset, not missed shots
STATS = {"id": "UniqueId_RBV", "on": "ComputeCentroid_RBV", "x": "CentroidX_RBV", "y": "CentroidY_RBV",
         "sx": "SigmaX_RBV", "sy": "SigmaY_RBV", "xy": "SigmaXY_RBV"}


def number(v):
    """A scalar or enum PV Access value as a float."""
    return float(getattr(v.value, "index", v.value))


class Monitor:
    """``monitor(pv, callback)``: callback(float) at every value, callback(None) when the PV goes away.

    ``pva://<name>`` over PV Access, ``ca://<name>`` or a bare name over Channel Access: the servers of scalar PVs that
    are not in the cluster (CODAC hosts) often speak only CA. The subscriptions are kept here.
    """

    def __init__(self, context, dispatcher, sim=None):
        self.context, self.dispatcher, self.sim, self.subs = context, dispatcher, sim, []

    def __call__(self, pv, callback):
        if self.sim and self.sim.owns(pv):          # simulated: in this process, no network
            self.sim.subscribe(pv, callback)
            return
        if pv.startswith("pva://"):
            def pva(v):
                callback(None if isinstance(v, Exception) else number(v))
            self.subs.append(self.context.monitor(pv[len("pva://"):], pva, notify_disconnect=True))
            return

        def ca(v):
            callback(float(v) if v.ok else None)
        name = pv[len("ca://"):] if pv.startswith("ca://") else pv
        # aioca runs in the dispatcher's event loop; all_updates: every shot counts, none is merged
        self.dispatcher(lambda: self.subs.append(aioca.camonitor(name, ca, notify_disconnect=True, all_updates=True)))

    def put(self, pv, value, timeout=5.0):
        """Write a value, from any thread but the dispatcher's; raises if it cannot. A str goes to a char array."""
        if self.sim and self.sim.owns(pv):
            self.sim.put(pv, value)
            return
        if pv.startswith("pva://"):
            self.context.put(pv[len("pva://"):], value, timeout=timeout)
            return
        name = pv[len("ca://"):] if pv.startswith("ca://") else pv
        kind = {"datatype": aioca.DBR_CHAR_STR} if isinstance(value, str) else {}
        done = asyncio.run_coroutine_threadsafe(aioca.caput(name, value, timeout=timeout, **kind),
                                                self.dispatcher.loop)
        done.result(timeout + 1)

    def get(self, pv, string=False, timeout=5.0):
        """Read a value once, from any thread but the dispatcher's; string: a char array as text. Raises if it
        cannot."""
        if self.sim and self.sim.owns(pv):
            return self.sim.get(pv)
        if pv.startswith("pva://"):
            value = self.context.get(pv[len("pva://"):], timeout=timeout).value
            if string and not isinstance(value, str):
                return bytes(np.asarray(value, np.uint8)).split(b"\0")[0].decode(errors="replace")
            return getattr(value, "index", value)
        name = pv[len("ca://"):] if pv.startswith("ca://") else pv
        kind = {"datatype": aioca.DBR_CHAR_STR} if string else {}
        done = asyncio.run_coroutine_threadsafe(aioca.caget(name, timeout=timeout, **kind), self.dispatcher.loop)
        return done.result(timeout + 1)


ELEMENT_TYPES = ("sol", "quad", "hcor", "vcor", "cor", "dip", "other")


def parse_elements(screen, raw):
    """The ``elements`` of a screen, checked: each needs name and pv; type is one of ELEMENT_TYPES. Other keys (s,
    length, calibration...) are passed on in ELEM:JSON untouched."""
    found = []
    for i, e in enumerate(raw or []):
        if not isinstance(e, dict) or not e.get("name") or not e.get("pv"):
            raise ValueError(f"{screen}: elements[{i}] needs a name and a pv, got {e!r}")
        kind = str(e.get("type", "other")).lower()
        if kind not in ELEMENT_TYPES:
            raise ValueError(f"{screen}: element {e['name']}: type {kind!r} is not one of {', '.join(ELEMENT_TYPES)}")
        e = dict(e, name=str(e["name"]), pv=str(e["pv"]), type=kind)
        for limit in ("min", "max"):        # setpoint limits: scans stay inside, panels too, outside is a problem
            if e.get(limit) is not None:
                try:
                    e[limit] = float(e[limit])
                except (TypeError, ValueError):
                    raise ValueError(f"{screen}: element {e['name']}: {limit} {e[limit]!r} is not a number") from None
        if e.get("min") is not None and e.get("max") is not None and e["min"] >= e["max"]:
            raise ValueError(f"{screen}: element {e['name']}: min {e['min']} is not below max {e['max']}")
        found.append(e)
    names = [e["name"] for e in found]
    if len(set(names)) != len(names):
        raise ValueError(f"{screen}: element names repeated: {names}")
    return found


class Element:
    """A magnet acting on the beam of a screen: setpoint, readback and state, as they arrive."""

    def __init__(self, spec):
        self.spec, self.name = spec, spec["name"]
        self.sp = self.rb = self.state = None

    def watch(self, monitor, ioc):
        pv = self.spec["pv"]
        monitor(pv + ioc.element_rb, lambda v: setattr(self, "rb", v))
        if ioc.element_sp:
            monitor(pv + ioc.element_sp, lambda v: setattr(self, "sp", v))
        if ioc.element_state:
            monitor(pv + ioc.element_state, lambda v: setattr(self, "state", v))

    def problem(self, ioc, compare=True):
        """What is wrong with it, or "" if nothing. compare=False: readback and setpoint not compared (during a scan,
        which waits for the readback itself: setpoint and readback updates can arrive in either order)."""
        rb, sp = self.rb, self.sp
        if rb is None:
            return f"{self.name} no answer"
        if ioc.element_state and self.state is not None and self.state != ioc.element_state_on:
            # an enum: 0 is off everywhere; the others (standby, interlock, warning...) differ between supplies
            return f"{self.name} off" if self.state == 0 else f"{self.name} state {self.state:g}"
        low, high = self.spec.get("min"), self.spec.get("max")
        if sp is not None and (low is not None and sp < low or high is not None and sp > high):
            return f"{self.name} SP {sp:.4g} outside {low:g}..{high:g}" if low is not None and high is not None \
                else f"{self.name} SP {sp:.4g} {'below min' if low is not None and sp < low else 'above max'}"
        if compare and sp is not None and abs(rb - sp) > ioc.element_tolerance + ioc.element_tolerance_rel * abs(sp):
            return f"{self.name} RB {rb:.3g} SP {sp:.3g}"
        return ""


def since(t):
    return time.strftime("since %d %b %Y %H:%M UTC", time.gmtime(t))


class Tally:
    """Charge summed over shots, and since when."""

    def __init__(self, state=None):
        self.lock = threading.Lock()
        state = state or {}
        self.total, self.shots = float(state.get("total", 0.0)), int(state.get("shots", 0))
        self.since = float(state.get("since", time.time()))
        self.changed = False

    def add(self, q, n=1):
        with self.lock:
            self.total += q * n
            self.shots += n
            self.changed = True

    def reset(self):
        with self.lock:
            self.total, self.shots, self.since, self.changed = 0.0, 0, time.time(), True

    def state(self):
        with self.lock:
            self.changed = False
            return {"total": self.total, "shots": self.shots, "since": self.since}


class Screen:
    def __init__(self, conf, instance, context, saved, camera=None):
        self.conf, self.ioc, self.context, self.name = conf, instance, context, conf.name
        self.camera_source = camera             # simulated camera: frame_id -> (statistics, image)
        aperture = (conf.aperture_x, conf.aperture_y, conf.aperture_r) if conf.aperture_r else None
        self.grid = Grid(conf.width, conf.height, conf.binning, aperture)
        self.k, self.egu = (conf.um_per_px / 1000, "mm") if conf.um_per_px else (1.0, "px")
        self.frame_id, self.fresh = None, 0.0   # last image analysed, and when a new one last arrived
        self.frame, self.camera, self.result, self.dark = None, None, None, None
        self.lock, self.redo, self.error = threading.Lock(), threading.Event(), ""
        self.inserted = None                    # True, False, or None: not known
        self.path = None                        # value of path_pv, None: not known
        self.charge, self.charge_up = None, False   # last charge, and whether its PV answers
        self.tally = Tally(saved)
        self.elements = [Element(e) for e in parse_elements(conf.name, conf.elements)]
        self.active = None                      # set once every screen exists
        # (frame, when it arrived, status, FIT x y sx sy) after each reading, in one piece: read by scans
        self.latest = (None, 0.0, DISCONNECTED, np.full(4, NAN))
        self.specs, self.values, self.fields = {}, {}, {}
        self._records()

    # --- records. Those made with _in are also shown under ACTIVE:, while this is the active screen
    def _in(self, key, factory, *args, **kw):
        self.specs[key] = (factory, args, kw)
        self.values[key] = kw["initial_value"]
        if "EGU" in kw:
            self.fields[key] = {"EGU": kw["EGU"], "PREC": kw.get("PREC", 0)}
        self.rec[key] = factory(self.name + ":" + key, *args, **kw)

    def show(self, key, value):
        """Set a record, and its copy under ACTIVE: if this is the active screen."""
        if self.active:
            self.active.forward(self, key, value)
        else:
            self.values[key] = value
            self.rec[key].set(value)

    def _records(self):
        n, g, egu = self.name + ":", self.grid, self.egu
        pixels = np.zeros(g.nx * g.ny, np.uint8)
        self.rec = {}
        self._in("STATUS", builder.mbbIn, *STATES, initial_value=DISCONNECTED)
        self._in("MSG", builder.stringIn, initial_value="starting")
        self.model = builder.mbbOut(n + "MODEL", "CAMERA", "FIT", initial_value=1, on_update=self._again,
                                    DESC="Numbers the virtual image is made of")
        self._in("REAL", builder.WaveformIn, initial_value=pixels)
        self._in("VIRTUAL", builder.WaveformIn, initial_value=pixels)
        self._in("DIFF", builder.WaveformIn, initial_value=pixels + 128)
        self._in("WIDTH", builder.longIn, initial_value=g.nx)
        self._in("HEIGHT", builder.longIn, initial_value=g.ny)
        self._in("UNITS", builder.stringIn, initial_value=egu)
        for axis, at in (("X", g.x), ("Y", g.y)):
            self._in(f"PROF:{axis}", builder.WaveformIn, initial_value=at * self.k, EGU=egu)
            for k in ("REAL", "VIRTUAL"):
                self._in(f"PROF:{k}_{axis}", builder.WaveformIn, initial_value=np.zeros(len(at)))
        for m, text in (("CAM", "camera statistics"), ("FIT", "fit")):
            for k in ("X", "Y", "SX", "SY"):
                self._in(f"{m}:{k}", builder.aIn, initial_value=NAN, EGU=egu, PREC=3 if egu == "mm" else 1,
                         DESC=f"{'Sigma' if k[0] == 'S' else 'Centroid'} {k[-1]}, {text}")
            self._in(f"{m}:TILT", builder.aIn, initial_value=NAN, EGU="deg", PREC=1)
            self._in(f"{m}:MATCH", builder.aIn, initial_value=NAN, EGU="%", PREC=0, LOPR=0, HOPR=100,
                     DESC=f"Light shared, {text}")
        for key, unit, prec, desc in (("PEAK", "counts", 0, "Peak above the background"),
                                      ("NOISE", "counts", 2, "Noise of one reduced pixel"),
                                      ("LIGHT", "counts", 0, "Sum above the background"),
                                      ("SATURATED", "%", 2, "Saturated part of the aperture"),
                                      ("AGE", "s", 0, "Time since the last new image")):
            self._in(key, builder.aIn, initial_value=NAN, EGU=unit, PREC=prec, DESC=desc)
        self._in("FRAME", builder.longIn, initial_value=0, DESC="Number of the image shown")
        self._in("SYNC", builder.boolIn, "NO", "YES", initial_value=0, DESC="Statistics and image of the same frame")
        builder.Action(n + "DARK:TAKE", on_update=self._take_dark, DESC="Image shown becomes the dark one")
        self.dark_on = builder.boolOut(n + "DARK:USE", "OFF", "ON", initial_value=0, on_update=self._again)
        self._in("DARK:MSG", builder.stringIn, initial_value="no dark image")
        q = self.conf.charge_egu
        self._in("CHARGE", builder.aIn, initial_value=NAN, EGU=q, PREC=1, DESC="Charge of the last shot")
        self._in("CHARGE:ACC", builder.aIn, initial_value=self.tally.total, EGU=q, PREC=1,
                 DESC="Charge summed while the screen is in")
        self._in("CHARGE:SHOTS", builder.longIn, initial_value=self.tally.shots, DESC="Shots in CHARGE:ACC")
        self._in("CHARGE:SINCE", builder.stringIn, initial_value=since(self.tally.since))
        builder.Action(n + "CHARGE:RESET", on_update=lambda _: self.reset_charge(), DESC="CHARGE:ACC back to 0")
        listed = json.dumps([e.spec for e in self.elements], separators=(",", ":"))
        self._in("ELEM:JSON", builder.longStringIn, initial_value=listed, length=max(64, len(listed) + 1),
                 DESC="Magnets acting on this screen")
        self._in("ELEM:NAMES", builder.longStringIn, initial_value=" ".join(e.name for e in self.elements),
                 length=max(64, sum(len(e.name) + 1 for e in self.elements) + 1), DESC="ELEM:I is in this order")
        # room for 2 at least: a waveform of 1 is served as a scalar, and clients expect an array
        self._in("ELEM:I", builder.WaveformIn, initial_value=np.full(len(self.elements), NAN),
                 length=max(2, len(self.elements)), datatype=float, DESC="Magnet readbacks, ELEM:NAMES order")
        self._in("ELEM:BAD", builder.longStringIn, initial_value="", length=256, DESC="Magnets with a problem")
        self._in("ELEM:NBAD", builder.longIn, initial_value=0, DESC="How many magnets have a problem")

    # --- commands, from the IOC's thread
    def _again(self, _):
        self.redo.set()

    def _take_dark(self, _):
        with self.lock:
            if self.frame is None:
                return
            self.dark = self.grid.reduce(self.frame)
        self.show("DARK:MSG", time.strftime("taken %d %b %H:%M:%S UTC", time.gmtime()))
        self.redo.set()

    def reset_charge(self):
        self.tally.reset()
        self.show_tally()

    # --- monitors, from p4p's thread
    def watch(self, monitor):
        for e in self.elements:
            e.watch(monitor, self.ioc)
        if self.conf.inserted_pv:
            monitor(self.conf.inserted_pv, self._on_inserted)
        if getattr(self.conf, "path_pv", ""):
            monitor(self.conf.path_pv, self._on_path)
        if self.conf.charge_pv:
            monitor(self.conf.charge_pv, self._on_charge)

    def _on_inserted(self, v):
        self.inserted = None if v is None else bool(v)
        if self.active:
            self.active.wake.set()

    def _on_path(self, v):
        self.path = v
        if self.active:
            self.active.wake.set()

    def on_path(self):
        """Whether the beam can reach the screen (path_pv inside path_min..path_max); without path_pv, always.
        Not known (no answer) counts as not."""
        if not getattr(self.conf, "path_pv", ""):
            return True
        return self.path is not None and self.conf.path_min <= self.path <= self.conf.path_max

    def hit(self):
        """Whether the beam is on this screen: the first inserted one on the beam path (Active decides)."""
        return self.active.hit is self if self.active else self.on_screen() and self.on_path()

    def on_screen(self):
        """Whether the beam hits the screen. Without inserted_pv it is always taken as in."""
        return self.inserted is True or not self.conf.inserted_pv

    def _on_charge(self, v):
        if v is None:
            self.charge, self.charge_up = None, False
            self.show("CHARGE", NAN)
            return
        first, self.charge_up = not self.charge_up, True    # the value found on connecting is not a new shot
        q = v * self.conf.charge_scale
        self.charge = q if np.isfinite(q) else None
        self.show("CHARGE", q)
        if not first and not self.ioc.trigger:
            self.count(1)

    def count(self, shots):
        """Add the last charge, once for each shot, if the beam is on this screen (only one at a time)."""
        if self.charge is not None and self.hit():
            self.tally.add(self.charge, shots)
            self.show_tally()

    def show_tally(self):
        with self.tally.lock:
            total, shots, start = self.tally.total, self.tally.shots, self.tally.since
        self.show("CHARGE:ACC", total)
        self.show("CHARGE:SHOTS", shots)
        self.show("CHARGE:SINCE", since(start))

    def check_elements(self):
        """Readbacks and problems of the magnets, once per period: they can update much faster than images."""
        if not self.elements:
            return
        currents = np.array([NAN if e.rb is None else e.rb for e in self.elements])
        if not np.array_equal(currents, self.values["ELEM:I"], equal_nan=True):
            self.show("ELEM:I", currents)
        bad = [p for p in (e.problem(self.ioc) for e in self.elements) if p]
        text = ", ".join(bad)[:255]
        if text != self.values["ELEM:BAD"]:
            self.show("ELEM:BAD", text)
            self.show("ELEM:NBAD", len(bad))

    # --- reading
    def _get(self, *pvs):
        """The raw PV Access values; None where there is no answer."""
        return [None if isinstance(v, Exception) else v
                for v in self.context.get(list(pvs), timeout=2.0, throw=False)]

    def _statistics(self):
        values = self._get(*(f"{self.conf.pv}{self.ioc.stats_suffix}:{s}" for s in STATS.values()))
        if any(v is None for v in values):
            return None
        return {k: v.value.index if k == "on" else float(v.value) for k, v in zip(STATS, values)}

    def _read(self):
        """(statistics, image), of the same frame if the camera lets us: they are separate PVs."""
        if self.camera_source:
            return self.camera_source(self.frame_id)
        stats = image = None
        for _ in range(3):
            stats = self._statistics()
            if stats and stats["id"] == self.frame_id:
                return stats, None      # nothing new: don't move 2 MB for it
            image, = self._get(self.conf.pv + self.ioc.image_suffix)
            if image is None or stats is None or image.uniqueId == stats["id"]:
                break
        return stats, image

    def poll(self):
        stats, image = self._read()
        now = time.time()
        # Both are needed: an image kept without its statistics would stay so when the camera is stopped
        if stats is None or (image is None and stats["id"] != self.frame_id):
            return DISCONNECTED
        if image is not None and image.uniqueId != self.frame_id:
            size = [d.size for d in image.dimension]
            if size != [self.conf.width, self.conf.height] or image.codec.name:
                self.error = "x".join(map(str, size)) + (" compressed" if image.codec.name else "")
                return WRONG_SIZE
            # The first image can be old: trust its own time. After that, the arrival time.
            self.fresh = now if self.frame_id is not None else min(now, image.timeStamp.secondsPastEpoch)
            with self.lock:
                self.frame = np.asarray(image.value).reshape(size[1], size[0])
            self.camera = Gauss(*(stats[k] for k in ("x", "y", "sx", "sy", "xy"))) if stats["on"] else None
            self.frame_id = image.uniqueId
            self.show("FRAME", self.frame_id)
            self.show("SYNC", int(stats["id"] == self.frame_id))
            self.redo.set()
        if self.redo.is_set():
            self.redo.clear()
            self.publish()
        self.show("AGE", now - self.fresh)
        if now - self.fresh > self.ioc.stale:
            return STOPPED
        if self.conf.inserted_pv and self.inserted is False:
            return SCREEN_OUT
        r = self.result
        return NO_LIGHT if not r.beam else SATURATED if r.saturated > MAX_SATURATED else LIGHT

    # --- publishing
    def publish(self):
        dark = self.dark if self.dark_on.get() else None
        r = self.result = analyse(self.frame, self.grid, self.camera, dark, self.conf.saturation, self.ioc.min_signal)
        virtual = r.images.get(MODELS[self.model.get()], np.zeros_like(r.real))
        full = max(r.peak, self.ioc.min_signal)     # one brightness scale for the three images
        for name, image in (("REAL", r.real * 255 / full), ("VIRTUAL", virtual * 255 / full),
                            ("DIFF", 128 + (r.real - virtual) * 127 / full)):
            self.show(name, np.clip(np.round(image), 0, 255).astype(np.uint8).ravel())
        for name, image in (("REAL", r.real), ("VIRTUAL", virtual)):
            self.show(f"PROF:{name}_X", image.sum(axis=0))
            self.show(f"PROF:{name}_Y", image.sum(axis=1))
        for m in MODELS:
            g = r.models.get(m)
            values = (g.x * self.k, g.y * self.k, g.sx * self.k, g.sy * self.k, g.tilt(), r.match[m]) if g else [NAN] * 6
            for k, v in zip(("X", "Y", "SX", "SY", "TILT", "MATCH"), values):
                self.show(f"{m}:{k}", v)
        self.show("PEAK", r.peak)
        self.show("NOISE", r.noise)
        self.show("LIGHT", r.light)
        self.show("SATURATED", 100 * r.saturated)

    def message(self, status):
        if status == DISCONNECTED:
            return "camera not reachable"
        if status == WRONG_SIZE:
            return f"image {self.error}, set {self.conf.width}x{self.conf.height}"[:39]
        if status == STOPPED:
            return "old image: the camera is not acquiring"
        if status == SCREEN_OUT:
            return "the screen is not in the beam"
        if status == NO_LIGHT:
            return "no light above the background"
        if status == SATURATED:
            return "saturated: lower the gain or exposure"
        cam, fit = (self.result.match.get(m) for m in MODELS)
        if fit is None:
            return "light, but no spot found"
        if cam is None:
            return "camera statistics are off"
        if fit < 70:
            return "the light is not a Gaussian"
        return "camera numbers are right" if cam >= 70 else "camera numbers do not fit the image"

    def run(self):
        logged = None
        while True:
            started = time.time()
            try:
                self.check_elements()
                status = self.poll()
                self.show("STATUS", status)
                self.show("MSG", self.message(status))
                fit = np.array([self.values[f"FIT:{k}"] for k in ("X", "Y", "SX", "SY")], float)
                self.latest = (self.frame_id, self.fresh, status, fit)
                logged = None
            except Exception as e:      # keep publishing: one bad image must not stop the IOC
                if repr(e) != logged:
                    logged = repr(e)
                    print(f"{self.name}: {logged}", flush=True)
                self.show("STATUS", DISCONNECTED)
                self.show("MSG", "error: see the IOC's log")
                self.latest = (self.frame_id, self.fresh, DISCONNECTED, np.full(4, NAN))
            time.sleep(max(0.05, self.ioc.period - (time.time() - started)))


class Active:
    """ACTIVE:*, the records of one screen: chosen by hand, or the first one inserted."""

    AUTO, MANUAL = range(2)

    def __init__(self, screens, period):
        self.screens, self.period, self.current = screens, period, None
        self.lock, self.wake = threading.Lock(), threading.Event()
        self.fixed = set()       # (record, field) this softioc cannot change at runtime
        self.hit = None          # the screen the beam is on, if any
        n, names = "ACTIVE:", [s.name for s in screens]
        self.mode = builder.mbbOut(n + "MODE", "AUTO", "MANUAL", initial_value=self.AUTO,
                                   on_update=lambda _: self.wake.set(), DESC="AUTO: the first screen inserted")
        if len(names) <= 16:
            self.select = builder.mbbOut(n + "SELECT", *names, initial_value=0, on_update=self._chosen,
                                         always_update=True, DESC="Screen shown in MANUAL")
        else:
            self.select = builder.longOut(n + "SELECT", 0, len(names) - 1, initial_value=0, on_update=self._chosen,
                                          always_update=True, DESC="Screen shown in MANUAL, from 0")
        self.name = builder.stringIn(n + "NAME", initial_value="NONE")
        self.index = builder.longIn(n + "INDEX", initial_value=-1, DESC="Active screen, from 0; -1 none")
        self.inserted = builder.longStringIn(n + "INSERTED", initial_value="", length=256,
                                             DESC="Screens inserted, in beam order")
        builder.Action(n + "CHARGE:RESET", on_update=self._reset, DESC="CHARGE:ACC of the active screen to 0")
        self.rec = {}
        for key, (factory, args, kw) in screens[0].specs.items():
            kw = dict(kw)
            if isinstance(kw["initial_value"], np.ndarray):     # room for the largest of all screens
                kw["initial_value"] = max((s.specs[key][2]["initial_value"] for s in screens), key=len)
            if "length" in kw:
                kw["length"] = max(s.specs[key][2]["length"] for s in screens)
            self.rec[key] = factory(n + key, *args, **kw)
        for s in screens:
            s.active = self

    def _chosen(self, _):
        self.mode.set(self.MANUAL)      # choosing a screen is choosing it by hand
        self.wake.set()

    def _reset(self, _):
        if self.current:
            self.current.reset_charge()

    def forward(self, screen, key, value):
        with self.lock:
            screen.values[key] = value
            screen.rec[key].set(value)
            if screen is self.current:
                self.rec[key].set(value)

    def _set_field(self, key, field, value):
        """Units and precision of the screen shown. softioc before 4.7 (the one pip picks next to p4p 4.3) cannot
        change a field of a waveform at runtime: then that one keeps its first value, said once in the log."""
        if (key, field) in self.fixed:
            return
        try:
            self.rec[key].set_field(field, value)
        except Exception as e:
            self.fixed.add((key, field))
            print(f"ACTIVE:{key}.{field} cannot change ({e}): stays as at start", flush=True)

    def switch(self, screen):
        with self.lock:
            self.current = screen
            for key, fields in screen.fields.items():
                for field, value in fields.items():
                    self._set_field(key, field, value)
            for key, value in screen.values.items():
                self.rec[key].set(value)
        self.name.set(screen.name)
        self.index.set(self.screens.index(screen))

    def choose(self):
        inserted = [s for s in self.screens if s.inserted]
        self.inserted.set(" ".join(s.name for s in inserted))
        # the beam stops at the first screen in, among those it can reach (path_pv: after a dipole, one line or the other)
        reached = [s for s in inserted if s.on_path()]
        self.hit = reached[0] if reached else None
        if self.mode.get() == self.MANUAL:
            target = self.screens[int(self.select.get())]
        else:   # the one hit; else the first in; with none in, the last one stays
            target = self.hit or (inserted[0] if inserted else self.current)
        if target is not None and target is not self.current:
            self.switch(target)

    def run(self):
        while True:
            try:
                self.choose()
            except Exception as e:
                print(f"ACTIVE: {e!r}", flush=True)
            self.wake.wait(self.period)
            self.wake.clear()


class ChargeFile:
    """The charge summed on each screen, kept across restarts in a JSON file."""

    def __init__(self, path):
        self.path = Path(path) if path else None

    def load(self):
        if not self.path or not self.path.exists():
            return {}
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError) as e:
            print(f"charge file {self.path}: {e!r}, starting from 0", flush=True)
            return {}

    def save(self, screens):
        state = {s.name: s.tally.state() for s in screens}
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state, indent=1))
            os.replace(tmp, self.path)
        except OSError as e:
            print(f"charge file {self.path}: {e!r}", flush=True)

    def run(self, screens, every=10.0):
        while True:
            time.sleep(every)
            if any(s.tally.changed for s in screens):
                self.save(screens)


def charge_path(instance):
    """charge_file, else <autosave_dir>/<iocname>-charge.json if that folder can be written, else none."""
    if instance.charge_file:
        return instance.charge_file
    folder = instance.raw.get("autosave_dir")
    if folder and os.path.isdir(folder) and os.access(folder, os.W_OK):
        return os.path.join(folder, f"{instance.iocname}-charge.json")
    return None


def watch_trigger(pv, monitor, screens):
    """With a trigger counter, each count adds the last charge of each screen that is in."""
    last = [None]

    def update(v):
        if v is None:
            last[0] = None
            return
        count = int(v)
        shots = count - last[0] if last[0] is not None else 0
        last[0] = count
        if 0 < shots <= MAX_SHOTS:
            for s in screens:
                s.count(shots)
    monitor(pv, update)


def run(instance):
    """Entry point of pyioc-run."""
    for d in instance.devices:      # a wrong list stops the IOC here, with its reason
        parse_elements(d.name, d.elements)
    dispatcher = asyncio_dispatcher.AsyncioDispatcher()
    builder.SetDeviceName(instance.iocprefix)
    context = Context("pva", nt=False)
    builder.boolIn("SIMULATED", "NO", "YES", initial_value=int(bool(instance.simulate)),
                   DESC="YES: nothing real is read or written")
    sim, devices = None, list(instance.devices)
    if instance.simulate:
        print("SIMULATION: cameras, motors, charge and magnets are simulated, nothing real is read or written",
              flush=True)
        sim = Simulator(instance, devices)
        instance, devices = sim.instance(instance), [sim.rewrite(d) for d in devices]
    # a simulation keeps its sums only in a charge_file given on purpose, never in the real one
    store = ChargeFile(instance.charge_file if sim else charge_path(instance))
    saved = store.load()
    screens = [Screen(d, instance, context, saved.get(d.name), sim.camera(d.name) if sim else None)
               for d in devices]
    active = Active(screens, instance.period)
    monitor = Monitor(context, dispatcher, sim)
    scan = Scan(instance, screens, monitor)
    spectrometers = [Spectrometer(s, scan, monitor, instance) for s in screens if getattr(s.conf, "spectrometer", None)]
    scan.movers = spectrometers         # a scan does not start while one of them centres the spot, nor the reverse
    scan.snapshots = [Snapshot(s, scan, monitor, instance) for s in screens]
    builder.LoadDatabase()
    softioc.iocInit(dispatcher)     # pyioc-run writes <config_dir>/pvlist.txt after it
    print(f"charge kept in {store.path}" if store.path else "charge not kept across restarts: no autosave_dir",
          flush=True)
    for s in screens:
        s.watch(monitor)
    if instance.trigger:
        watch_trigger(instance.trigger, monitor, screens)
    threads = [threading.Thread(target=s.run, name=s.name, daemon=True) for s in screens]
    threads.append(threading.Thread(target=active.run, name="ACTIVE", daemon=True))
    threads.append(threading.Thread(target=scan.watch, name="scan-ready", daemon=True))
    threads += [threading.Thread(target=sp.run, name=f"{sp.screen.name}-spec", daemon=True) for sp in spectrometers]
    if store.path:
        threads.append(threading.Thread(target=store.run, args=(screens,), name="charge", daemon=True))
    if sim:
        threads.append(threading.Thread(target=sim.run, name="simulation", daemon=True))
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return 1
