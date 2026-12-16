"""A simulated areaDetector camera on PV Access. Options by PV: SIM:CMD = run, stop, ring, noise, bright, small."""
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


light = 150 * gauss(*BEAM)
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
inserted = SharedPV(nt=NTScalar("d"), initial=1.0)
inserted.put(lambda pv, op: (pv.post(op.value()), op.done()))
output = SharedPV(initial=image(0, np.zeros((H, W), np.uint8)))
provider = {"SIM:CMD": cmd, "SIM:IN": inserted, "SIM:CAM:PVA:OUTPUT": output, "SIM:CAM:Stats1:ComputeCentroid_RBV": on}
provider.update({"SIM:CAM:Stats1:" + k: v for k, v in pvs.items()})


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
            numbers = (1000, 590, 350, 260, 0.0) if mode == "ring" else BEAM
            a = np.roll(noise, n, axis=1) + (0 if mode == "noise" else light * (4 if mode == "bright" else 1))
            a = np.where(ring & (mode == "ring"), 255, a)
            a = np.clip(a, 0, 255).astype(np.uint8)
            output.post(image(n, a[:600] if mode == "small" else a))
            for k, v in zip(("CentroidX_RBV", "CentroidY_RBV", "SigmaX_RBV", "SigmaY_RBV", "SigmaXY_RBV", "UniqueId_RBV"),
                            (*numbers, n)):
                pvs[k].post(float(v))
        time.sleep(0.2)
