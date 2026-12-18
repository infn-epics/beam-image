"""Automatic scans: one magnet of a screen's ``elements`` stepped from FROM to TO, the beam on the screen measured at
each step, then fitted.

The only part of the IOC that writes to hardware. It runs only if the IOC has ``scan_enable: true``, one scan at a time,
and puts the magnet back where it was when the scan is stopped or fails (and at the end, with RESTORE on).

Any fault or error blocks it, before it starts and at every moment while it runs (``blockers``): the screen not showing
a usable spot (disconnected, camera stopped, no light, saturated...), not inserted, its charge PV not answering, and any
of its magnets with a problem (not answering, not on, setpoint outside its limits, readback away from setpoint - except
the magnet being moved, which is waited for). SCAN:READY and SCAN:BLOCK say it all the time, for the panel.

- corrector (any type): centroid against current, slope = response of the screen to the magnet (DX_DI, DY_DI)
- optionally (SCAN:TIFF) the camera's TIFF plugin writes the images of each step, with an index.csv (tiff.py)
- the magnet is chosen among those of the screen (SCAN:ELEMENTS, for the panel's menu)
- each scan, done, stopped or failed, is written to a CSV file (SCAN:SAVE, SCAN:SAVE:PATH), and SCAN:DUMP writes
  the last one again: settings, magnets at the start, every step, the fit results
- quadrupole, solenoid: sigma squared against current is a parabola near the waist; its minimum (BEST_X, BEST_Y) is
  the current focusing the beam on the screen, and the data are those of an emittance measurement
"""
import csv
import os
import threading
import time

import numpy as np
from softioc import builder

from .tiff import CameraTiff, Index, TiffError

NAN = float("nan")
MAX_STEPS = 101
IDLE, RUNNING, DONE, STOPPED, FAILED = range(5)
STATES = (("IDLE", 0), ("RUNNING", 0), ("DONE", 0), ("STOPPED", 1), ("FAILED", 2))
NO_LIGHT, SATURATED, LIGHT = 4, 5, 6         # STATUS of a screen with a saturated spot, with a usable one (ioc.STATES)
RESULTS = ("I", "X", "Y", "SX", "SY")


def padded(values):
    """Always MAX_STEPS long, NaN after the data: a Channel Access client may read the whole waveform, and would plot
    the unused tail as points at (0, 0). Plots skip NaN."""
    full = np.full(MAX_STEPS, NAN)
    full[:len(values)] = values
    return full


def _num(v):
    """A number for the file: empty when unknown."""
    return "" if v is None or not np.isfinite(v) else f"{float(v):.6g}"


def data_folder(ioc):
    """scan_data_dir, else <data_dir>/scans when data_dir is given, else none."""
    if getattr(ioc, "scan_data_dir", ""):
        return ioc.scan_data_dir
    folder = getattr(ioc, "raw", {}).get("data_dir")
    return os.path.join(folder, "scans") if folder else ""


def fitted_sigma(i, sigma):
    return waist(i, sigma)[2]


class ScanError(Exception):
    """The scan cannot go on: the message says why."""


class Stopped(Exception):
    pass


def line(i, v):
    """Slope of v against i, NaN with fewer than 2 good points."""
    good = np.isfinite(i) & np.isfinite(v)
    if good.sum() < 2 or np.ptp(i[good]) == 0:
        return NAN
    return float(np.polyfit(i[good], v[good], 1)[0])


MIN_R2 = 0.9                    # a waist only if the parabola explains this part of the change of sigma^2


def waist(i, sigma):
    """(current of the smallest sigma, that sigma, sigma fitted at each i) from a parabola through sigma^2.

    NaN for the first two if the parabola has no minimum inside the scanned range (the waist was not crossed), or does
    not explain the data (R^2 below MIN_R2: a sigma the magnet does not change, and only noise, has a minimum too).
    """
    good = np.isfinite(i) & np.isfinite(sigma)
    fitted = np.full(len(i), NAN)
    if good.sum() < 3 or np.ptp(i[good]) == 0:
        return NAN, NAN, fitted
    a, b, c = np.polyfit(i[good], sigma[good] ** 2, 2)
    fitted = np.sqrt(np.clip(np.polyval((a, b, c), i), 0, None))
    s2 = sigma[good] ** 2
    total = ((s2 - s2.mean()) ** 2).sum()
    if total == 0 or 1 - ((s2 - np.polyval((a, b, c), i[good])) ** 2).sum() / total < MIN_R2:
        return NAN, NAN, fitted
    if a <= 0:
        return NAN, NAN, fitted
    best = -b / (2 * a)
    if not i[good].min() <= best <= i[good].max():
        return NAN, NAN, fitted
    low = c - b * b / (4 * a)
    return float(best), float(np.sqrt(low)) if low > 0 else NAN, fitted


class Scan:
    """SCAN:* records and the thread that runs a scan."""

    def __init__(self, ioc, screens, channels):
        self.ioc, self.screens, self.channels = ioc, screens, channels
        self.stop, self.thread = threading.Event(), None
        self.movers = []        # spectrometers: they move a dipole too
        n, names = "SCAN:", [s.name for s in screens]
        if len(names) <= 16:
            self.screen = builder.mbbOut(n + "SCREEN", *names, initial_value=0, DESC="Screen measuring the beam")
        else:
            self.screen = builder.longOut(n + "SCREEN", 0, len(names) - 1, initial_value=0, DESC="Screen, from 0")
        self.element = builder.stringOut(n + "ELEMENT", initial_value="", DESC="Magnet to scan, from SCAN:ELEMENTS")
        self.elements = builder.longStringIn(n + "ELEMENTS", initial_value="", length=1024,
                                             DESC="Magnets of SCAN:SCREEN")
        self.start_at = builder.aOut(n + "FROM", initial_value=0.0, PREC=3, DESC="First setpoint")
        self.end_at = builder.aOut(n + "TO", initial_value=0.0, PREC=3, DESC="Last setpoint")
        self.steps = builder.longOut(n + "STEPS", 2, MAX_STEPS, initial_value=11,
                                     DESC="Setpoints, FROM and TO included")
        self.settle = builder.aOut(n + "SETTLE", 0, 600, initial_value=1.0, EGU="s", PREC=1,
                                   DESC="Wait after the readback arrives")
        self.shots = builder.longOut(n + "SHOTS", 1, 100, initial_value=3, DESC="Images averaged at each step")
        self.restore = builder.boolOut(n + "RESTORE", "NO", "YES", initial_value=1,
                                       DESC="Setpoint back at the end")
        self.save = builder.boolOut(n + "TIFF", "NO", "YES", initial_value=0,
                                    DESC="Camera writes the images of each step")
        self.tiff_path = builder.longStringOut(n + "TIFF:PATH", initial_value=ioc.scan_tiff_path, length=256,
                                               DESC="Folder for them, as the camera sees it")
        self.tiff_dir = builder.longStringIn(n + "TIFF:DIR", initial_value="", length=320,
                                             DESC="Folder of the last scan's images")
        self.tiff_last = builder.longStringIn(n + "TIFF:LAST", initial_value="", length=400, DESC="Last image written")
        self.tiff_files = builder.longIn(n + "TIFF:FILES", initial_value=0, DESC="Images written by the last scan")
        folder = data_folder(ioc)
        self.dump_on = builder.boolOut(n + "SAVE", "NO", "YES", initial_value=int(bool(folder)),
                                       DESC="Write each scan to a CSV file")
        self.dump_path = builder.longStringOut(n + "SAVE:PATH", initial_value=folder, length=256,
                                               DESC="Folder of the scan files")
        self.dump_file = builder.longStringIn(n + "SAVE:FILE", initial_value="", length=400, DESC="Last file written")
        builder.Action(n + "DUMP", on_update=lambda _: self.dump_last(), DESC="Write the last scan to a file")
        self.last = None
        self.snapshots = []     # Snapshot of each screen: they borrow the TIFF plugin too
        builder.Action(n + "START", on_update=lambda _: self.start(), DESC="Start the scan")
        builder.Action(n + "STOP", on_update=lambda _: self.stop.set(), DESC="Stop it, setpoint back")
        self.state = builder.mbbIn(n + "STATE", *STATES, initial_value=IDLE)
        self.ready = builder.boolIn(n + "READY", "NO", "YES", initial_value=0, DESC="A scan could start now")
        self.block = builder.longStringIn(n + "BLOCK", initial_value="starting", length=512,
                                          DESC="Why a scan cannot start or go on")
        self.msg = builder.longStringIn(n + "MSG", initial_value="scans disabled" if not ioc.scan_enable else "ready",
                                        length=256)
        self.what = builder.stringIn(n + "WHAT", initial_value="", DESC="Screen and magnet of the last scan")
        self.step = builder.longIn(n + "STEP", initial_value=0, DESC="Steps done")
        self.progress = builder.aIn(n + "PROGRESS", initial_value=0.0, EGU="%", PREC=0, LOPR=0, HOPR=100)
        empty = np.full(MAX_STEPS, NAN)
        self.data = {k: builder.WaveformIn(n + k, initial_value=empty) for k in RESULTS}
        self.fitted = {k: builder.WaveformIn(f"{n}FIT:{k}", initial_value=empty) for k in ("SX", "SY")}
        self.fit = {k: builder.aIn(n + k, initial_value=NAN, PREC=4, DESC=desc) for k, desc in (
            ("DX_DI", "Centroid X per unit of setpoint"), ("DY_DI", "Centroid Y per unit of setpoint"),
            ("BEST_X", "Setpoint of the smallest sigma X"), ("BEST_Y", "Setpoint of the smallest sigma Y"),
            ("MIN_SX", "Smallest sigma X, fitted"), ("MIN_SY", "Smallest sigma Y, fitted"))}

    # --- from the IOC's thread: never wait here
    def start(self):
        if self.thread and self.thread.is_alive():
            self.msg.set("a scan is running: stop it first")
            return
        if not self.ioc.scan_enable:
            self.msg.set("scans disabled: scan_enable in values")
            return
        if any(m.running() for m in self.movers):
            self.msg.set("a spectrometer is centring the spot")
            return
        if self.save.get() and any(s.running() for s in self.snapshots):
            self.msg.set("camera images are being saved: wait for it")
            return
        self.stop.clear()
        # at once, before the thread: nobody reads the last scan's state, step or results as this one's
        self.step.set(0)
        self.progress.set(0)
        self.state.set(RUNNING)
        self.thread = threading.Thread(target=self.run, name="scan", daemon=True)
        self.thread.start()

    def writing_tiff(self):
        return bool(self.thread and self.thread.is_alive() and self.save.get())

    # --- the scan thread
    def _wait(self, seconds):
        if self.stop.wait(seconds):
            raise Stopped

    def blockers(self, screen, element, moving=False, saturated=False, dark=False):
        """Every reason the scan cannot start (moving=False) or go on (moving=True: the scanned magnet's readback
        may lag its setpoint). Empty: it can. saturated=True: a saturated spot is good enough (only its position
        is used, and the fit leaves the saturated pixels out). dark=True: no light is good enough too (the spectrometer
        searching for the spot with its dipole)."""
        found = []
        if not self.ioc.scan_enable:
            found.append("scans disabled: scan_enable in values")
        if element is None:
            found.append(f"choose a magnet of {screen.name}")
        usable = (LIGHT, SATURATED) if saturated else (LIGHT,)
        if screen.values["STATUS"] not in (usable + (NO_LIGHT,) if dark else usable):
            found.append(f"{screen.name}: {screen.values['MSG']}")
        if screen.conf.inserted_pv and screen.inserted is not True:
            found.append(f"{screen.name} is not inserted")
        if screen.conf.charge_pv and not screen.charge_up:
            found.append(f"{screen.name} charge does not answer")
        for e in screen.elements:
            problem = e.problem(self.ioc, compare=not (moving and e is element))
            if problem:
                found.append(problem)
        return found

    def _selected(self):
        screen = self.screens[int(self.screen.get())]
        name = self.element.get().strip()
        return screen, next((e for e in screen.elements if e.name == name), None)

    def watch(self):
        """READY and BLOCK, for the screen and magnet chosen, while no scan runs. Compared with the records, not with
        what this loop last wrote: a scan writes them too. ELEMENTS, the magnets of the screen chosen."""
        while True:
            try:
                names = " ".join(e.name for e in self.screens[int(self.screen.get())].elements)
                if names != self.elements.get():
                    self.elements.set(names)
            except Exception:
                pass
            if not (self.thread and self.thread.is_alive()):
                try:
                    found = self.blockers(*self._selected())
                except Exception as e:
                    found = [f"error: {e!r}"]
                text = "; ".join(found)[:511]
                if text != self.block.get() or self.ready.get() != int(not found):
                    self.block.set(text)
                    self.ready.set(int(not found))
            time.sleep(0.5)

    def _choose(self):
        screen = self.screens[int(self.screen.get())]
        name = self.element.get().strip()
        element = next((e for e in screen.elements if e.name == name), None)
        if element is None:
            raise ScanError(f"{name or 'no magnet'} is not in {screen.name}'s list")
        first, last, steps = self.start_at.get(), self.end_at.get(), int(self.steps.get())
        low, high = element.spec.get("min"), element.spec.get("max")
        if low is not None and min(first, last) < low or high is not None and max(first, last) > high:
            raise ScanError(f"{name}: limits {low}..{high}")
        if first == last:
            raise ScanError("FROM and TO are the same")
        return screen, element, np.linspace(first, last, steps)

    def _check(self, screen, element, moving=True):
        """Stop at the first fault or error: SCAN:MSG says it, SCAN:BLOCK lists them all."""
        if element.rb is None or element.sp is None:
            found = [f"{element.name} does not answer"]
        else:
            found = self.blockers(screen, element, moving)
        if found:
            self.block.set("; ".join(found)[:511])
            self.ready.set(0)
            raise ScanError(found[0])

    def _reach(self, screen, element, value):
        """Wait for the readback to arrive at the setpoint; a fault meanwhile stops the scan at once."""
        end = time.monotonic() + self.ioc.scan_timeout
        while True:
            rb = element.rb
            near = self.ioc.element_tolerance + self.ioc.element_tolerance_rel * abs(value)
            if rb is not None and abs(rb - value) <= near:
                return
            if time.monotonic() > end:
                raise ScanError(f"{element.name} did not reach {value:.4g}")
            self._check(screen, element)
            self._wait(0.1)

    def _written(self, screen, element, tiff):
        """Wait for the camera to finish writing the images of the step."""
        end = time.monotonic() + self.ioc.scan_timeout
        while True:
            try:
                if tiff.done():
                    return
            except TiffError as e:
                raise ScanError(str(e)) from None
            except Exception:
                raise ScanError("TIFF plugin does not answer") from None
            if time.monotonic() > end:
                raise ScanError("TIFF images not written in time")
            self._check(screen, element)
            self._wait(0.1)

    def _measure(self, screen, element, after):
        """Mean of FIT x, y, sx, sy over SHOTS images arrived after a time."""
        taken, seen, end = [], None, time.monotonic() + self.ioc.scan_timeout
        while len(taken) < int(self.shots.get()):
            frame, arrived, status, numbers = screen.latest
            if frame != seen and arrived >= after:
                seen = frame
                if status != LIGHT or not np.all(np.isfinite(numbers)):
                    raise ScanError(f"no usable spot on {screen.name}")
                taken.append(numbers)
                end = time.monotonic() + self.ioc.scan_timeout
            elif time.monotonic() > end:
                raise ScanError(f"no new image from {screen.name}")
            self._check(screen, element)
            self._wait(0.05)
        return np.mean(taken, axis=0)

    def run(self):
        screen = element = start = tiff = None
        status, text = FAILED, ""
        began, data, readback, others, moved = time.time(), None, [], {}, False
        try:
            self.state.set(RUNNING)
            self.msg.set("starting")
            screen, element, currents = self._choose()
            self._check(screen, element, moving=False)      # before: everything right, the magnet where it is told
            self.ready.set(0)
            self.block.set("a scan is running")
            start = element.sp
            others = {e.name: (e.spec["pv"], e.sp, e.rb) for e in screen.elements}
            self.what.set(f"{screen.name} {element.name}")
            data = {k: np.full(len(currents), NAN) for k in RESULTS}
            data["I"][:] = currents
            readback = [NAN] * len(currents)
            for k in RESULTS:
                self.data[k].set(padded(data[k]))
            for k in self.fit:
                self.fit[k].set(NAN)
            sp = element.spec["pv"] + self.ioc.element_sp
            index, written = None, 0
            if self.save.get():
                folder = os.path.join(self.tiff_path.get().strip(),
                                      time.strftime("%Y%m%d-%H%M%S") + f"_{screen.name}_{element.name}")
                tiff = CameraTiff(self.channels, screen.conf.pv + self.ioc.scan_tiff_plugin + ":",
                                  self.ioc.scan_timeout)
                self.msg.set(f"preparing the TIFF plugin of {screen.name}")
                try:
                    tiff.prepare(folder)
                except TiffError as e:
                    tiff = None             # nothing to put back: prepare already did
                    raise ScanError(str(e)) from None
                self.tiff_dir.set(folder)
                self.tiff_last.set("")
                self.tiff_files.set(0)
                index = Index(folder, [f"screen {screen.name}, magnet {element.name} ({element.spec['pv']})",
                                       f"from {currents[0]:g} to {currents[-1]:g} in {len(currents)} steps, "
                                       f"{int(self.shots.get())} images per step",
                                       "started " + time.strftime("%Y-%m-%d %H:%M:%S %Z"),
                                       "SIMULATION" if getattr(self.ioc, "simulate", False) else "real"])
            for n, value in enumerate(currents):
                self.msg.set(f"step {n + 1}/{len(currents)}: {element.name} {value:.4g}")
                moved = True
                self.channels.put(sp, float(value))
                self._reach(screen, element, value)
                self._wait(self.settle.get())
                files = tiff.start(f"{screen.name}_{element.name}_{n + 1:03d}", int(self.shots.get())) if tiff else []
                x, y, sx, sy = self._measure(screen, element, time.time())
                readback[n] = element.rb if element.rb is not None else NAN
                if tiff:
                    self._written(screen, element, tiff)
                    written += len(files)
                    self.tiff_files.set(written)
                    self.tiff_last.set(files[-1])
                    index.add({"step": n + 1, "setpoint": float(value), "readback": element.rb, "x": x, "y": y,
                               "sx": sx, "sy": sy, "units": screen.egu,
                               "files": " ".join(os.path.basename(f) for f in files)})
                for k, v in zip(("X", "Y", "SX", "SY"), (x, y, sx, sy)):
                    data[k][n] = v
                    self.data[k].set(padded(data[k]))
                self.step.set(n + 1)
                self.progress.set(100 * (n + 1) / len(currents))
            self.analyse(data)
            status, text = DONE, "done"
        except Stopped:
            status, text = STOPPED, "stopped"
        except ScanError as e:
            text = str(e)
        except Exception as e:      # the setpoint must still go back
            text = f"error: {e!r}"
            print(f"scan: {e!r}", flush=True)
        finally:
            if tiff:
                tiff.restore()
            if moved and start is not None and (status != DONE or self.restore.get()):     # never written: untouched
                try:
                    self.channels.put(element.spec["pv"] + self.ioc.element_sp, float(start))
                    text += f", {element.name} back to {start:.4g}" if status != DONE else ", setpoint back"
                except Exception as e:
                    text = f"{element.name} NOT restored: {e!r}"
                    status = FAILED
                    print(f"scan: {element.name} not restored to {start}: {e!r}", flush=True)
            if data is not None and np.isfinite(data["X"]).any():
                self.last = {"screen": screen, "element": element, "data": data, "readback": readback,
                             "others": others, "began": began, "ended": time.time(), "state": STATES[status][0],
                             "msg": text, "settle": self.settle.get(), "shots": int(self.shots.get()),
                             "fit": {k: r.get() for k, r in self.fit.items()},
                             "fitted": {k: fitted_sigma(data["I"], data[k]) for k in ("SX", "SY")},
                             "tiff": self.tiff_dir.get() if self.save.get() else ""}
                if self.dump_on.get():
                    try:
                        self.dump_file.set(self.dump(self.last))
                    except Exception as e:
                        text += f"; file not written: {e}"
            self.msg.set(text)
            self.state.set(status)

    # --- scan files
    def dump_last(self):
        """SCAN:DUMP: the last scan, to a file, now (from the IOC's thread: a small file, no waiting)."""
        if self.last is None:
            self.msg.set("no scan to write yet")
            return
        try:
            path = self.dump(self.last)
        except Exception as e:
            self.msg.set(f"file not written: {e}")
            return
        self.dump_file.set(path)
        self.msg.set(f"written {path}")

    def dump(self, last):
        """CSV: '#' lines with the settings, the magnets at the start and the results, then one row per step."""
        folder = self.dump_path.get().strip()
        if not folder:
            raise OSError("no folder: SCAN:SAVE:PATH")
        os.makedirs(folder, exist_ok=True)
        screen, element, data = last["screen"], last["element"], last["data"]
        name = time.strftime("%Y%m%d-%H%M%S", time.localtime(last["began"])) + f"_{screen.name}_{element.name}.csv"
        path = os.path.join(folder, name)
        when = lambda t: time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(t))  # noqa: E731
        i = data["I"]
        head = [f"beam-image scan, {'SIMULATION' if getattr(self.ioc, 'simulate', False) else 'real'}",
                f"screen {screen.name} ({screen.conf.pv}), units {screen.egu}",
                f"magnet {element.name} ({element.spec['pv']}, {element.spec.get('type', '')})",
                f"from {i[0]:g} to {i[-1]:g} in {len(i)} steps, settle {last['settle']:g} s, "
                f"{last['shots']} images per step",
                f"started {when(last['began'])}, ended {when(last['ended'])}: {last['state']} ({last['msg']})"]
        head += [f"at start {n} ({pv}): setpoint {_num(sp)}, readback {_num(rb)}"
                 for n, (pv, sp, rb) in last["others"].items()]
        head += [f"result {k} {_num(v)}" for k, v in last["fit"].items()]
        if last["tiff"]:
            head.append(f"images {last['tiff']}")
        tmp = path + ".part"
        with open(tmp, "w", newline="") as f:
            for h in head:
                f.write("# " + h + "\n")
            w = csv.writer(f)
            w.writerow(["step", "setpoint", "readback", "x", "y", "sx", "sy", "sx_fit", "sy_fit"])
            for n in range(len(i)):
                if not np.isfinite(data["X"][n]):
                    continue
                w.writerow([n + 1] + [_num(v) for v in (i[n], last["readback"][n], data["X"][n], data["Y"][n],
                                                         data["SX"][n], data["SY"][n], last["fitted"]["SX"][n],
                                                         last["fitted"]["SY"][n])])
        os.replace(tmp, path)
        return path

    def analyse(self, data):
        i = data["I"]
        self.fit["DX_DI"].set(line(i, data["X"]))
        self.fit["DY_DI"].set(line(i, data["Y"]))
        for axis in ("X", "Y"):
            best, smallest, fitted = waist(i, data["S" + axis])
            self.fit["BEST_" + axis].set(best)
            self.fit["MIN_S" + axis].set(smallest)
            self.fitted["S" + axis].set(padded(fitted))
