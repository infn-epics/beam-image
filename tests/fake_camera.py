"""A simulated areaDetector camera on PV Access. Options by PV: SIM:CMD = run, stop, ring, noise, bright, small.

Also two screen motors (SIM:IN, SIM:IN2: 1 when inserted), a charge (SIM:Q: every put is a shot) and a magnet
(SIM:Q1:CURRENT_SP, CURRENT_RB, STATE_RB). The readback follows the setpoint. The magnet moves the beam by 5 px/A and
focuses it in x, with the smallest sigma at 12 A; at 10 A the beam is BEAM."""
import time

import numpy as np
from p4p.nt import NTEnum, NTNDArray, NTScalar
from p4p.server import Server
from p4p.server.thread import SharedPV

W, H = 1920, 1200
Y, X = np.mgrid[:H, :W]
BEAM = (1060, 560, 90, 50, 0.4)
rng = np.random.default_rng(1)


def gauss(x, y, sx, sy, r):
    u, v = (X - x) / sx, (Y - y) / sy
    return np.exp(-(u * u - 2 * r * u * v + v * v) / (2 * (1 - r * r)))




def beam(current):
    """Centroid and sigmas with the magnet at this current."""
    x, y, sx, sy, r = BEAM
    return x + 5 * (current - 10), y, np.sqrt(sx * sx + 900 * ((current - 12) ** 2 - 4)), sy, r


lights = {}


def light(current):
    if current not in lights:
        lights.clear()
        lights[current] = 150 * gauss(*beam(current))
    return lights[current]


ring = (np.hypot(X - 1008, Y - 596) > 540) & (np.hypot(X - 1008, Y - 596) < 552)
noise = rng.normal(3, 1, (H, W))
cmd = SharedPV(nt=NTScalar("s"), initial="run")


@cmd.put
def put(pv, op):
    pv.post(op.value())
    op.done()


def image(n, array):
    v = NTNDArray().wrap(array)
    v.uniqueId = n
    v.timeStamp.secondsPastEpoch = int(time.time())
    return v


pvs = {k: SharedPV(nt=NTScalar("d"), initial=0.0)
       for k in ("UniqueId_RBV", "CentroidX_RBV", "CentroidY_RBV", "SigmaX_RBV", "SigmaY_RBV", "SigmaXY_RBV")}
on = SharedPV(nt=NTEnum(), initial={"index": 1, "choices": ["No", "Yes"]})
inserted, inserted2, charge = (SharedPV(nt=NTScalar("d"), initial=v) for v in (1.0, 0.0, 0.0))
magnet = {k: SharedPV(nt=NTScalar("d"), initial=v) for k, v in (("CURRENT_SP", 10.0), ("CURRENT_RB", 10.01),
                                                                 ("STATE_RB", 1.0))}
for writable in (inserted, inserted2, charge, *magnet.values()):
    writable.put(lambda pv, op: (pv.post(op.value()), op.done()))


@magnet["CURRENT_SP"].put
def set_current(pv, op):
    pv.post(op.value())
    magnet["CURRENT_RB"].post(float(op.value()) + 0.01)
    op.done()

output = SharedPV(initial=image(0, np.zeros((H, W), np.uint8)))
provider = {"SIM:CMD": cmd, "SIM:IN": inserted, "SIM:IN2": inserted2, "SIM:Q": charge, "SIM:CAM:PVA:OUTPUT": output,
            "SIM:CAM:Stats1:ComputeCentroid_RBV": on}
provider.update({"SIM:CAM:Stats1:" + k: v for k, v in pvs.items()})
provider.update({"SIM:Q1:" + k: v for k, v in magnet.items()})


def serve():
    while True:         # after a restart the port can be busy for a moment
        try:
            return Server(providers=[provider])
        except RuntimeError:
            time.sleep(0.5)


with serve():
    n = 0
    while True:
        mode = cmd.current().raw.value
        if mode != "stop":
            n += 1
            current = round(float(magnet["CURRENT_SP"].current().raw.value), 6)
            numbers = (1000, 590, 350, 260, 0.0) if mode == "ring" else beam(current)
            a = np.roll(noise, n, axis=1) + (0 if mode == "noise" else light(current) * (4 if mode == "bright" else 1))
            a = np.where(ring & (mode == "ring"), 255, a)
            a = np.clip(a, 0, 255).astype(np.uint8)
            output.post(image(n, a[:600] if mode == "small" else a))
            for k, v in zip(("CentroidX_RBV", "CentroidY_RBV", "SigmaX_RBV", "SigmaY_RBV", "SigmaXY_RBV", "UniqueId_RBV"),
                            (*numbers, n)):
                pvs[k].post(float(v))
        time.sleep(0.2)
