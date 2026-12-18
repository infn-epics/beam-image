"""The IOC simulating a beamline by itself (tests/sim.yaml): no other process, nothing real read or written."""
import math
import subprocess
import sys
import time

import numpy as np
import pytest
import yaml

pytest.importorskip("softioc")
from test_ioc import CLIENT, ROOT, SPEC, IOC, _env, stop, wait  # noqa: E402


@pytest.fixture(scope="module")
def ioc(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("sim")
    config = yaml.safe_load((ROOT / "tests/sim.yaml").read_text())
    config.update(config_dir=str(tmp), period=0.2, stale=3.0)
    (tmp / "config.yaml").write_text(yaml.safe_dump(config))
    port = IOC + 1
    proc = subprocess.Popen([sys.executable, "-m", "epik8s_pyioc.runner", str(tmp / "config.yaml"), "--spec",
                             str(SPEC)], env=_env(port), stdin=subprocess.DEVNULL)
    client = type(CLIENT)("pva", conf={"EPICS_PVA_NAME_SERVERS": f"127.0.0.1:{port}", "EPICS_PVA_ADDR_LIST": "",
                                       "EPICS_PVA_AUTO_ADDR_LIST": "NO"}, useenv=False)
    try:
        assert wait(lambda: client.get("SIMT:BEAM:SCN01:STATUS", timeout=2).raw.value.index == 6, timeout=40), \
            "the simulated SCN01 never shows the beam"
        yield client
        assert proc.poll() is None, "the IOC stopped during the tests"
    finally:
        stop(proc)


def get(client, pv):
    return client.get("SIMT:BEAM:" + pv, timeout=2)


def put(client, pv, value):
    client.put("SIMT:BEAM:" + pv, value, timeout=10)


def state(client, pv):
    v = get(client, pv)
    return v.raw.value.choices[v.raw.value.index]


def start(client, command="SCAN:START", status="SCAN:STATE"):
    """START, and wait until this run has written its STATE: until then STATE is still the last run's."""
    t = time.time()
    put(client, command, 1)
    assert wait(lambda: get(client, status).timestamp >= t - 0.01, timeout=10), command + " not taken"


def scan(client, element, first, last, steps=7):
    for k, v in (("SCREEN", 0), ("ELEMENT", element), ("FROM", first), ("TO", last), ("STEPS", steps),
                 ("SETTLE", 0.5), ("SHOTS", 1)):
        put(client, "SCAN:" + k, v)
    assert wait(lambda: get(client, "SCAN:READY") == 1), get(client, "SCAN:BLOCK")
    start(client)


def test_simulated_everything(ioc):
    """Every PV points to the simulation, never to the real ones of the configuration."""
    assert get(ioc, "SIMULATED") == 1
    elements = __import__("json").loads(get(ioc, "SCN01:ELEM:JSON"))
    assert [e["pv"] for e in elements] == ["SIMT:BEAM:SIM:HCOR01", "SIMT:BEAM:SIM:QUAD01"]
    assert wait(lambda: get(ioc, "SCN01:FIT:X") == pytest.approx(320, abs=1))
    assert wait(lambda: get(ioc, "SCN01:CHARGE") == pytest.approx(80, rel=0.15))
    assert get(ioc, "SCN02:STATUS").raw.value.index == 3, "SCN02 starts out of the beam"
    assert get(ioc, "ACTIVE:NAME") == "SCN01"


def test_beam_stops_on_the_first_screen(ioc):
    put(ioc, "SIM:SCN02:IN", 1)
    try:
        assert wait(lambda: state(ioc, "SCN02:STATUS") == "NO LIGHT"), "SCN01 is in: nothing reaches SCN02"
        put(ioc, "SIM:SCN01:IN", 0)
        assert wait(lambda: state(ioc, "SCN02:STATUS") == "LIGHT" and get(ioc, "ACTIVE:NAME") == "SCN02")
        assert wait(lambda: get(ioc, "SCN02:FIT:X") == pytest.approx(300, abs=1))
    finally:
        put(ioc, "SIM:SCN01:IN", 1)
        put(ioc, "SIM:SCN02:IN", 0)
    assert wait(lambda: state(ioc, "SCN01:STATUS") == "LIGHT")


def test_the_dipole_chooses_the_line(ioc):
    """SCN03 and SCN04 both in after DIP01: the beam, the active screen and the charge go to one of them only."""
    put(ioc, "SIM:SCN01:IN", 0)
    put(ioc, "SIM:SCN03:IN", 1)
    put(ioc, "SIM:SCN04:IN", 1)
    try:
        assert wait(lambda: get(ioc, "ACTIVE:NAME") == "SCN04"), "DIP01 at 0: straight on"
        assert wait(lambda: state(ioc, "SCN04:STATUS") == "LIGHT" and state(ioc, "SCN03:STATUS") == "NO LIGHT")
        shots3, shots4 = get(ioc, "SCN03:CHARGE:SHOTS"), get(ioc, "SCN04:CHARGE:SHOTS")
        assert wait(lambda: get(ioc, "SCN04:CHARGE:SHOTS") >= shots4 + 3)
        assert get(ioc, "SCN03:CHARGE:SHOTS") == shots3, "no charge where the beam is not"
        put(ioc, "SIM:DIP01:CURRENT_SP", 10)
        assert wait(lambda: get(ioc, "ACTIVE:NAME") == "SCN03"), "DIP01 on: the bent line"
        assert wait(lambda: state(ioc, "SCN03:STATUS") == "LIGHT" and state(ioc, "SCN04:STATUS") == "NO LIGHT")
    finally:
        put(ioc, "SIM:DIP01:CURRENT_SP", 0)
        put(ioc, "SIM:SCN03:IN", 0)
        put(ioc, "SIM:SCN04:IN", 0)
        put(ioc, "SIM:SCN01:IN", 1)
    assert wait(lambda: get(ioc, "ACTIVE:NAME") == "SCN01" and state(ioc, "SCN01:STATUS") == "LIGHT")


def test_magnets_move_the_beam(ioc):
    """The corrector ramps (4 A/s) and moves the spot 20 px/A; the panel drives it as a real one."""
    put(ioc, "SIM:HCOR01:CURRENT_SP", 1.0)
    assert wait(lambda: get(ioc, "SIM:HCOR01:CURRENT_RB") == pytest.approx(1.0, abs=0.01))
    assert wait(lambda: get(ioc, "SCN01:FIT:X") == pytest.approx(340, abs=1))
    put(ioc, "SIM:HCOR01:CURRENT_SP", 0.0)
    assert wait(lambda: get(ioc, "SCN01:FIT:X") == pytest.approx(320, abs=1))


def test_scans_on_the_simulation(ioc):
    scan(ioc, "HCOR01", -1.5, 1.5)
    assert wait(lambda: state(ioc, "SCAN:STATE") == "DONE", timeout=90), get(ioc, "SCAN:MSG")
    assert get(ioc, "SCAN:DX_DI") == pytest.approx(20, rel=0.03)
    scan(ioc, "QUAD01", 8, 16, steps=9)
    assert wait(lambda: state(ioc, "SCAN:STATE") == "DONE", timeout=90), get(ioc, "SCAN:MSG")
    assert get(ioc, "SCAN:BEST_X") == pytest.approx(12, abs=0.3), (list(get(ioc, "SCAN:I")[:9]),
                                                                     list(get(ioc, "SCAN:SX")[:9]))
    assert math.isnan(get(ioc, "SCAN:BEST_Y")), "the y waist, 6 A, is outside 8..16"
    assert wait(lambda: get(ioc, "SIM:QUAD01:CURRENT_SP") == 10.0), "setpoint back"


@pytest.mark.parametrize("pv, fault, blocked", [
    ("SIM:QUAD01:FAULT", "INTERLOCK", "QUAD01 state 3"),
    ("SIM:QUAD01:FAULT", "OFF", "QUAD01 off"),
    ("SIM:QUAD01:FAULT", "NO ANSWER", "QUAD01 no answer"),
    ("SIM:HCOR01:FAULT", "OFF", "HCOR01 off"),          # another magnet of the screen blocks too
    ("SIM:SCN01:FAULT", "SATURATED", "SCN01: saturated"),
    ("SIM:SCN01:FAULT", "NO BEAM", "SCN01: no light"),
    ("SIM:SCN01:FAULT", "CAMERA OFF", "SCN01: camera not reachable"),
])
def test_any_fault_blocks_scans(ioc, pv, fault, blocked):
    """Before a scan: READY goes NO and BLOCK says why; START is refused. Then all clear again."""
    for k, v in (("SCREEN", 0), ("ELEMENT", "QUAD01"), ("FROM", 9), ("TO", 11), ("STEPS", 3)):
        put(ioc, "SCAN:" + k, v)
    assert wait(lambda: get(ioc, "SCAN:READY") == 1), get(ioc, "SCAN:BLOCK")
    put(ioc, pv, fault)
    try:
        assert wait(lambda: get(ioc, "SCAN:READY") == 0 and blocked in get(ioc, "SCAN:BLOCK")), get(ioc, "SCAN:BLOCK")
        start(ioc)
        assert wait(lambda: state(ioc, "SCAN:STATE") == "FAILED"), get(ioc, "SCAN:MSG")
        assert get(ioc, "SIM:QUAD01:CURRENT_SP") == 10.0, "nothing was moved"
    finally:
        put(ioc, pv, "NONE")
    assert wait(lambda: get(ioc, "SCAN:READY") == 1, timeout=30), get(ioc, "SCAN:BLOCK")


@pytest.mark.parametrize("pv, fault, why", [
    ("SIM:QUAD01:FAULT", "INTERLOCK", "QUAD01 state 3"),
    ("SIM:QUAD01:FAULT", "STUCK", "QUAD01 did not reach"),
    ("SIM:SCN01:FAULT", "CAMERA STOPPED", "SCN01: old image"),
])
def test_a_fault_during_a_scan_stops_it(ioc, pv, fault, why):
    """The scan stops at once, and puts the magnet back."""
    scan(ioc, "QUAD01", 8, 16, steps=40)
    assert wait(lambda: get(ioc, "SCAN:STEP") >= 2, timeout=60), get(ioc, "SCAN:MSG")
    put(ioc, pv, fault)
    try:
        assert wait(lambda: state(ioc, "SCAN:STATE") == "FAILED", timeout=30), get(ioc, "SCAN:MSG")
        assert get(ioc, "SCAN:MSG").startswith(why), get(ioc, "SCAN:MSG")
        assert get(ioc, "SCAN:MSG").endswith("back to 10"), get(ioc, "SCAN:MSG")
    finally:
        put(ioc, pv, "NONE")
    assert wait(lambda: get(ioc, "SIM:QUAD01:CURRENT_RB") == pytest.approx(10, abs=0.05), timeout=20)
    assert wait(lambda: get(ioc, "SCAN:READY") == 1, timeout=30), get(ioc, "SCAN:BLOCK")


def test_scan_saves_tiff_images(ioc, tmp_path):
    """The camera's TIFF plugin writes SHOTS images per step in a folder of the scan, with index.csv."""
    tifffile = pytest.importorskip("tifffile")
    put(ioc, "SCAN:TIFF:PATH", str(tmp_path))
    put(ioc, "SCAN:TIFF", 1)
    try:
        for k, v in (("SCREEN", 0), ("ELEMENT", "QUAD01"), ("FROM", 8), ("TO", 16), ("STEPS", 3), ("SETTLE", 0.5),
                     ("SHOTS", 2)):
            put(ioc, "SCAN:" + k, v)
        assert wait(lambda: get(ioc, "SCAN:READY") == 1), get(ioc, "SCAN:BLOCK")
        start(ioc)
        assert wait(lambda: state(ioc, "SCAN:STATE") == "DONE", timeout=90), get(ioc, "SCAN:MSG")
    finally:
        put(ioc, "SCAN:TIFF", 0)
    folder, = tmp_path.iterdir()
    assert folder.name.endswith("_SCN01_QUAD01") and get(ioc, "SCAN:TIFF:DIR") == str(folder)
    images = sorted(f.name for f in folder.glob("*.tiff"))
    assert images == [f"SCN01_QUAD01_{s:03d}_{i:03d}.tiff" for s in (1, 2, 3) for i in (1, 2)]
    assert get(ioc, "SCAN:TIFF:FILES") == 6 and get(ioc, "SCAN:TIFF:LAST").endswith("SCN01_QUAD01_003_002.tiff")
    image = tifffile.imread(folder / images[0])
    assert image.shape == (400, 640) and image.dtype == np.uint8 and image.max() > 100, "the beam is in it"
    lines = [line for line in (folder / "index.csv").read_text().splitlines() if not line.startswith("#")]
    assert lines[0] == "step,setpoint,readback,x,y,sx,sy,units,files"
    rows = [line.split(",") for line in lines[1:]]
    assert [float(r[1]) for r in rows] == [8, 12, 16]
    assert rows[1][8] == "SCN01_QUAD01_002_001.tiff SCN01_QUAD01_002_002.tiff"
    assert float(rows[1][5]) < float(rows[0][5]), "sigma x smaller at the waist (12)"


def test_the_magnets_of_the_screen_are_the_choices(ioc):
    config = yaml.safe_load((ROOT / "tests/sim.yaml").read_text())
    for n, device in enumerate(config["devices"][:2]):
        put(ioc, "SCAN:SCREEN", n)
        names = " ".join(e["name"] for e in device.get("elements", []))
        assert wait(lambda: get(ioc, "SCAN:ELEMENTS") == names), (get(ioc, "SCAN:ELEMENTS"), names)
    put(ioc, "SCAN:SCREEN", 0)


def test_scan_written_to_a_file(ioc, tmp_path):
    """Each scan to a CSV file: settings, magnets at the start and results in '#' lines, a row per step."""
    put(ioc, "SCAN:SAVE:PATH", str(tmp_path / "scans"))
    put(ioc, "SCAN:SAVE", 1)
    scan(ioc, "QUAD01", 8, 16, steps=5)
    assert wait(lambda: state(ioc, "SCAN:STATE") == "DONE", timeout=90), get(ioc, "SCAN:MSG")
    path, = (tmp_path / "scans").iterdir()
    assert path.name.endswith("_SCN01_QUAD01.csv") and get(ioc, "SCAN:SAVE:FILE") == str(path)
    text = path.read_text().splitlines()
    head = [line for line in text if line.startswith("# ")]
    assert any(line.startswith("# magnet QUAD01 (") for line in head)
    assert any(line.startswith("# at start HCOR01 ") for line in head), "every magnet of the screen at the start"
    best = [line for line in head if line.startswith("# result BEST_X ")][0]
    assert float(best.split()[-1]) == pytest.approx(12, abs=0.3)
    rows = [line.split(",") for line in text if not line.startswith("#")]
    assert rows[0] == ["step", "setpoint", "readback", "x", "y", "sx", "sy", "sx_fit", "sy_fit"]
    assert [float(r[1]) for r in rows[1:]] == [8, 10, 12, 14, 16]
    assert all(abs(float(r[2]) - float(r[1])) < 0.2 for r in rows[1:]), "the readback of each step"
    path.unlink()
    put(ioc, "SCAN:DUMP", 1)
    assert wait(lambda: path.exists()), get(ioc, "SCAN:MSG")
    assert get(ioc, "SCAN:MSG") == f"written {path}"


def test_camera_images_saved_from_the_panel(ioc, tmp_path):
    """SNAP: the camera's TIFF plugin writes SHOTS images in <TIFF:PATH>/snapshots/<day>, a row in index.csv."""
    tifffile = pytest.importorskip("tifffile")
    put(ioc, "SCAN:TIFF:PATH", str(tmp_path))
    put(ioc, "SCN01:SNAP:SHOTS", 2)
    t = time.time()
    put(ioc, "SCN01:SNAP", 1)
    assert wait(lambda: get(ioc, "SCN01:SNAP:STATE").timestamp >= t - 0.01 and state(ioc, "SCN01:SNAP:STATE") == "DONE",
                timeout=30), get(ioc, "SCN01:SNAP:MSG")
    day, = (tmp_path / "snapshots").iterdir()
    images = sorted(f.name for f in day.glob("*.tiff"))
    assert len(images) == 2 and images[0].startswith("SCN01_") and images[1].endswith("_002.tiff")
    assert get(ioc, "SCN01:SNAP:LAST").endswith(images[1]) and get(ioc, "SCN01:SNAP:FILES") == 2
    assert tifffile.imread(day / images[0]).max() > 100, "the beam is in it"
    rows = (day / "index.csv").read_text().splitlines()
    assert rows[0].startswith("time,screen,status,x,y") and ",SCN01,LIGHT," in rows[1] and "HCOR01=" in rows[1]
    put(ioc, "SCN01:SNAP:SHOTS", 1)
    put(ioc, "SCN01:SNAP:NAME", "laser off/2")          # a name of one's own; the slash becomes _
    t = time.time()
    put(ioc, "SCN01:SNAP", 1)
    assert wait(lambda: get(ioc, "SCN01:SNAP:STATE").timestamp >= t - 0.01 and state(ioc, "SCN01:SNAP:STATE") == "DONE",
                timeout=30), get(ioc, "SCN01:SNAP:MSG")
    named = sorted(f.name for f in day.glob("laser_off_2_*.tiff"))
    assert len(named) == 1 and named[0].endswith("_001.tiff"), sorted(f.name for f in day.iterdir())
    put(ioc, "SCN01:SNAP:NAME", "SCN01")


def test_tiff_that_cannot_be_written_blocks_the_scan(ioc):
    """A folder the camera cannot write in: the scan does not start, nothing moved."""
    put(ioc, "SCAN:TIFF:PATH", "/beam-image-test-not-writable")
    put(ioc, "SCAN:TIFF", 1)
    try:
        for k, v in (("SCREEN", 0), ("ELEMENT", "QUAD01"), ("FROM", 8), ("TO", 16), ("STEPS", 3)):
            put(ioc, "SCAN:" + k, v)
        assert wait(lambda: get(ioc, "SCAN:READY") == 1), get(ioc, "SCAN:BLOCK")
        written = get(ioc, "SIM:QUAD01:CURRENT_SP").timestamp
        start(ioc)
        assert wait(lambda: state(ioc, "SCAN:STATE") == "FAILED", timeout=30), get(ioc, "SCAN:MSG")
        msg = get(ioc, "SCAN:MSG")
        assert msg.startswith("camera cannot write in /beam-image-test-not-writable/") and msg.endswith("_QUAD01/"), msg
        assert get(ioc, "SIM:QUAD01:CURRENT_SP") == 10.0, "nothing was moved"
        assert get(ioc, "SIM:QUAD01:CURRENT_SP").timestamp == written, "nor written"
    finally:
        put(ioc, "SCAN:TIFF", 0)


def test_spectrometer(ioc):
    """Energy, peak and spread of the beam on SCN03; CENTER moves only DIP01 until the spot is on X0."""
    from beamimage_ioc.spectro import Calibration
    cal = Calibration({"angle_deg": 24, "calibration": {"k": 0.0015}})
    put(ioc, "SIM:SCN01:IN", 0)
    put(ioc, "SIM:SCN03:IN", 1)
    put(ioc, "SIM:DIP01:CURRENT_SP", 10.6)
    try:
        assert wait(lambda: get(ioc, "SIM:DIP01:CURRENT_RB") == pytest.approx(10.6, abs=0.01))
        assert wait(lambda: state(ioc, "SCN03:STATUS") == "LIGHT" and get(ioc, "SCN03:FIT:X") < 200)
        time.sleep(1.5)
        assert get(ioc, "SCN03:UNITS") == "mm"
        assert get(ioc, "SCN03:SPEC:E0") == pytest.approx(cal.kinetic(cal.momentum(10.6)), rel=1e-4)
        assert get(ioc, "SCN03:SPEC:E") == pytest.approx(11.31, abs=0.03)
        assert get(ioc, "SCN03:SPEC:E_PEAK") == pytest.approx(11.31, abs=0.06)
        assert get(ioc, "SCN03:SPEC:SPREAD") == pytest.approx(0.5, abs=0.05), "0.5 % with sigma0 taken out"
        assert get(ioc, "SCN03:SPEC:I_CENTER") == pytest.approx(11.0, abs=0.02)
        start(ioc, "SCN03:SPEC:CENTER", "SCN03:SPEC:STATE")
        assert wait(lambda: state(ioc, "SCN03:SPEC:STATE") == "DONE", timeout=60), get(ioc, "SCN03:SPEC:MSG")
        assert get(ioc, "SIM:DIP01:CURRENT_SP") == pytest.approx(11.0, abs=0.02), "only the dipole, to the centre"
        assert wait(lambda: abs(get(ioc, "SCN03:FIT:X") - 320) <= 3)
        assert get(ioc, "SCN03:SPEC:E") == pytest.approx(get(ioc, "SCN03:SPEC:E0"), abs=0.02)
    finally:
        put(ioc, "SIM:DIP01:CURRENT_SP", 0)
        put(ioc, "SIM:SCN03:IN", 0)
        put(ioc, "SIM:SCN01:IN", 1)
    assert wait(lambda: get(ioc, "ACTIVE:NAME") == "SCN01" and state(ioc, "SCN01:STATUS") == "LIGHT")


def test_spectrometer_searches_from_zero(ioc):
    """CENTER from DIP01 at 0 A (SCN03 off the beam path, no light): it raises the dipole from there until the spot
    appears, then centres it."""
    put(ioc, "SIM:SCN01:IN", 0)
    put(ioc, "SIM:SCN03:IN", 1)
    put(ioc, "SIM:DIP01:CURRENT_SP", 0)
    try:
        assert wait(lambda: get(ioc, "SIM:DIP01:CURRENT_RB") == pytest.approx(0, abs=0.01))
        assert wait(lambda: state(ioc, "SCN03:STATUS") == "NO LIGHT")
        start(ioc, "SCN03:SPEC:CENTER", "SCN03:SPEC:STATE")
        assert wait(lambda: get(ioc, "SCN03:SPEC:MSG").startswith("searching: DIP01 0 -> 1"), timeout=10), \
            get(ioc, "SCN03:SPEC:MSG")
        assert wait(lambda: state(ioc, "SCN03:SPEC:STATE") == "DONE", timeout=120), get(ioc, "SCN03:SPEC:MSG")
        assert get(ioc, "SIM:DIP01:CURRENT_SP") == pytest.approx(11.0, abs=0.05), "searched, then centred"
    finally:
        put(ioc, "SIM:DIP01:CURRENT_SP", 0)
        put(ioc, "SIM:SCN03:IN", 0)
        put(ioc, "SIM:SCN01:IN", 1)
    assert wait(lambda: get(ioc, "ACTIVE:NAME") == "SCN01" and state(ioc, "SCN01:STATUS") == "LIGHT")


def test_spectrometer_on_a_saturated_spot(ioc):
    """Saturated: energy and centring still work (the fit leaves the saturated pixels out); the spread is flagged."""
    put(ioc, "SIM:SCN01:IN", 0)
    put(ioc, "SIM:SCN03:IN", 1)
    put(ioc, "SIM:DIP01:CURRENT_SP", 10.6)
    try:
        assert wait(lambda: get(ioc, "SIM:DIP01:CURRENT_RB") == pytest.approx(10.6, abs=0.01))
        put(ioc, "SIM:SCN03:FAULT", "SATURATED")
        assert wait(lambda: state(ioc, "SCN03:STATUS") == "SATURATED")
        time.sleep(1.5)
        assert get(ioc, "SCN03:SPEC:E") == pytest.approx(11.31, abs=0.05)
        assert get(ioc, "SCN03:SPEC:SPREAD").severity == 1, "the spread of a saturated spot is not reliable"
        assert get(ioc, "SCN03:SPEC:E").severity == 0
        start(ioc, "SCN03:SPEC:CENTER", "SCN03:SPEC:STATE")
        assert wait(lambda: state(ioc, "SCN03:SPEC:STATE") == "DONE", timeout=60), get(ioc, "SCN03:SPEC:MSG")
        assert get(ioc, "SIM:DIP01:CURRENT_SP") == pytest.approx(11.0, abs=0.05)
    finally:
        put(ioc, "SIM:SCN03:FAULT", "NONE")
        put(ioc, "SIM:DIP01:CURRENT_SP", 0)
        put(ioc, "SIM:SCN03:IN", 0)
        put(ioc, "SIM:SCN01:IN", 1)
    assert wait(lambda: get(ioc, "ACTIVE:NAME") == "SCN01" and state(ioc, "SCN01:STATUS") == "LIGHT")


def test_spectrometer_refuses_and_puts_back(ioc):
    """A fault while centring stops it and puts DIP01 back; with the spot gone it does not start."""
    put(ioc, "SIM:SCN01:IN", 0)
    put(ioc, "SIM:SCN03:IN", 1)
    put(ioc, "SIM:DIP01:CURRENT_SP", 10.6)
    try:
        assert wait(lambda: state(ioc, "SCN03:STATUS") == "LIGHT")
        put(ioc, "SCN03:SPEC:MAX_STEP", 0.02)           # slow: time to break it
        start(ioc, "SCN03:SPEC:CENTER", "SCN03:SPEC:STATE")
        assert wait(lambda: "move 2" in get(ioc, "SCN03:SPEC:MSG"), timeout=30), get(ioc, "SCN03:SPEC:MSG")
        put(ioc, "SIM:DIP01:FAULT", "INTERLOCK")
        assert wait(lambda: state(ioc, "SCN03:SPEC:STATE") == "FAILED", timeout=30), get(ioc, "SCN03:SPEC:MSG")
        assert get(ioc, "SCN03:SPEC:MSG").endswith("back to 10.6"), get(ioc, "SCN03:SPEC:MSG")
        put(ioc, "SIM:DIP01:FAULT", "NONE")
        assert wait(lambda: get(ioc, "SIM:DIP01:STATE_RB") == 1)
        put(ioc, "SIM:SCN03:FAULT", "NO BEAM")
        assert wait(lambda: state(ioc, "SCN03:STATUS") == "NO LIGHT")
        put(ioc, "SCN03:SPEC:SEARCH_STEP", 5)           # no spot anywhere: it searches up to the max, then gives up
        start(ioc, "SCN03:SPEC:CENTER", "SCN03:SPEC:STATE")
        assert wait(lambda: state(ioc, "SCN03:SPEC:STATE") == "FAILED", timeout=60), get(ioc, "SCN03:SPEC:MSG")
        msg = get(ioc, "SCN03:SPEC:MSG")
        assert msg.startswith("no spot on SCN03 with DIP01 up to 20") and msg.endswith("back to 10.6"), msg
        assert wait(lambda: get(ioc, "SIM:DIP01:CURRENT_SP") == pytest.approx(10.6, abs=0.01))
        put(ioc, "SIM:SCN03:FAULT", "NONE")
        put(ioc, "SIM:SCN03:IN", 0)                     # a fault other than no light: refused, the dipole not written
        assert wait(lambda: state(ioc, "SCN03:STATUS") == "SCREEN OUT")
        written = get(ioc, "SIM:DIP01:CURRENT_SP").timestamp
        start(ioc, "SCN03:SPEC:CENTER", "SCN03:SPEC:STATE")
        assert wait(lambda: state(ioc, "SCN03:SPEC:STATE") == "FAILED"), get(ioc, "SCN03:SPEC:MSG")
        assert "back to" not in get(ioc, "SCN03:SPEC:MSG"), get(ioc, "SCN03:SPEC:MSG")
        assert get(ioc, "SIM:DIP01:CURRENT_SP").timestamp == written, "refused before moving: the dipole not written"
    finally:
        put(ioc, "SIM:SCN03:FAULT", "NONE")
        put(ioc, "SIM:DIP01:FAULT", "NONE")
        put(ioc, "SCN03:SPEC:MAX_STEP", 0.3)
        put(ioc, "SCN03:SPEC:SEARCH_STEP", 1)
        put(ioc, "SIM:DIP01:CURRENT_SP", 0)
        put(ioc, "SIM:SCN03:IN", 0)
        put(ioc, "SIM:SCN01:IN", 1)
    assert wait(lambda: get(ioc, "ACTIVE:NAME") == "SCN01" and state(ioc, "SCN01:STATUS") == "LIGHT")
