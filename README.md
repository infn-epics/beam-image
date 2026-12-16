# Beam image IOC

Shows the image of a screen camera next to a **virtual image**: the Gaussian spot described by a centroid, two sigmas
and a tilt. If the two images look the same, those numbers describe the beam. If they don't, the numbers should not be
trusted, however stable they look.

It only reads the camera's PVs and drives no hardware. It runs on
[epik8s-pyioc](https://github.com/infn-epics/epik8s-pyioc) and pythonSoftIOC, and is configured from `values.yaml`.
One IOC serves any number of screens.

**For display, not for protection or feedback.**

## Why

The areaDetector statistics plugin computes centroid and sigmas from **every** pixel of the sensor above a threshold.
A bright screen frame, a reflection or some background light is enough to move the centroid and enlarge the sigmas, and
nothing in the numbers shows it. This IOC draws what the numbers say, and compares it with what the camera sees.

The virtual image can be made from either of two sets of numbers:

| Name | Where the numbers come from |
|---|---|
| `CAM` | the camera's own statistics plugin, as other applications read them |
| `FIT` | a Gaussian fitted by this IOC, only inside the screen and without the saturated pixels |

## How it works

```
camera IOC                               beam image IOC                                 panel
image       (Pva1, PV Access)   ---->    average, cut, subtract background   ---->      REAL
statistics  (Stats1)            ---->    virtual image from CAM or FIT       ---->      VIRTUAL, DIFF, MATCH
screen inserted (optional)      ---->    status                              ---->      STATUS, MSG
```

Every `period` (0.5 s by default), for each screen:

1. **Read** the statistics and the image, trying up to three times to get both from the same frame (`SYNC`). An image
   already analysed is not transferred again.
2. **Reduce**: pixels are averaged in blocks (`binning`, 4 x 4 by default), and everything outside the round aperture is
   left out.
3. **Subtract the background**: the dark image if one is in use, then the median of the aperture. The beam must
   therefore fill less than half of the aperture.
4. **Look for light**: the peak must be above both `min_signal` and 6 times the noise.
5. **Fit** a tilted Gaussian by least squares.
6. **Draw** the virtual image. Its brightness is chosen to come closest to the real one, so only position, size and tilt
   are being tested, not intensity.
7. **Compare**: `MATCH` is the light the two images share, over all the light of the two. 100 % means identical.

A real beam is seldom a perfect Gaussian, so a correct fit can still match only in part. The message changes at 70 %,
which is a first guess to be checked on real beam.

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
          pv: "LINAC:SCN01:CAM01"
          inserted_pv: "LINAC:SCN01:MOT01.HLS"
          aperture_x: 1008
          aperture_y: 596
          aperture_r: 500
```

- Do not set `gitinit` or keep a `start.sh` in `config/iocs/<ioc>`: it would run instead of `pyioc-run`.
- The configuration is read once, at start: restart the IOC after changing it.
- If clients go through a gateway with a fixed address list, that gateway needs the new IOC in its list, and usually a
  restart.

### What the camera needs

- the image as an uncompressed monochrome NTNDArray over PV Access, at `<pv>:PVA:OUTPUT`
- an areaDetector statistics plugin at `<pv>:Stats1`, readable over PV Access. With `ComputeCentroid` off, only `FIT` works

### Parameters

For the IOC:

| Parameter | Default | Meaning |
|---|---|---|
| `period` | 0.5 s | time between two readings |
| `stale` | 5 s | without a new image for this long, the camera counts as stopped |
| `min_signal` | 8 counts | peak below which there is no beam |
| `image_suffix`, `stats_suffix` | `:PVA:OUTPUT`, `:Stats1` | where image and statistics are, after `pv` |

For each screen (an entry of `devices`):

| Parameter | Default | Meaning |
|---|---|---|
| `name`, `pv` | required | name of the screen, PV prefix of its camera |
| `inserted_pv` | none | PV that is 1 when the screen is in the beam. Without it this is not checked |
| `width`, `height` | 1920, 1200 | size of the camera image. Another size gives `WRONG SIZE` |
| `binning` | 4 | pixels averaged into one, on each side |
| `aperture_x`, `aperture_y`, `aperture_r` | whole image | circle to look at, in pixels of the camera image |
| `um_per_px` | 0 | size of a pixel on the screen, in um. 0: results in pixels |
| `saturation` | 255 | counts of a saturated pixel: 255 for 8 bits, 4095 for 12 |

The complete list, from the code: `pyioc docs --spec src/beamimage_ioc/pyioc.yaml`.

### Adding a screen

1. Take an image with the screen inserted and its frame visible.
2. Measure centre and radius of the screen, and set the aperture slightly smaller, so that the bright frame is outside.
3. Set `width`, `height` and `saturation` if the camera is binned or not 8 bits.
4. For results in mm, divide a known length on the screen (its diameter, or engraved marks) by its length in pixels and
   set `um_per_px`. The pixel size of the **sensor** is not the right number: it leaves out the magnification.
5. Restart the IOC. Measure again whenever the camera, its lens or its binning changes.

## PVs (`<iocprefix>:<name>:`)

| PV | Meaning |
|---|---|
| `STATUS`, `MSG` | state of the screen, see below, and a short explanation |
| `MODEL` | what the virtual image is made of: `CAMERA` or `FIT` (writable) |
| `REAL`, `VIRTUAL`, `DIFF` | the images, `WIDTH` x `HEIGHT`, 8 bits, on one brightness scale. `DIFF` is 128 where they are equal, more where the real one is brighter |
| `PROF:X`, `PROF:REAL_X`, `PROF:VIRTUAL_X` (and `Y`) | projections of the two images, and their axis |
| `CAM:*`, `FIT:*` | `X`, `Y` (centroid), `SX`, `SY` (sigmas), `TILT` (deg), `MATCH` (%) |
| `UNITS` | unit of positions and sizes: `px` or `mm` |
| `PEAK`, `NOISE`, `LIGHT` | peak, noise and sum above the background, in counts |
| `SATURATED` | saturated part of the aperture, in % |
| `FRAME`, `AGE`, `SYNC` | number of the image, seconds since the last new one, image and statistics of the same frame |
| `DARK:TAKE`, `DARK:USE`, `DARK:MSG` | take the image shown as dark (writable), subtract it (writable), when it was taken |

Positions count from the top left corner of the camera image, with y downwards. `SX` and `SY` are along the axes of the
image, not along the axes of a tilted spot. `TILT` is the angle of the long axis from x.

### Status

Checked in this order; the first that applies is shown.

| `STATUS` | Meaning | What to do |
|---|---|---|
| `DISCONNECTED` | image or statistics don't answer | check the camera IOC |
| `WRONG SIZE` | the image is not `width` x `height`, or is compressed | correct the configuration, or the camera |
| `CAMERA STOPPED` | no new image for `stale` seconds | start the acquisition |
| `SCREEN OUT` | `inserted_pv` is 0 | insert the screen |
| `NO LIGHT` | nothing above the background | check beam, gain and exposure |
| `SATURATED` | more than 0.01 % of the aperture is saturated | lower gain or exposure: peak and sigmas are not reliable |
| `LIGHT` | there is light, not saturated | read the message and `MATCH` |

`LIGHT` is any light: it can also be a laser or a reflection. The numbers always describe **the image shown**: with
`CAMERA STOPPED` or `SCREEN OUT` that is not the beam of now.

## Limits

- One spot per screen: with several spots or a beam far from Gaussian, `FIT` describes it only roughly.
- A beam that fills more than half of the aperture is taken partly for background.
- The dark image is kept in memory and is lost when the IOC restarts.

## Develop

```sh
pip install -e '.[test]' && pytest       # analysis, and the IOC on a simulated camera over PV Access on localhost
pyioc-run example.yaml --check           # validate a configuration and show it resolved
```

| File | Content |
|---|---|
| `src/beamimage_ioc/analysis.py` | background, fit, virtual image and match; only numpy, no EPICS |
| `src/beamimage_ioc/ioc.py` | reading the camera, records and status |
| `src/beamimage_ioc/pyioc.yaml` | parameters, as epik8s-pyioc validates them |
| `tests/fake_camera.py` | simulated camera |
