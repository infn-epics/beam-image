# Beam image IOC

Shows the image of a screen camera next to a **virtual image**: the tilted Gaussian described by the centroid and
sigmas of the camera's own statistics, or by a fit. If the two look the same, the numbers can be trusted. It only reads
the camera's PVs and drives no hardware. Runs on [epik8s-pyioc](https://github.com/infn-epics/epik8s-pyioc) and
pythonSoftIOC; configured from `values.yaml`.

**For display, not for protection or feedback.**

## Deploy

```yaml
iocDefaults:                     # pyioc defaults --spec src/beamimage_ioc/pyioc.yaml
  beamimage:
    charturl: https://github.com/infn-epics/ioc-chart.git
    devtype: beamimage
    devgroup: diag
    image: ghcr.io/infn-epics/beam-image:0.1.0
    start: pyioc-run
epicsConfiguration:
  iocs:
    beamimage:
      devtype: beamimage
      iocprefix: "LINAC:BEAM"
      devices:
        - name: SCN01
          pv: "LINAC:SCN01:CAM01"             # areaDetector camera with Pva1 and Stats1
          inserted_pv: "LINAC:SCN01:MOT01.HLS"
          aperture_x: 1008                    # look only at the screen, not at its bright frame
          aperture_y: 596
          aperture_r: 500
```

Do not set `gitinit` or keep a `start.sh` in `config/iocs/<ioc>`: it would run instead of `pyioc-run`.
All the parameters: `pyioc docs --spec src/beamimage_ioc/pyioc.yaml`.

## How it works

1. The image is averaged in blocks (4 x 4 by default), and everything outside the aperture is left out.
2. The background is the median of the aperture, so the beam must fill less than half of it.
3. `FIT` is a least squares Gaussian fit that leaves out saturated pixels. `CAM` is the areaDetector statistics plugin: it uses **every** pixel of the
   sensor above its threshold, so reflections, background and halo change it.
4. `MATCH` is the light the real and the virtual image share, over all the light of the two. 100 % is a perfect
   Gaussian with the right numbers. The message changes at 70 %: a first guess, to be checked on real beam.

## PVs (`<iocprefix>:<name>:`)

| PV | Meaning |
|---|---|
| `STATUS`, `MSG` | `LIGHT`, `NO LIGHT`, `SATURATED`, `SCREEN OUT`, `CAMERA STOPPED`, `WRONG SIZE`, `DISCONNECTED`, and a short explanation. `LIGHT` is any light above the background: it can also be a laser or a reflection |
| `MODEL` | what the virtual image is made of: `CAMERA` or `FIT` |
| `REAL`, `VIRTUAL`, `DIFF` | the images, `WIDTH` x `HEIGHT`, 8 bits, same brightness scale; `DIFF` is 128 where they are equal, more where the real one is brighter |
| `PROF:X`, `PROF:REAL_X`, `PROF:VIRTUAL_X` (and `Y`) | projections |
| `CAM:*`, `FIT:*` | `X`, `Y`, `SX`, `SY`, `TILT`, `MATCH` from the camera's statistics and from the fit |
| `PEAK`, `NOISE`, `LIGHT`, `SATURATED` | counts above the background, and saturated part of the aperture (%) |
| `FRAME`, `AGE`, `SYNC` | image number, seconds since the last new one, image and statistics of the same frame |
| `DARK:TAKE`, `DARK:USE`, `DARK:MSG` | dark image to subtract, kept in memory until the IOC restarts |

Positions and sizes are in sensor pixels, or in mm when `um_per_px` is set. That is the size of a pixel **on the
screen**, not the one of the sensor: divide a known length on the screen by its pixels in the image. The numbers always describe the image
shown: with `CAMERA STOPPED` or `SCREEN OUT` that is not the beam of now.

## Test

```sh
pip install -e '.[test]' && pytest       # analysis, and the IOC on a simulated camera over PV Access on localhost
```
