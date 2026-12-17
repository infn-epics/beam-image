"""TIFF images of a scan: written by the camera's own areaDetector TIFF plugin, full size and raw, on its file system.

During a scan with SCAN:TIFF = YES the plugin is borrowed: its settings are kept, it is pointed at a folder of its own
for the scan, and at each step it writes as many images as the fit averages; afterwards it is put back as it was.
An ``index.csv`` beside the images gives, for each step, setpoint, readback, the fit and the file names - written by
this IOC when it sees the same folder (same mount), otherwise its rows are only in the IOC's log.

A simulated camera has a simulated plugin (sim.py), which writes real files with ``write_tiff``.
"""
import csv
import os
import struct
import time

import numpy as np

FIELDS = ("FilePath", "FileName", "FileTemplate", "FileWriteMode", "NumCapture", "AutoIncrement", "FileNumber",
          "EnableCallbacks")
STRINGS = {"FilePath", "FileName", "FileTemplate", "FullFileName", "WriteMessage"}
TEMPLATE = "%s%s_%3.3d.tiff"
STREAM = 2


class TiffError(Exception):
    """The images cannot be written: the scan must not go on."""


def write_tiff(path, image, description=""):
    """An uncompressed greyscale TIFF, 8 or 16 bits, as one strip."""
    image = np.ascontiguousarray(image)
    if image.dtype not in (np.uint8, np.uint16):
        image = np.clip(image, 0, 65535).astype(np.uint16)
    h, w = image.shape
    data = image.astype(image.dtype.newbyteorder("<")).tobytes()
    text = description.encode("ascii", "replace") + b"\0"
    tags = [(256, 4, 1, w), (257, 4, 1, h), (258, 3, 1, image.itemsize * 8), (259, 3, 1, 1), (262, 3, 1, 1),
            (270, 2, len(text), None), (273, 4, 1, None), (277, 3, 1, 1), (278, 4, 1, h), (279, 4, 1, len(data)),
            (339, 3, 1, 1)]
    ifd_at = 8
    ifd_size = 2 + 12 * len(tags) + 4
    text_at = ifd_at + ifd_size
    data_at = text_at + len(text) + (len(text) % 2)
    ifd = struct.pack("<H", len(tags))
    for tag, kind, count, value in tags:
        value = {270: text_at, 273: data_at}.get(tag, value)
        packed = struct.pack("<HH", value, 0) if kind == 3 else struct.pack("<I", value)
        ifd += struct.pack("<HHI", tag, kind, count) + packed
    ifd += struct.pack("<I", 0)
    with open(path, "wb") as f:
        f.write(b"II*\0" + struct.pack("<I", ifd_at) + ifd + text + b"\0" * (len(text) % 2) + data)


class CameraTiff:
    """The TIFF plugin of one camera, driven through the IOC's channels (Monitor): get and put of its PVs."""

    def __init__(self, channels, prefix, timeout):
        self.channels, self.prefix, self.timeout = channels, prefix, timeout     # prefix: <camera>:TIFF1:
        self.saved, self.folder = None, None

    def _get(self, field):
        return self.channels.get(self.prefix + field, string=field.split("_")[0] in STRINGS)

    def _put(self, field, value):
        self.channels.put(self.prefix + field, value)

    def prepare(self, folder):
        """Keep the plugin's settings, point it at the folder; raise TiffError if it cannot write there."""
        try:
            self.saved = {f: self._get(f + "_RBV") for f in FIELDS}
        except Exception:
            raise TiffError(f"TIFF plugin {self.prefix[:-1]} does not answer") from None
        self.folder = folder.rstrip("/") + "/"
        try:
            self._put("CreateDirectory", -5)        # older plugins have no such PV: then the folder must exist
        except Exception:
            pass
        for field, value in (("EnableCallbacks", 1), ("FileWriteMode", STREAM), ("AutoIncrement", 1),
                             ("FileTemplate", TEMPLATE), ("FilePath", self.folder)):
            self._put(field, value)
        end = time.monotonic() + self.timeout
        while time.monotonic() < end:
            if int(self._get("FilePathExists_RBV") or 0):
                return
            time.sleep(0.2)
        self.restore()
        raise TiffError(f"camera cannot write in {self.folder}")

    def start(self, name, count):
        """Begin writing the next count images as <name>_001.tiff ..."""
        self._put("FileName", name)
        self._put("FileNumber", 1)
        self._put("NumCapture", int(count))
        self._put("Capture", 1)
        return [f"{self.folder}{name}_{i:03d}.tiff" for i in range(1, int(count) + 1)]

    def done(self):
        """True when written; raises TiffError on a write error."""
        if int(self._get("WriteStatus") or 0):
            raise TiffError(f"TIFF: {self._get('WriteMessage')}")
        return not int(self._get("Capture_RBV") or 0)

    def restore(self):
        """The plugin as it was before the scan. Errors only logged: the scan's own result matters more."""
        if not self.saved:
            return
        try:
            self._put("Capture", 0)
        except Exception:
            pass
        for field in FIELDS:
            try:
                self._put(field, self.saved[field])
            except Exception as e:
                print(f"TIFF plugin {self.prefix}{field} not restored to {self.saved[field]!r}: {e!r}", flush=True)
        self.saved = None


class Index:
    """index.csv of a scan's images, when this IOC can see their folder."""

    COLUMNS = ("step", "setpoint", "readback", "x", "y", "sx", "sy", "units", "files")

    def __init__(self, folder, about):
        self.path = os.path.join(folder, "index.csv") if os.path.isdir(folder) else None
        self.about = about
        if self.path:
            with open(self.path, "w", newline="") as f:
                for line in about:
                    f.write(f"# {line}\n")
                csv.writer(f).writerow(self.COLUMNS)

    def add(self, row):
        values = [row[k] for k in self.COLUMNS]
        if self.path:
            with open(self.path, "a", newline="") as f:
                csv.writer(f).writerow(values)
        else:
            print("scan image index: " + ",".join(map(str, values)), flush=True)
