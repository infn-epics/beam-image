"""Camera images saved on request, from a screen's panel: <screen>:SNAP.

The camera's own TIFF plugin writes them, full size and raw, as in a scan (tiff.py): it is borrowed, pointed at
``<SCAN:TIFF:PATH>/snapshots/<YYYYMMDD>/``, writes SNAP:SHOTS images named ``<name>_<HHMMSS>_NNN.tiff`` and is put
back as it was. ``<name>`` is SNAP:NAME, the screen's name until changed (letters, digits, ``-``, ``.`` and ``_``;
anything else becomes ``_``); the time keeps two saves apart. Saving does not need a spot: an image without beam can be wanted too. Beside the images, when this IOC
sees the folder, ``index.csv`` gets a row per save: time, the fit, charge, and every magnet of the screen.

Not while a scan is writing TIFF images, nor the reverse: the plugin is one.
"""
import csv
import os
import re
import threading
import time

from softioc import builder

from .tiff import CameraTiff, TiffError

IDLE, RUNNING, DONE, FAILED = range(4)
STATES = (("IDLE", 0), ("RUNNING", 0), ("DONE", 0), ("FAILED", 2))


class Snapshot:
    """SNAP:* of one screen, and the thread that saves."""

    def __init__(self, screen, scan, channels, ioc):
        self.screen, self.scan, self.channels, self.ioc = screen, scan, channels, ioc
        n = screen.name + ":SNAP"
        builder.Action(n, on_update=lambda _: self.start(), DESC="Save camera images now")
        self.shots = builder.longOut(n + ":SHOTS", 1, 100, initial_value=1, DESC="Images saved each time")
        self.name = builder.stringOut(n + ":NAME", initial_value=screen.name, DESC="Name of the image files")
        self.state = builder.mbbIn(n + ":STATE", *STATES, initial_value=IDLE)
        self.msg = builder.longStringIn(n + ":MSG", initial_value="", length=400, DESC="What happened")
        self.dir = builder.longStringIn(n + ":DIR", initial_value="", length=320, DESC="Folder of the images")
        self.last = builder.longStringIn(n + ":LAST", initial_value="", length=400, DESC="Last image written")
        self.count = builder.longIn(n + ":FILES", initial_value=0, DESC="Images saved since the IOC started")
        self.thread = None

    def running(self):
        return bool(self.thread and self.thread.is_alive())

    # --- from the IOC's thread: never wait here
    def start(self):
        if self.running():
            self.msg.set("already saving")
            return
        if self.scan.writing_tiff():
            self.msg.set("a scan is writing camera images: wait for it")
            return
        self.state.set(RUNNING)
        self.msg.set("saving")
        self.thread = threading.Thread(target=self.run, name=f"{self.screen.name}-snap", daemon=True)
        self.thread.start()

    # --- the saving thread
    def run(self):
        s, tiff, status = self.screen, None, FAILED
        try:
            now = time.localtime()
            folder = os.path.join(self.scan.tiff_path.get().strip(), "snapshots", time.strftime("%Y%m%d", now))
            numbers = {k: s.values.get(f"FIT:{k}") for k in ("X", "Y", "SX", "SY")}
            tiff = CameraTiff(self.channels, s.conf.pv + self.ioc.scan_tiff_plugin + ":", self.ioc.scan_timeout)
            tiff.prepare(folder)
            self.dir.set(tiff.folder)
            files = tiff.start(f"{file_name(self.name.get(), s.name)}_{time.strftime('%H%M%S', now)}",
                               int(self.shots.get()))
            end = time.monotonic() + self.ioc.scan_timeout
            while not tiff.done():
                if time.monotonic() > end:
                    raise TiffError("images not written in time")
                time.sleep(0.1)
            self.last.set(files[-1])
            self.count.set(self.count.get() + len(files))
            self._index(folder, now, numbers, files)
            status = DONE
            self.msg.set(f"{len(files)} saved at {time.strftime('%H:%M:%S')}")
        except TiffError as e:
            self.msg.set(str(e))
        except Exception as e:
            self.msg.set(f"TIFF plugin does not answer: {e!r}"[:399])
            print(f"{s.name} snapshot: {e!r}", flush=True)
        finally:
            if tiff:
                tiff.restore()
            self.state.set(status)

    def _index(self, folder, now, numbers, files):
        """A row per save in index.csv, when this IOC sees the folder (same mount as the camera)."""
        if not os.path.isdir(folder):
            return
        path = os.path.join(folder, "index.csv")
        elements = [f"{e.name}={'' if e.rb is None else f'{e.rb:.6g}'}" for e in self.screen.elements]
        new = not os.path.exists(path)
        with open(path, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["time", "screen", "status", "x", "y", "sx", "sy", "units", "charge", "magnets", "files"])
            from .ioc import STATES          # the screen's STATUS choices (ioc imports this module)
            status = self.screen.values.get("STATUS")
            status = STATES[status][0] if isinstance(status, int) and 0 <= status < len(STATES) else status
            w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", now), self.screen.name, status,
                        *(_num(numbers[k]) for k in ("X", "Y", "SX", "SY")), self.screen.egu,
                        _num(self.screen.values.get("CHARGE")), " ".join(elements),
                        " ".join(os.path.basename(f) for f in files)])


def file_name(name, default):
    """A safe file name: letters, digits, '-', '.', '_'; the default when nothing is left."""
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", (name or "").strip()).strip("._")
    return name or default


def _num(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return ""
    return "" if v != v else f"{v:.6g}"
