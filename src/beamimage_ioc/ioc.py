"""Beam image IOC: the image of a screen camera next to the one its centroid and sigmas describe.

It only reads the camera's PVs (PV Access) and drives nothing. Each screen has its own thread; pythonSoftIOC's
records can be set from any thread.
"""
import threading
import time

import numpy as np
from p4p.client.thread import Context
from softioc import asyncio_dispatcher, builder, softioc

from .analysis import Gauss, Grid, analyse

NAN = float("nan")
DISCONNECTED, WRONG_SIZE, STOPPED, SCREEN_OUT, NO_LIGHT, SATURATED, LIGHT = range(7)
STATES = (("DISCONNECTED", 3), ("WRONG SIZE", 3), ("CAMERA STOPPED", 1), ("SCREEN OUT", 1), ("NO LIGHT", 0),
          ("SATURATED", 1), ("LIGHT", 0))
MODELS = ("CAM", "FIT")
MAX_SATURATED = 1e-4        # part of the aperture: more than this and the sigmas are not right
STATS = {"id": "UniqueId_RBV", "on": "ComputeCentroid_RBV", "x": "CentroidX_RBV", "y": "CentroidY_RBV",
         "sx": "SigmaX_RBV", "sy": "SigmaY_RBV", "xy": "SigmaXY_RBV"}


class Screen:
    def __init__(self, conf, instance, context):
        self.conf, self.ioc, self.context, self.name = conf, instance, context, conf.name
        aperture = (conf.aperture_x, conf.aperture_y, conf.aperture_r) if conf.aperture_r else None
        self.grid = Grid(conf.width, conf.height, conf.binning, aperture)
        self.k, self.egu = (conf.um_per_px / 1000, "mm") if conf.um_per_px else (1.0, "px")
        self.frame_id, self.fresh = None, 0.0   # last image analysed, and when a new one last arrived
        self.frame, self.camera, self.result, self.dark = None, None, None, None
        self.lock, self.redo, self.error = threading.Lock(), threading.Event(), ""
        self._records()

    def _records(self):
        n, g, egu = self.name + ":", self.grid, self.egu
        pixels = np.zeros(g.nx * g.ny, np.uint8)
        self.status = builder.mbbIn(n + "STATUS", *STATES, initial_value=DISCONNECTED)
        self.msg = builder.stringIn(n + "MSG", initial_value="starting")
        self.model = builder.mbbOut(n + "MODEL", "CAMERA", "FIT", initial_value=0, on_update=self._again,
                                    DESC="Numbers the virtual image is made of")
        self.images = {k: builder.WaveformIn(n + k, initial_value=pixels) for k in ("REAL", "VIRTUAL")}
        self.images["DIFF"] = builder.WaveformIn(n + "DIFF", initial_value=pixels + 128)
        builder.longIn(n + "WIDTH", initial_value=g.nx)
        builder.longIn(n + "HEIGHT", initial_value=g.ny)
        builder.stringIn(n + "UNITS", initial_value=egu)
        self.profiles = {}
        for axis, at in (("X", g.x), ("Y", g.y)):
            builder.WaveformIn(f"{n}PROF:{axis}", initial_value=at * self.k, EGU=egu)
            for k in ("REAL", "VIRTUAL"):
                self.profiles[k, axis] = builder.WaveformIn(f"{n}PROF:{k}_{axis}", initial_value=np.zeros(len(at)))
        self.numbers = {}
        for m, text in (("CAM", "camera statistics"), ("FIT", "fit")):
            for k in ("X", "Y", "SX", "SY"):
                self.numbers[m, k] = builder.aIn(f"{n}{m}:{k}", initial_value=NAN, EGU=egu,
                                                 PREC=3 if egu == "mm" else 1,
                                                 DESC=f"{'Sigma' if k[0] == 'S' else 'Centroid'} {k[-1]}, {text}")
            self.numbers[m, "TILT"] = builder.aIn(f"{n}{m}:TILT", initial_value=NAN, EGU="deg", PREC=1)
            self.numbers[m, "MATCH"] = builder.aIn(f"{n}{m}:MATCH", initial_value=NAN, EGU="%", PREC=0,
                                                   LOPR=0, HOPR=100, DESC=f"Light shared, {text}")
        self.peak = builder.aIn(n + "PEAK", EGU="counts", PREC=0, DESC="Peak above the background")
        self.noise = builder.aIn(n + "NOISE", EGU="counts", PREC=2, DESC="Noise of one reduced pixel")
        self.light = builder.aIn(n + "LIGHT", EGU="counts", PREC=0, DESC="Sum above the background")
        self.saturated = builder.aIn(n + "SATURATED", EGU="%", PREC=2, DESC="Saturated part of the aperture")
        self.age = builder.aIn(n + "AGE", EGU="s", PREC=0, DESC="Time since the last new image")
        self.frame_pv = builder.longIn(n + "FRAME", DESC="Number of the image shown")
        self.sync = builder.boolIn(n + "SYNC", "NO", "YES", DESC="Statistics and image of the same frame")
        builder.Action(n + "DARK:TAKE", on_update=self._take_dark, DESC="Image shown becomes the dark one")
        self.dark_on = builder.boolOut(n + "DARK:USE", "OFF", "ON", initial_value=0, on_update=self._again)
        self.dark_msg = builder.stringIn(n + "DARK:MSG", initial_value="no dark image")

    # --- commands, from the IOC's thread
    def _again(self, _):
        self.redo.set()

    def _take_dark(self, _):
        with self.lock:
            if self.frame is None:
                return
            self.dark = self.grid.reduce(self.frame)
        self.dark_msg.set(time.strftime("taken %d %b %H:%M:%S UTC", time.gmtime()))
        self.redo.set()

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
            self.frame_pv.set(self.frame_id)
            self.sync.set(stats["id"] == self.frame_id)
            self.redo.set()
        if self.redo.is_set():
            self.redo.clear()
            self.publish()
        self.age.set(now - self.fresh)
        if now - self.fresh > self.ioc.stale:
            return STOPPED
        if self.conf.inserted_pv:
            inserted, = self._get(self.conf.inserted_pv)
            if inserted is not None and not float(getattr(inserted.value, "index", inserted.value)):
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
            self.images[name].set(np.clip(np.round(image), 0, 255).astype(np.uint8).ravel())
        for name, image in (("REAL", r.real), ("VIRTUAL", virtual)):
            self.profiles[name, "X"].set(image.sum(axis=0))
            self.profiles[name, "Y"].set(image.sum(axis=1))
        for m in MODELS:
            g = r.models.get(m)
            values = (g.x * self.k, g.y * self.k, g.sx * self.k, g.sy * self.k, g.tilt(), r.match[m]) if g else [NAN] * 6
            for k, v in zip(("X", "Y", "SX", "SY", "TILT", "MATCH"), values):
                self.numbers[m, k].set(v)
        self.peak.set(r.peak)
        self.noise.set(r.noise)
        self.light.set(r.light)
        self.saturated.set(100 * r.saturated)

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
                status = self.poll()
                self.status.set(status)
                self.msg.set(self.message(status))
                logged = None
            except Exception as e:      # keep publishing: one bad image must not stop the IOC
                if repr(e) != logged:
                    logged = repr(e)
                    print(f"{self.name}: {logged}", flush=True)
                self.status.set(DISCONNECTED)
                self.msg.set("error: see the IOC's log")
            time.sleep(max(0.05, self.ioc.period - (time.time() - started)))


def run(instance):
    """Entry point of pyioc-run."""
    dispatcher = asyncio_dispatcher.AsyncioDispatcher()
    builder.SetDeviceName(instance.iocprefix)
    context = Context("pva", nt=False)
    screens = [Screen(d, instance, context) for d in instance.devices]
    builder.LoadDatabase()
    softioc.iocInit(dispatcher)     # pyioc-run writes <config_dir>/pvlist.txt after it
    threads = [threading.Thread(target=s.run, name=s.name, daemon=True) for s in screens]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return 1
