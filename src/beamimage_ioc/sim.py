"""Simulation: the whole configuration run against simulated cameras, screen motors, charge and magnets, inside the IOC.

With ``simulate: true`` every PV a screen reads or writes (camera, ``inserted_pv``, ``charge_pv``, ``trigger``, the
magnets of ``elements``) is replaced by one of this module: nothing outside the IOC is read or written, so a scan can
never move a real magnet. The simulated magnets are records, ``<iocprefix>:SIM:<magnet>:CURRENT_SP`` and so on, with the
same suffixes as the real power supplies, so panels drive them as the real ones.

The beam model is first order, per screen, in camera pixels, set by ``sim`` keys in values.yaml:

- each screen: ``sim: {x, y, sx, sy, r, peak, noise, charge, charge_jitter, inserted}`` - the beam with every magnet
  at its ``i0``
- each magnet of a screen: ``sim: {i0, dx, dy, waist_x, focus_x, waist_y, focus_y}`` - the centroid moves by dx, dy per
  unit of current from i0; sigma^2 grows by focus^2 x ((I - waist)^2 - (i0 - waist)^2), the smallest at the waist.
  The same magnet can act differently on each screen. Its power supply: ``ramp`` (units/s, 0 = at once), ``noise``
  (of the readback), ``limit`` (largest setpoint), taken from the first screen listing it.

The beam reaches only the first screen inserted, in the order of ``devices``, and none while ``SIM:BEAM`` is OFF.
Faults are injected by PV: ``SIM:<magnet>:FAULT`` (OFF, INTERLOCK, NO ANSWER, STUCK) and ``SIM:<screen>:FAULT``
(NO BEAM, SATURATED, CAMERA STOPPED, CAMERA OFF). Each simulated camera has a TIFF plugin that writes real files, for
scans that save images: in simulation they are written by this IOC, where it runs.
"""
import math
import os
import threading
import time
from types import SimpleNamespace

import numpy as np
from softioc import builder

from .analysis import Gauss
from .spectro import Calibration
from .tiff import STRINGS, write_tiff

NAN = float("nan")
MAGNET_FAULTS = ("NONE", "OFF", "INTERLOCK", "NO ANSWER", "STUCK")
SCREEN_FAULTS = ("NONE", "NO BEAM", "SATURATED", "CAMERA STOPPED", "CAMERA OFF")
PS_STATES = ("OFF", "ON", "STANDBY", "INTERLOCK", "ERROR")
SCREEN_BEAM = {"x": None, "y": None, "sx": 60.0, "sy": 40.0, "r": 0.0, "peak": 150.0, "noise": 3.0,
               "charge": 100.0, "charge_jitter": 0.02}


class Channel:
    """A simulated PV: its value, and who is told of it. None means it does not answer."""

    def __init__(self, value=None, on_put=None):
        self.value, self.on_put, self.subscribers, self.lock = value, on_put, [], threading.Lock()

    def subscribe(self, callback):
        with self.lock:
            self.subscribers.append(callback)
        callback(self.value)

    def post(self, value):
        self.value = value
        with self.lock:
            subscribers = list(self.subscribers)
        for callback in subscribers:
            callback(value)

    def put(self, value):
        if self.on_put is None:
            raise ValueError("read only")
        self.on_put(float(value))


def _number(spec, key, default):
    value = spec.get(key, default)
    return default if value is None else float(value)


class Magnet:
    """A power supply: setpoint, readback that ramps to it, state, and faults."""

    def __init__(self, name, sim, prefix, rng):
        self.name, self.rng = name, rng
        self.i0 = _number(sim, "i0", 0.0)
        self.ramp, self.noise = _number(sim, "ramp", 0.0), _number(sim, "noise", 0.0)
        self.limit = _number(sim, "limit", 1000.0)
        self.sp = self.rb = self.i0
        self.on, self.fault, self.lost = True, 0, False
        n = f"SIM:{name}:"
        self.records = {
            "sp": builder.aOut(n + "CURRENT_SP", -self.limit, self.limit, initial_value=self.sp, EGU="A", PREC=3,
                               on_update=self._put_sp, always_update=True),
            "rb": builder.aIn(n + "CURRENT_RB", initial_value=self.rb, EGU="A", PREC=3),
            "state": builder.mbbIn(n + "STATE_RB", *PS_STATES, initial_value=1),
            "switch": builder.mbbOut(n + "STATE_SP", "OFF", "ON", initial_value=1, on_update=self._switch),
            "fault": builder.mbbOut(n + "FAULT", *MAGNET_FAULTS, initial_value=0, on_update=self._fault,
                                    DESC="Simulated fault"),
        }
        full = f"{prefix}:{n}"
        self.channels = {full + "CURRENT_SP": Channel(self.sp, self._put_sp),
                         full + "CURRENT_RB": Channel(self.rb),
                         full + "STATE_RB": Channel(1.0)}

    def _put_sp(self, value):
        value = float(np.clip(value, -self.limit, self.limit))
        self.sp = value
        if self.records["sp"].get() != value:     # written by a scan: show it (the record calls back once, equal)
            self.records["sp"].set(value)
        if not self.lost:
            self.channels_post("CURRENT_SP", value)

    def _switch(self, value):
        self.on = bool(value)

    def _fault(self, value):
        self.fault = int(value)

    def channels_post(self, suffix, value):
        for name, channel in self.channels.items():
            if name.endswith(":" + suffix):
                channel.post(value)

    def state(self):
        if self.fault == 2:
            return 3                    # INTERLOCK
        return 1 if self.on and self.fault != 1 else 0

    def step(self, dt):
        """Move the readback towards the setpoint, as a power supply does; publish."""
        state = self.state()
        target = self.sp if state == 1 else 0.0
        if self.fault != 4:             # STUCK: the readback stays where it is
            if self.ramp > 0:
                self.rb += float(np.clip(target - self.rb, -self.ramp * dt, self.ramp * dt))
            else:
                self.rb = target
        rb = self.rb + (self.rng.normal(0, self.noise) if self.noise else 0.0)
        self.records["rb"].set(rb)
        self.records["state"].set(state)
        lost = self.fault == 3
        if lost and not self.lost:
            for channel in self.channels.values():
                channel.post(None)
        self.lost = lost
        if not lost:
            self.channels_post("CURRENT_RB", rb)
            self.channels_post("STATE_RB", float(state))
            sp = self.channels[next(k for k in self.channels if k.endswith(":CURRENT_SP"))]
            if sp.value is None:
                sp.post(self.sp)


class Screen:
    """A screen: its motor, its camera, the charge reaching it, and the beam on it."""

    def __init__(self, conf, prefix, magnets, rng, first):
        self.conf, self.name, self.rng = conf, conf.name, rng
        sim = dict(SCREEN_BEAM, **(getattr(conf, "sim", None) or {}))
        self.x = _number(sim, "x", conf.aperture_x or conf.width / 2)
        self.y = _number(sim, "y", conf.aperture_y or conf.height / 2)
        self.sx, self.sy, self.r = _number(sim, "sx", 60), _number(sim, "sy", 40), _number(sim, "r", 0)
        self.peak, self.noise = _number(sim, "peak", 150), _number(sim, "noise", 3)
        self.charge, self.jitter = _number(sim, "charge", 100), _number(sim, "charge_jitter", 0.02)
        # (magnet, its response on this screen)
        self.magnets = [(magnets[e["name"]], e.get("sim") or {}) for e in conf.elements]
        # a spectrometer screen with a beam energy: x follows the dipole through the calibration, sigma x the spread
        spec = getattr(conf, "spectrometer", None) or {}
        self.spectro = None
        if spec and sim.get("energy") is not None:
            cal = Calibration(spec)
            e, m = float(sim["energy"]), cal.mass
            # x0 and dispersion are in FIT:X units: mm when the screen is calibrated, the picture is drawn in pixels
            k = (getattr(conf, "um_per_px", 0) or 0) / 1000 or 1.0
            self.spectro = (cal, magnets[spec["dipole"]], math.sqrt((e + m) ** 2 - m * m), float(spec["x0"]) / k,
                            float(spec["dispersion"]) / k, _number(sim, "energy_spread", 0.0))
        self.fault, self.frame, self.stopped_at, self.cache = 0, 0, None, (None, None)
        n = f"SIM:{self.name}:"
        inserted = bool(sim.get("inserted", first))
        self.records = {"in": builder.boolOut(n + "IN", "OUT", "IN", initial_value=int(inserted),
                                              on_update=lambda v: self.channels[f"{prefix}:{n}IN"].post(float(v)),
                                              DESC="Simulated screen motor"),
                        "fault": builder.mbbOut(n + "FAULT", *SCREEN_FAULTS, initial_value=0,
                                                on_update=self._fault, DESC="Simulated fault"),
                        "charge": builder.aIn(n + "CHARGE", initial_value=0.0, EGU="pC", PREC=1)}
        self.channels = {f"{prefix}:{n}IN": Channel(float(inserted)),
                         f"{prefix}:{n}CHARGE": Channel(None)}
        self.charge_channel = self.channels[f"{prefix}:{n}CHARGE"]

    def _fault(self, value):
        self.fault = int(value)
        self.stopped_at = self.frame if self.fault == 3 else None

    def inserted(self):
        return bool(self.records["in"].get())

    def beam(self):
        """The Gaussian on this screen with the magnets where their readbacks are."""
        x, y, sx2, sy2 = self.x, self.y, self.sx ** 2, self.sy ** 2
        if self.spectro:
            cal, dipole, p, x0, dispersion, spread = self.spectro
            p0 = cal.momentum(dipole.rb)
            x = x0 + dispersion * (p / p0 - 1) if p0 > 0 else -1e6     # dipole off: not on this line at all
            sx2 += (dispersion * spread) ** 2
        for magnet, response in self.magnets:
            if self.spectro and magnet is self.spectro[1]:
                continue
            i, i0 = magnet.rb, _number(response, "i0", magnet.i0)
            x += _number(response, "dx", 0.0) * (i - i0)
            y += _number(response, "dy", 0.0) * (i - i0)
            for axis in ("x", "y"):
                if response.get("waist_" + axis) is not None:
                    w, k = float(response["waist_" + axis]), _number(response, "focus_" + axis, 0.0)
                    grow = k * k * ((i - w) ** 2 - (i0 - w) ** 2)
                    if axis == "x":
                        sx2 += grow
                    else:
                        sy2 += grow
        floor = 0.04 * min(self.sx, self.sy) ** 2      # a beam is never a point
        return Gauss(x, y, np.sqrt(max(sx2, floor)), np.sqrt(max(sy2, floor)), self.r)

    def read(self, lit, frame_id):
        """(statistics, image) as the camera IOC gives them; image None when it is the frame already seen."""
        if self.fault == 4:
            return None, None
        frame = self.stopped_at if self.fault == 3 else self.frame
        light = lit and self.fault != 1
        g = self.beam() if light else None
        stats = {"id": float(frame), "on": 1, "x": g.x if g else 0.0, "y": g.y if g else 0.0,
                 "sx": g.sx if g else 0.0, "sy": g.sy if g else 0.0, "xy": self.r}
        if frame == frame_id:
            return stats, None
        return stats, self.image(frame, g)

    def image(self, frame, g):
        w, h, top = self.conf.width, self.conf.height, self.conf.saturation
        key = (frame, None if g is None else (round(g.x, 2), round(g.y, 2), round(g.sx, 2), round(g.sy, 2)),
               self.fault)
        if self.cache[0] != key:
            gy, gx = np.mgrid[:h, :w]
            a = self.rng.normal(self.noise, self.noise / 3 + 1e-9, (h, w))
            if g is not None:
                a += self.peak * (4 if self.fault == 2 else 1) * g.image(gx, gy)
            a = np.clip(np.round(a), 0, top).astype(np.uint8 if top <= 255 else np.uint16)
            image = SimpleNamespace(uniqueId=frame, value=a.ravel(), codec=SimpleNamespace(name=""),
                                    dimension=[SimpleNamespace(size=w), SimpleNamespace(size=h)],
                                    timeStamp=SimpleNamespace(secondsPastEpoch=int(time.time())))
            self.cache = (key, image)
        return self.cache[1]


class Tiff:
    """The areaDetector TIFF plugin of a simulated camera: the PVs a scan uses, and real files written."""

    def __init__(self, screen):
        self.screen, self.left, self.lock = screen, 0, threading.Lock()
        self.state = {"FilePath": "", "FileName": "", "FileTemplate": "%s%s_%3.3d.tiff", "FileWriteMode": 0,
                      "NumCapture": 1, "AutoIncrement": 1, "FileNumber": 1, "EnableCallbacks": 0, "Capture": 0,
                      "CreateDirectory": 0, "FilePathExists": 0, "WriteStatus": 0, "WriteMessage": "",
                      "FullFileName": ""}

    def put(self, field, value):
        if field not in self.state or field in ("FilePathExists", "WriteStatus", "WriteMessage", "FullFileName"):
            raise ValueError(f"no TIFF plugin PV {field}")
        with self.lock:
            self.state[field] = str(value) if field in STRINGS or field in ("FileTemplate",) else int(float(value))
            path = self.state["FilePath"]
            if field in ("FilePath", "CreateDirectory") and path:
                if self.state["CreateDirectory"] < 0:
                    try:
                        os.makedirs(path, exist_ok=True)
                    except OSError:
                        pass
                self.state["FilePathExists"] = int(os.path.isdir(path) and os.access(path, os.W_OK))
            if field == "Capture":
                self.left = self.state["NumCapture"] if self.state["Capture"] else 0
                self.state["WriteStatus"], self.state["WriteMessage"] = 0, ""

    def get(self, field):
        with self.lock:
            return self.state[field[:-4] if field.endswith("_RBV") else field]

    def shot(self, frame, lit):
        """One more image from the camera: written if capturing."""
        s = self.screen
        with self.lock:
            if not self.left or not self.state["EnableCallbacks"] or s.fault in (3, 4):
                return
            st = self.state
            name = st["FileTemplate"] % (st["FilePath"], st["FileName"], st["FileNumber"])
            image = s.image(frame, s.beam() if lit and s.fault != 1 else None).value
            try:
                write_tiff(name, image.reshape(s.conf.height, s.conf.width), f"simulated {s.name} frame {frame}")
            except OSError as e:
                st["WriteStatus"], st["WriteMessage"], st["Capture"], self.left = 1, str(e)[:200], 0, 0
                return
            st["FullFileName"] = name
            st["FileNumber"] += st["AutoIncrement"]
            self.left -= 1
            if not self.left:
                st["Capture"] = 0


class Simulator:
    """Everything simulated, its records, and the PVs that stand for the real ones."""

    def __init__(self, instance, devices):
        self.ioc, self.prefix, self.devices, self.paths = instance, instance.iocprefix, devices, {}
        self.rng = np.random.default_rng()
        self.magnets = {}
        for d in devices:
            for e in d.elements:
                if e["name"] not in self.magnets:
                    self.magnets[e["name"]] = Magnet(e["name"], e.get("sim") or {}, self.prefix, self.rng)
        self.screens = [Screen(d, self.prefix, self.magnets, self.rng, i == 0) for i, d in enumerate(devices)]
        self.by_name = {s.name: s for s in self.screens}
        self.tiffs_of = {}
        # the TIFF plugin of each simulated camera, at the PVs a real one has (<camera><scan_tiff_plugin>:...)
        self.tiffs = {f"{self.prefix}:SIM:{s.name}:CAM{instance.scan_tiff_plugin}:": Tiff(s) for s in self.screens}
        self.tiffs_of = {t.screen.name: t for t in self.tiffs.values()}
        self.beam_on = builder.boolOut("SIM:BEAM", "OFF", "ON", initial_value=1, DESC="Simulated beam")
        self.shots = 0
        self.shots_record = builder.longIn("SIM:SHOTS", initial_value=0, DESC="Simulated shot counter")
        self.channels = {f"{self.prefix}:SIM:SHOTS": Channel(0.0)}
        for thing in (*self.magnets.values(), *self.screens):
            self.channels.update(thing.channels)

    # --- the configuration, pointed at the simulation
    def magnet_pv(self, name):
        return f"{self.prefix}:SIM:{name}"

    def rewrite(self, device):
        """The device's configuration with every PV replaced by a simulated one."""
        params = dict(device.params, name=device.name)
        params["pv"] = f"{self.prefix}:SIM:{device.name}:CAM"
        params["inserted_pv"] = f"{self.prefix}:SIM:{device.name}:IN"
        params["charge_pv"] = f"{self.prefix}:SIM:{device.name}:CHARGE"
        params["elements"] = [dict(e, pv=self.magnet_pv(e["name"])) for e in device.params.get("elements") or []]
        path = device.params.get("path_pv") or ""
        if path:    # a magnet's PV (e.g. a dipole's readback): that of the simulated magnet; anything else is dropped
            real = {e["pv"]: e["name"] for d in self.devices for e in d.elements}
            found = [(pv, name) for pv, name in real.items() if path.startswith(pv + ":")]
            params["path_pv"] = self.magnet_pv(found[0][1]) + path[len(found[0][0]):] if found else ""
            if not found:
                print(f"SIMULATION: {device.name} path_pv {path} is no magnet of the configuration: ignored", flush=True)
        self.paths[device.name] = (params.get("path_pv") or "", device.params.get("path_min", -1e30),
                                   device.params.get("path_max", 1e30))
        return SimpleNamespace(**params)

    def on_path(self, screen):
        pv, low, high = self.paths.get(screen.name, ("", 0, 0))
        if not pv:
            return True
        value = self.channels[pv].value if pv in self.channels else None
        return value is not None and low <= value <= high

    def instance(self, instance):
        params = dict(instance.params, iocprefix=instance.iocprefix, iocname=instance.iocname, raw=instance.raw,
                      devices=instance.devices)
        if instance.trigger:
            params["trigger"] = f"{self.prefix}:SIM:SHOTS"
        # the simulated power supplies have the usual PVs, whatever the real ones have
        params.update(element_rb=":CURRENT_RB", element_sp=":CURRENT_SP", element_state=":STATE_RB",
                      element_state_on=1)
        return SimpleNamespace(**params)

    def _tiff(self, pv):
        for prefix, tiff in self.tiffs.items():
            if pv.startswith(prefix):
                return tiff, pv[len(prefix):]
        return None, None

    def owns(self, pv):
        return pv in self.channels or self._tiff(pv)[0] is not None

    def subscribe(self, pv, callback):
        self.channels[pv].subscribe(callback)

    def put(self, pv, value):
        tiff, field = self._tiff(pv)
        if tiff:
            tiff.put(field, value)
        else:
            self.channels[pv].put(value)

    def get(self, pv):
        tiff, field = self._tiff(pv)
        return tiff.get(field) if tiff else self.channels[pv].value

    # --- the camera of a screen, read by ioc.Screen in place of PV Access
    def camera(self, name):
        screen = self.by_name[name]
        return lambda frame_id: screen.read(self.lit(screen), frame_id)

    def lit(self, screen):
        """The beam stops on the first screen inserted that it can reach (path_pv)."""
        if not self.beam_on.get():
            return False
        for s in self.screens:
            if s.inserted() and self.on_path(s):
                return s is screen
        return False

    def run(self):
        """Shots at sim_rate: magnets move, frames and charges are new, the shot counter counts."""
        period, last = 1.0 / self.ioc.sim_rate, time.monotonic()
        while True:
            time.sleep(period)
            now = time.monotonic()
            for magnet in self.magnets.values():
                magnet.step(now - last)
            last = now
            self.shots += 1
            q = self.screens[0].charge * (1 + self.rng.normal(0, self.screens[0].jitter)) if self.beam_on.get() else 0.0
            for s in self.screens:
                s.frame = self.shots
                self.tiffs_of[s.name].shot(self.shots, self.lit(s))
                charge = q * s.charge / self.screens[0].charge if self.screens[0].charge else 0.0
                s.records["charge"].set(charge)
                s.charge_channel.post(charge)
            self.shots_record.set(self.shots)
            self.channels[f"{self.prefix}:SIM:SHOTS"].post(float(self.shots))
