"""The IOC over real PV Access, on a simulated camera served by another process."""
import math
import os
import re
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
    """A private server on localhost: tests never see the beamline."""
    return dict(os.environ, EPICS_PVAS_INTF_ADDR_LIST="127.0.0.1", EPICS_PVAS_SERVER_PORT=str(port),
                EPICS_PVAS_BROADCAST_PORT=str(_free_port()), EPICS_PVAS_AUTO_BEACON_ADDR_LIST="NO",
                EPICS_PVA_NAME_SERVERS=f"127.0.0.1:{SIM}", EPICS_PVA_ADDR_LIST="", EPICS_PVA_AUTO_ADDR_LIST="NO",
                EPICS_CAS_INTF_ADDR_LIST="127.0.0.1", EPICS_CAS_SERVER_PORT=str(_free_port()),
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
    config.update(config_dir=str(tmp), stale=2.0, period=0.2)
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
    put("TEST:BEAM:SCN01:MODEL", 1)

    def difference():
        return abs(np.asarray(get("REAL")).astype(float) - np.asarray(get("VIRTUAL"))).mean()
    assert wait(lambda: difference() < 1)
    put("TEST:BEAM:SCN01:MODEL", 0)
    assert wait(lambda: difference() > 4)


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
    served = {re.sub("^TEST:BEAM:SCN01:", "", n) for n in (ioc / "pvlist.txt").read_text().split()}
    assert served == names
