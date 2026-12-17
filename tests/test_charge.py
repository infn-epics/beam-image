"""Summing the charge, checking the magnets of a screen, fitting a scan. No EPICS."""
import json
import time

import numpy as np
from types import SimpleNamespace

import pytest

pytest.importorskip("softioc")
from beamimage_ioc.ioc import (MAX_SHOTS, ChargeFile, Element, Tally, charge_path, parse_elements,  # noqa: E402
                               watch_trigger)


class Screen:
    def __init__(self):
        self.counted = []

    def count(self, shots):
        self.counted.append(shots)


class Monitor:
    def __call__(self, pv, callback):
        self.pv, self.cb = pv, callback


def test_trigger_counts_the_shots():
    """The value found on connecting, and after a disconnection, is not a shot; a reset counter is not either."""
    monitor, screens = Monitor(), [Screen(), Screen()]
    watch_trigger("EVR:CNT", monitor, screens)
    for v in (100, 101, 103, 103, None, 500, 501, 0, 1, 1 + MAX_SHOTS + 1):
        monitor.cb(None if v is None else float(v))
    assert monitor.pv == "EVR:CNT"
    assert screens[0].counted == screens[1].counted == [1, 2, 1, 1]


def test_tally():
    t = Tally({"total": 5.0, "shots": 2, "since": 1000.0})
    t.add(1.5, 2)
    assert (t.total, t.shots, t.since, t.changed) == (8.0, 4, 1000.0, True)
    assert t.state() == {"total": 8.0, "shots": 4, "since": 1000.0} and not t.changed
    t.reset()
    assert (t.total, t.shots) == (0.0, 0) and time.time() - t.since < 5


def test_charge_file(tmp_path):
    path = tmp_path / "charge.json"
    store = ChargeFile(path)
    assert store.load() == {}
    screens = [SimpleNamespace(name="SCN01", tally=Tally()), SimpleNamespace(name="SCN02", tally=Tally())]
    screens[0].tally.add(12.5, 1)
    store.save(screens)
    saved = store.load()
    assert saved["SCN01"]["total"] == 12.5 and saved["SCN02"]["shots"] == 0
    assert Tally(saved["SCN01"]).total == 12.5
    path.write_text("{broken")
    assert store.load() == {}, "a damaged file starts from 0, it does not stop the IOC"
    assert json.loads(json.dumps(saved))     # plain JSON


def test_charge_path(tmp_path):
    def instance(**kw):
        return SimpleNamespace(charge_file=kw.pop("charge_file", ""), iocname="bi", raw=kw)
    assert charge_path(instance(charge_file="/x/y.json")) == "/x/y.json"
    assert charge_path(instance(autosave_dir=str(tmp_path))) == str(tmp_path / "bi-charge.json")
    assert charge_path(instance(autosave_dir=str(tmp_path / "missing"))) is None
    assert charge_path(instance()) is None


def test_elements_are_checked_at_start():
    found = parse_elements("SCN01", [{"name": "Q1", "pv": "P:Q1", "type": "QUAD", "s": 2.0},
                                     {"name": "X", "pv": "P:X"}])
    assert found == [{"name": "Q1", "pv": "P:Q1", "type": "quad", "s": 2.0},
                     {"name": "X", "pv": "P:X", "type": "other"}]
    assert parse_elements("SCN01", None) == []
    assert parse_elements("SCN01", [{"name": "Q1", "pv": "P", "min": "-5", "max": 5}])[0]["min"] == -5.0
    for bad, why in (([{"name": "Q1"}], "needs a name and a pv"), (["Q1"], "needs a name and a pv"),
                     ([{"name": "Q1", "pv": "P", "type": "octupole"}], "is not one of"),
                     ([{"name": "Q1", "pv": "P"}, {"name": "Q1", "pv": "R"}], "repeated"),
                     ([{"name": "Q1", "pv": "P", "min": "low"}], "is not a number"),
                     ([{"name": "Q1", "pv": "P", "min": 5, "max": 5}], "is not below max")):
        with pytest.raises(ValueError, match=why):
            parse_elements("SCN01", bad)


def test_element_problems():
    ioc = SimpleNamespace(element_state=":STATE_RB", element_state_on=1, element_tolerance=0.05,
                          element_tolerance_rel=0.02)
    e = Element({"name": "Q1", "pv": "P:Q1"})
    assert e.problem(ioc) == "Q1 no answer"
    e.rb, e.sp, e.state = 10.15, 10.0, 1.0
    assert e.problem(ioc) == "", "within 0.05 + 2 % of 10"
    e.rb = 10.3
    assert e.problem(ioc) == "Q1 RB 10.3 SP 10"
    e.state = 3.0
    assert e.problem(ioc) == "Q1 state 3", "interlock, standby... are not on"
    e.state = 0.0
    assert e.problem(ioc) == "Q1 off"
    assert e.problem(SimpleNamespace(**{**vars(ioc), "element_state": ""})) == "Q1 RB 10.3 SP 10", "state not checked"
    assert e.problem(ioc, compare=False) == "Q1 off"
    e.state = 1.0
    assert e.problem(ioc, compare=False) == ""
    limited = Element({"name": "Q1", "pv": "P", "min": 0.0, "max": 20.0})
    limited.rb, limited.sp, limited.state = 22.0, 22.0, 1.0
    assert limited.problem(ioc) == "Q1 SP 22 outside 0..20"
    above = Element({"name": "H", "pv": "P", "max": 2.0})
    above.rb, above.sp, above.state = 3.0, 3.0, 1.0
    assert above.problem(ioc) == "H SP 3 above max"


def test_scan_fits():
    from beamimage_ioc.scan import line, waist
    i = np.linspace(8, 16, 9)
    assert line(i, 3 + 5 * i) == pytest.approx(5)
    assert np.isnan(line(i[:1], i[:1]))
    sigma = np.sqrt(4500 + 900 * (i - 12) ** 2)
    best, smallest, fitted = waist(i, sigma)
    assert (best, smallest) == pytest.approx((12, np.sqrt(4500)))
    assert fitted == pytest.approx(sigma)
    best, smallest, _ = waist(i[:4], sigma[:4])
    assert np.isnan(best) and np.isnan(smallest), "the waist (12 A) is not inside 8..11 A"
    flat = 50 + np.random.default_rng(2).normal(0, 0.3, len(i))
    assert np.isnan(waist(i, flat)[0]), "noise alone has no waist"
    with_gap = sigma.copy()
    with_gap[3] = np.nan
    assert waist(i, with_gap)[0] == pytest.approx(12)


def test_write_tiff(tmp_path):
    tifffile = pytest.importorskip("tifffile")
    for dtype, top in ((np.uint8, 255), (np.uint16, 4095)):
        image = (np.arange(12 * 7).reshape(7, 12) * 37 % top).astype(dtype)
        path = tmp_path / f"{dtype.__name__}.tiff"
        from beamimage_ioc.tiff import write_tiff
        write_tiff(path, image, "step 3")
        with tifffile.TiffFile(path) as t:
            assert (t.asarray() == image).all() and t.asarray().dtype == dtype
            assert t.pages[0].description == "step 3"


class Plugin:
    """PVs of a TIFF plugin, as a dict; Capture ends at once."""

    def __init__(self, exists=1):
        self.pvs = {"P:FilePath_RBV": "/old/", "P:FileName_RBV": "img", "P:FileTemplate_RBV": "%s%s.tif",
                    "P:FileWriteMode_RBV": 0, "P:NumCapture_RBV": 5, "P:AutoIncrement_RBV": 0,
                    "P:FileNumber_RBV": 42, "P:EnableCallbacks_RBV": 0, "P:FilePathExists_RBV": exists,
                    "P:WriteStatus": 0, "P:WriteMessage": "", "P:Capture_RBV": 0}
        self.puts = []

    def get(self, pv, string=False):
        return self.pvs[pv]

    def put(self, pv, value):
        self.puts.append((pv[2:], value))
        if pv[2:] in ("FilePath", "FileName", "NumCapture", "FileNumber"):
            self.pvs[pv + "_RBV"] = value


def test_camera_tiff_borrowed_and_given_back():
    from beamimage_ioc.tiff import CameraTiff, TiffError
    plugin = Plugin()
    tiff = CameraTiff(plugin, "P:", timeout=1)
    tiff.prepare("/data/scans/x")
    assert ("FilePath", "/data/scans/x/") in plugin.puts and ("FileWriteMode", 2) in plugin.puts
    assert tiff.start("SCN01_Q1_001", 2) == ["/data/scans/x/SCN01_Q1_001_001.tiff", "/data/scans/x/SCN01_Q1_001_002.tiff"]
    assert tiff.done()
    plugin.pvs["P:WriteStatus"], plugin.pvs["P:WriteMessage"] = 1, "disk full"
    with pytest.raises(TiffError, match="disk full"):
        tiff.done()
    plugin.puts.clear()
    tiff.restore()
    assert dict(plugin.puts) == {"Capture": 0, "FilePath": "/old/", "FileName": "img", "FileTemplate": "%s%s.tif",
                                 "FileWriteMode": 0, "NumCapture": 5, "AutoIncrement": 0, "FileNumber": 42,
                                 "EnableCallbacks": 0}
    nowhere = Plugin(exists=0)
    with pytest.raises(TiffError, match="cannot write in /x/"):
        CameraTiff(nowhere, "P:", timeout=0.3).prepare("/x")
    assert ("FilePath", "/old/") in nowhere.puts, "given back when it cannot write"
