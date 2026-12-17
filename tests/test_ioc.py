"""The IOC over real PV Access, on a simulated camera served by another process."""
import json
import math
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest
import yaml

pytest.importorskip("softioc")
from p4p.client.thread import Context  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "src/beamimage_ioc/pyioc.yaml"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


IOC, SIM = _free_port(), _free_port()


def _env(port):
    """A private server on localhost: tests never see the beamline. Channel Access reaches only this same process."""
    ca = str(_free_port())
    return dict(os.environ, EPICS_CA_ADDR_LIST="127.0.0.1", EPICS_CA_AUTO_ADDR_LIST="NO", EPICS_CA_SERVER_PORT=ca,
                EPICS_CA_REPEATER_AUTO_START="NO",
                EPICS_PVAS_INTF_ADDR_LIST="127.0.0.1", EPICS_PVAS_SERVER_PORT=str(port),
                EPICS_PVAS_BROADCAST_PORT=str(_free_port()), EPICS_PVAS_AUTO_BEACON_ADDR_LIST="NO",
                EPICS_PVA_NAME_SERVERS=f"127.0.0.1:{SIM}", EPICS_PVA_ADDR_LIST="", EPICS_PVA_AUTO_ADDR_LIST="NO",
                EPICS_CAS_INTF_ADDR_LIST="127.0.0.1", EPICS_CAS_SERVER_PORT=ca,
                EPICS_CAS_AUTO_BEACON_ADDR_LIST="NO", PYTHONPATH=str(ROOT / "src"))


def start_camera():
    return subprocess.Popen([sys.executable, str(ROOT / "tests/fake_camera.py")], env=_env(SIM),
                            stdin=subprocess.DEVNULL)


def stop(proc):
    proc.kill()
    proc.wait(timeout=15)


CLIENT = Context("pva", conf={"EPICS_PVA_NAME_SERVERS": f"127.0.0.1:{IOC} 127.0.0.1:{SIM}", "EPICS_PVA_ADDR_LIST": "",
                              "EPICS_PVA_AUTO_ADDR_LIST": "NO"}, useenv=False)


def get(pv):
    return CLIENT.get("TEST:BEAM:SCN01:" + pv, timeout=2)


def put(pv, value):
    CLIENT.put(pv, value, timeout=30)       # time to find the camera again after a restart


def status():
    v = CLIENT.get("TEST:BEAM:SCN01:STATUS", timeout=2)
    return v.raw.value.choices[v.raw.value.index]


def wait(predicate, timeout=30):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if predicate():
                return True
        except Exception:
            pass
        time.sleep(0.1)
    return False


@pytest.fixture(scope="module")
def ioc(tmp_path_factory):
    """The IOC starts before the camera."""
    tmp = tmp_path_factory.mktemp("ioc")
    config = yaml.safe_load((ROOT / "example.yaml").read_text())
    config.update(config_dir=str(tmp), stale=2.0, period=0.2, scan_enable=True, scan_timeout=5.0)
    (tmp / "config.yaml").write_text(yaml.safe_dump(config))
    proc = subprocess.Popen([sys.executable, "-m", "epik8s_pyioc.runner", str(tmp / "config.yaml"), "--spec",
                             str(SPEC)], env=_env(IOC), stdin=subprocess.DEVNULL)
    try:
        assert wait(lambda: get("MSG") == "camera not reachable"), "the IOC did not start"
        yield tmp
        assert proc.poll() is None, "the IOC stopped during the tests"
    finally:
        stop(proc)


@pytest.fixture(scope="module")
def simulator(ioc):
    proc = start_camera()
    yield proc
    stop(proc)


@pytest.fixture
def camera(simulator):
    """One camera for all the tests, each starting from good beam."""
    assert wait(lambda: put("SIM:CMD", "run") is None and put("SIM:IN", 1) is None)
    assert wait(lambda: status() == "LIGHT"), (status(), get("MSG"))


def test_first_contact(ioc, simulator):
    """The first image is shown only together with its statistics."""
    seen = set()
    assert wait(lambda: seen.add((status(), get("MSG"))) or len(seen) > 1)
    assert "camera statistics are off" not in {m for _, m in seen}


def test_beam(camera):
    assert wait(lambda: get("CAM:MATCH") > 90 and get("FIT:MATCH") > 90)
    assert [float(get("FIT:" + k)) for k in ("X", "Y", "SX", "SY")] == pytest.approx([1060, 560, 90, 50], abs=1)
    assert get("MSG") == "camera numbers are right"
    real, virtual = (np.asarray(get(k)).reshape(300, 480).astype(float) for k in ("REAL", "VIRTUAL"))
    assert np.argwhere(virtual > 250).mean(axis=0) == pytest.approx((139.6, 264.6), abs=1)
    assert abs(real - virtual)[virtual > 50].mean() < 8
    assert abs(np.asarray(get("DIFF")).astype(float) - 128).max() < 40
    assert len(get("PROF:X")) == len(get("PROF:REAL_X")) == 480 and len(get("PROF:Y")) == 300


def test_wrong_camera_numbers_are_seen(camera):
    put("SIM:CMD", "ring")
    assert wait(lambda: get("CAM:MATCH") < 40 and get("FIT:MATCH") > 90)
    assert wait(lambda: get("MSG") == "camera numbers do not fit the image")
    model = CLIENT.get("TEST:BEAM:SCN01:MODEL", timeout=2)
    assert model.raw.value.choices[model.raw.value.index] == "FIT", "the virtual image is the fit's at start"

    def difference():
        return abs(np.asarray(get("REAL")).astype(float) - np.asarray(get("VIRTUAL"))).mean()
    assert wait(lambda: difference() < 1)
    put("TEST:BEAM:SCN01:MODEL", 0)
    assert wait(lambda: difference() > 4), "the camera's numbers do not describe this image"
    put("TEST:BEAM:SCN01:MODEL", 1)
    assert wait(lambda: difference() < 1)


@pytest.mark.parametrize("command, expected", [("noise", "NO LIGHT"), ("bright", "SATURATED"), ("small", "WRONG SIZE"),
                                               ("stop", "CAMERA STOPPED")])
def test_status(camera, command, expected):
    put("SIM:CMD", command)
    assert wait(lambda: status() == expected)
    if expected == "NO LIGHT":
        assert wait(lambda: math.isnan(get("FIT:SX")))
    put("SIM:CMD", "run")
    assert wait(lambda: status() == "LIGHT")


def test_screen_out(camera):
    put("SIM:IN", 0)
    assert wait(lambda: status() == "SCREEN OUT")


def test_dark_image(camera):
    """The image itself taken as the dark one leaves nothing."""
    put("TEST:BEAM:SCN01:DARK:TAKE", 1)
    put("TEST:BEAM:SCN01:DARK:USE", 1)
    assert wait(lambda: status() == "NO LIGHT") and get("DARK:MSG").startswith("taken ")
    put("TEST:BEAM:SCN01:DARK:USE", 0)
    assert wait(lambda: status() == "LIGHT")


def active(pv):
    return CLIENT.get("TEST:BEAM:ACTIVE:" + pv, timeout=2)


def test_active_follows_the_screens(camera):
    """AUTO shows the first screen inserted; choosing one by hand is MANUAL until AUTO again."""
    try:
        assert wait(lambda: active("NAME") == "SCN01" and active("INSERTED") == "SCN01")
        assert wait(lambda: active("FIT:X") == pytest.approx(get("FIT:X")) and active("WIDTH") == 480)
        put("SIM:IN2", 1)       # both in: the beam stops on the first
        assert wait(lambda: active("INSERTED") == "SCN01 SCN02") and active("NAME") == "SCN01"
        put("SIM:IN", 0)
        assert wait(lambda: active("NAME") == "SCN02" and active("INDEX") == 1)
        # SCN02 has another size and is calibrated: its images and units come along
        assert wait(lambda: active("WIDTH") == 240 and len(active("REAL")) == 240 * 150)
        assert active("UNITS") == "mm"
        assert wait(lambda: active("FIT:X") == pytest.approx(1060 * 0.02, abs=0.1))
        put("SIM:IN2", 0)       # none in: the last one stays
        assert wait(lambda: active("INSERTED") == "") and active("NAME") == "SCN02"
        put("TEST:BEAM:ACTIVE:SELECT", 0)
        assert wait(lambda: active("NAME") == "SCN01") and active("MODE").raw.value.index == 1
        put("SIM:IN2", 1)       # MANUAL: the motors are not followed
        time.sleep(1)
        assert active("NAME") == "SCN01"
        put("TEST:BEAM:ACTIVE:MODE", 0)
        assert wait(lambda: active("NAME") == "SCN02")
    finally:
        put("TEST:BEAM:ACTIVE:MODE", 0)
        put("SIM:IN2", 0)
        put("SIM:IN", 1)


def test_charge(camera):
    """Each new charge is a shot, summed only while the screen is in; RESET starts again.

    SCN02 reads SCN01:CHARGE over Channel Access, times 2."""
    def screen(name, pv):
        return CLIENT.get(f"TEST:BEAM:{name}:{pv}", timeout=2)

    put("TEST:BEAM:SCN01:CHARGE:RESET", 1)
    put("TEST:BEAM:SCN02:CHARGE:RESET", 1)
    assert wait(lambda: screen("SCN01", "CHARGE:SHOTS") == 0 and screen("SCN02", "CHARGE:SHOTS") == 0)
    for q in (10.0, 20.0, 30.0):
        put("SIM:Q", q)
    assert wait(lambda: screen("SCN01", "CHARGE:ACC") == pytest.approx(60) and screen("SCN01", "CHARGE:SHOTS") == 3)
    assert screen("SCN01", "CHARGE") == pytest.approx(30) and screen("SCN02", "CHARGE") == pytest.approx(60)
    assert screen("SCN02", "CHARGE:ACC") == 0, "SCN02 is out"
    assert wait(lambda: active("CHARGE:ACC") == pytest.approx(60))
    put("SIM:IN", 0)
    put("SIM:IN2", 1)
    assert wait(lambda: active("NAME") == "SCN02")
    put("SIM:Q", 5.0)
    assert wait(lambda: screen("SCN02", "CHARGE:ACC") == pytest.approx(10))
    assert screen("SCN01", "CHARGE:ACC") == pytest.approx(60)
    assert wait(lambda: active("CHARGE:ACC") == pytest.approx(10))
    put("TEST:BEAM:ACTIVE:CHARGE:RESET", 1)     # resets the active screen only
    assert wait(lambda: screen("SCN02", "CHARGE:ACC") == 0 and active("CHARGE:SHOTS") == 0)
    assert screen("SCN01", "CHARGE:ACC") == pytest.approx(60)
    assert screen("SCN02", "CHARGE:SINCE").startswith("since ")
    put("SIM:IN2", 0)
    put("SIM:IN", 1)


def test_elements(camera):
    """The magnets of each screen: described, their currents, their problems; ACTIVE: follows the screen shown."""
    def screen(name, pv):
        return CLIENT.get(f"TEST:BEAM:{name}:{pv}", timeout=2)

    assert json.loads(screen("SCN01", "ELEM:JSON")) == [{"name": "Q1", "pv": "pva://SIM:Q1", "type": "quad", "s": 1.2,
                                                         "min": 0.0, "max": 20.0}]
    assert screen("SCN02", "ELEM:NAMES") == "Q1 HC1"
    assert wait(lambda: list(screen("SCN01", "ELEM:I")) == pytest.approx([10.01]))
    assert screen("SCN01", "ELEM:NBAD") == 0 and screen("SCN01", "ELEM:BAD") == ""
    assert wait(lambda: screen("SCN02", "ELEM:BAD") == "HC1 no answer" and screen("SCN02", "ELEM:NBAD") == 1)
    i = screen("SCN02", "ELEM:I")
    assert i[0] == pytest.approx(10.01) and math.isnan(i[1])
    try:
        put("SIM:Q1:CURRENT_RB", 12.0)
        assert wait(lambda: screen("SCN01", "ELEM:BAD") == "Q1 RB 12 SP 10")
        put("SIM:Q1:STATE_RB", 0)
        assert wait(lambda: screen("SCN01", "ELEM:BAD") == "Q1 off")
        put("SIM:Q1:STATE_RB", 1)
        put("SIM:Q1:CURRENT_SP", 22.0)
        assert wait(lambda: screen("SCN01", "ELEM:BAD") == "Q1 SP 22 outside 0..20")
        assert wait(lambda: screen("SCN02", "ELEM:BAD") == "HC1 no answer"), "SCN02 sets no limits on Q1"
    finally:
        put("SIM:Q1:STATE_RB", 1)
        put("SIM:Q1:CURRENT_SP", 10.0)
        put("SIM:Q1:CURRENT_RB", 10.01)
    assert wait(lambda: screen("SCN01", "ELEM:NBAD") == 0)
    assert wait(lambda: active("NAME") == "SCN01") and json.loads(active("ELEM:JSON"))[0]["name"] == "Q1"
    put("TEST:BEAM:ACTIVE:SELECT", 1)
    try:
        assert wait(lambda: active("ELEM:NAMES") == "Q1 HC1" and len(active("ELEM:I")) == 2)
    finally:
        put("TEST:BEAM:ACTIVE:MODE", 0)


def scan(pv):
    return CLIENT.get("TEST:BEAM:SCAN:" + pv, timeout=2)


def scan_state():
    v = scan("STATE")
    return v.raw.value.choices[v.raw.value.index]


def configure(element="Q1", first=8.0, last=16.0, steps=9, settle=0.5, shots=1):
    for k, v in (("SCREEN", 0), ("ELEMENT", element), ("FROM", first), ("TO", last), ("STEPS", steps),
                 ("SETTLE", settle), ("SHOTS", shots)):
        put("TEST:BEAM:SCAN:" + k, v)


def test_scan(camera):
    """A magnet stepped through the waist: response and focusing current found, setpoint back where it was."""
    configure()
    put("TEST:BEAM:SCAN:START", 1)
    assert wait(lambda: scan_state() == "DONE", timeout=90), scan("MSG")
    assert scan("MSG") == "done, setpoint back"
    i = np.asarray(scan("I"))
    assert len(i) == 101 and list(i[:9]) == pytest.approx(list(range(8, 17))) and np.isnan(i[9:]).all()
    assert scan("DX_DI") == pytest.approx(5, abs=0.2)
    assert abs(scan("DY_DI")) < 0.2
    assert scan("BEST_X") == pytest.approx(12, abs=0.2)
    assert scan("MIN_SX") == pytest.approx(math.sqrt(4500), rel=0.05)
    assert math.isnan(scan("BEST_Y")), "y is not focused by Q1: no waist, however the noise falls"
    assert scan("WHAT") == "SCN01 Q1" and scan("PROGRESS") == 100
    assert wait(lambda: CLIENT.get("SIM:Q1:CURRENT_SP", timeout=2) == 10.0)


def test_scan_stop_and_refusals(camera):
    configure(settle=3.0, steps=20)
    put("TEST:BEAM:SCAN:START", 1)
    assert wait(lambda: scan_state() == "RUNNING" and scan("STEP") >= 1, timeout=30)
    put("TEST:BEAM:SCAN:START", 1)
    assert wait(lambda: scan("MSG") == "a scan is running: stop it first")
    put("TEST:BEAM:SCAN:STOP", 1)
    assert wait(lambda: scan_state() == "STOPPED"), scan("MSG")
    assert scan("MSG") == "stopped, Q1 back to 10"
    assert wait(lambda: CLIENT.get("SIM:Q1:CURRENT_SP", timeout=2) == 10.0)
    for element, first, last, why in (("HC9", 8.0, 16.0, "HC9 is not in SCN01's list"),
                                      ("Q1", 16.0, 16.0, "FROM and TO are the same"),
                                      ("Q1", 8.0, 25.0, "Q1: limits 0.0..20.0")):
        configure(element=element, first=first, last=last)
        put("TEST:BEAM:SCAN:START", 1)
        assert wait(lambda: scan_state() == "FAILED" and scan("MSG") == why), scan("MSG")
    put("SIM:IN", 0)
    try:
        configure()
        put("TEST:BEAM:SCAN:START", 1)
        refused = ("SCN01 is not inserted", "SCN01: the screen is not in the beam")    # whichever is seen first
        assert wait(lambda: scan_state() == "FAILED" and scan("MSG") in refused), scan("MSG")
        assert "SCN01 is not inserted" in scan("BLOCK") and scan("READY") == 0
    finally:
        put("SIM:IN", 1)


def test_the_camera_goes_away(simulator, camera):
    """Last of the tests with a camera. It is not started again: its port stays busy for a minute on Linux."""
    stop(simulator)
    assert wait(lambda: status() == "DISCONNECTED" and get("MSG") == "camera not reachable")


def test_pvlist(ioc):
    """The PV names are used by screens: they must not change."""
    names = set("STATUS MSG MODEL REAL VIRTUAL DIFF WIDTH HEIGHT UNITS PEAK NOISE LIGHT SATURATED AGE FRAME SYNC "
                "DARK:TAKE DARK:USE DARK:MSG PROF:X PROF:Y".split())
    names |= {f"PROF:{k}_{a}" for k in ("REAL", "VIRTUAL") for a in "XY"}
    names |= {f"{m}:{k}" for m in ("CAM", "FIT") for k in "X Y SX SY TILT MATCH".split()}
    names |= set("CHARGE CHARGE:ACC CHARGE:SHOTS CHARGE:SINCE CHARGE:RESET".split())
    names |= set("ELEM:JSON ELEM:NAMES ELEM:I ELEM:BAD ELEM:NBAD".split())
    shown = names - {"MODEL", "DARK:TAKE", "DARK:USE", "CHARGE:RESET"}
    names |= set("SNAP SNAP:SHOTS SNAP:NAME SNAP:STATE SNAP:MSG SNAP:DIR SNAP:LAST SNAP:FILES".split())
    expected = {f"TEST:BEAM:{s}:{n}" for s in ("SCN01", "SCN02") for n in names}
    expected |= {f"TEST:BEAM:ACTIVE:{n}" for n in shown | set("MODE SELECT NAME INDEX INSERTED CHARGE:RESET".split())}
    expected |= {"TEST:BEAM:SCAN:" + n for n in (
        "SCREEN ELEMENT FROM TO STEPS SETTLE SHOTS RESTORE START STOP STATE MSG WHAT STEP PROGRESS I X Y SX SY "
        "FIT:SX FIT:SY DX_DI DY_DI BEST_X BEST_Y MIN_SX MIN_SY READY BLOCK TIFF TIFF:PATH TIFF:DIR TIFF:LAST "
        "TIFF:FILES ELEMENTS SAVE SAVE:PATH SAVE:FILE DUMP").split()}
    expected.add("TEST:BEAM:SIMULATED")
    assert set((ioc / "pvlist.txt").read_text().split()) == expected
