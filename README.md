# Beam image IOC

Shows the image of a screen camera next to a **virtual image**: the Gaussian spot described by a centroid, two sigmas
and a tilt. If the two images look the same, those numbers describe the beam. If they don't, the numbers should not be
trusted, however stable they look.

It also shows, under `ACTIVE:`, the screen the beam is on now, sums the charge that reached each screen, and lists the
magnets acting on the beam each screen sees.

It reads PVs and drives no hardware, except the magnet of an automatic scan when `scan_enable` allows it (see
[Scans](#scans)): the cameras over PV Access; `inserted_pv`, `charge_pv`, `trigger` and the
magnets over
Channel Access, or over PV Access when written `pva://<name>`. Scalar PVs from IOCs outside the cluster (CODAC hosts)
are often served over CA only. It runs on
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

The virtual image starts from `FIT`, the closer description of the spot; `MODEL` = `CAMERA` shows what the camera's
statistics say instead. Both sets of numbers and both matches are always published.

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

## The active screen

`<iocprefix>:ACTIVE:*` has the same PVs as a screen (images, numbers, status, charge), and shows one of them, so a
single panel serves all screens.

- `ACTIVE:MODE` = `AUTO` (at start): the **first screen inserted, in the order of `devices`**. List the screens in beam
  order: the beam stops on the first one in, and those after it see nothing. With none inserted, the last one stays.
  Only screens with an `inserted_pv` are chosen.
- After a dipole the beam goes to one line or the other: give each screen there a `path_pv` (e.g. the dipole's
  readback) and the range in which the beam can reach it (`path_min`, `path_max`). The beam is then on the first
  screen **inserted and on the path**; with several in after the dipole, the current decides which one:

  ```yaml
        - {name: SCN06, ..., path_pv: "LEL:MAG:DPSU01:DIP01:CURRENT_RB", path_min: 5}   # bent line
        - {name: SCN07, ..., path_pv: "LEL:MAG:DPSU01:DIP01:CURRENT_RB", path_max: 1}   # straight on
  ```
- Writing `ACTIVE:SELECT` shows that screen and sets `MANUAL`: the motors are no longer followed until `AUTO` again.
- `ACTIVE:NAME`, `ACTIVE:INDEX` say which screen is shown, `ACTIVE:INSERTED` which are in.

Units and image sizes follow the screen shown: `ACTIVE:WIDTH`, `ACTIVE:HEIGHT` and `ACTIVE:UNITS` change with it, and
so do the units of the numbers. The commands (`MODEL`, `DARK:*`) stay on each screen; only `ACTIVE:CHARGE:RESET` acts on
the screen shown.

## Charge

Each screen can have a `charge_pv`: the charge of a shot reaching it, from an ICT or a Faraday cup upstream.
`CHARGE` is its last value (times `charge_scale`), and `CHARGE:ACC` the charge summed over the shots **while the screen
is hit**: the first inserted on the beam path (any, for a screen without `inserted_pv`), one screen at a time, e.g. to follow the dose taken by a screen. `CHARGE:RESET` sets it
back to 0, and `CHARGE:SINCE` and `CHARGE:SHOTS` say since when and over how many shots.

What is a shot:

- without `trigger`: every new value of `charge_pv`. The value found on connecting is not counted. A charge exactly
  equal to the last one may not be sent by the IOC that serves it, and then is not counted: with real noise this
  does not happen, but set a `trigger` if the charge PV can stay still while there is beam.
- with `trigger`, a counter that increases at every shot (the EVR event counter): every count adds the last charge.
  The charge is not checked to be of that same shot.

The sums are written every 10 s to `charge_file`, by default `<autosave_dir>/<iocname>-charge.json` when the IOC has
an autosave volume (`autosaveClaim` in the chart), and read at start. Without it they start from 0 at every restart.

## Magnets

Each screen can list, in `elements`, the magnets that act on the beam it sees: those a panel needs to steer and focus
the beam on that screen.

```yaml
        - name: SCN03
          ...
          elements:
            - {name: SOL01, pv: "LEL:MAG:SPSU01:SOL01:COIL01", type: sol}
            - {name: HCOR02, pv: "LEL:MAG:CPSU01:HCOR02", type: hcor}
            - {name: QUAD01, pv: "LEL:MAG:QPSU01:QUAD01", type: quad, s: 6.1}
```

- `name`, `pv` (prefix of the power supply) are required; `type` is one of `sol`, `quad`, `hcor`, `vcor`, `cor` (both
  planes), `dip`, `other`. Any other key (`s`, `length`, a calibration) is passed on untouched, for panels and analyses.
- `min`, `max` (optional, each on its own): limits of the setpoint. Scans stay inside them, the panel's setpoint does
  too, and a setpoint outside them (set from another panel) is reported in `ELEM:BAD`. They add to the power supply's
  own limits, they don't replace them.
- `step` (optional): step of the setpoint arrows in the panel; by default from the type.
- The IOC reads `<pv>:CURRENT_RB`, `<pv>:CURRENT_SP` and `<pv>:STATE_RB` (suffixes set by `element_rb`, `element_sp`,
  `element_state`), and never writes them: panels drive the magnets directly.
- `ELEM:JSON` is the list as configured, `ELEM:NAMES` the names in order, `ELEM:I` the readbacks in that order, so they
  are archived and logged together with the images. `ELEM:BAD` and `ELEM:NBAD` list the magnets not on (off, standby, interlock...), not answering, or
  with the readback farther from the setpoint than `element_tolerance` + `element_tolerance_rel` x setpoint.
- Under `ACTIVE:` they follow the screen shown: a panel reading `ACTIVE:ELEM:JSON` can build the controls of the magnets
  of whatever screen the beam is on.

The list is checked at start: a missing `name` or `pv`, an unknown `type`, a repeated name, a `min` or `max` that is not
a number, or `min` not below `max` stops the IOC with a message saying which.

## Scans

`SCAN:*` steps one magnet of a screen's `elements` from `FROM` to `TO` and measures the beam on that screen at each
step. **This is the only part of the IOC that writes to hardware**, so:

- it runs only with `scan_enable: true` in `values.yaml` (off by default: `SCAN:MSG` then says so);
- one scan at a time;
- **any fault or error blocks it**, before it starts and at every moment while it runs:
  - the screen not showing a usable spot: disconnected, wrong size, camera stopped, screen out, no light, saturated;
  - the screen not inserted, or its `charge_pv` not answering;
  - **any** magnet listed for the screen (not only the one scanned) not answering, not on (off, standby, interlock,
    error...), with its setpoint outside `min`/`max`, or its readback away from the setpoint. Only the magnet being
    moved may lag its setpoint, while the scan waits for it;
- `SCAN:READY` and `SCAN:BLOCK` say, all the time, whether a scan of the chosen screen and magnet could start, and
  every reason it cannot; a scan that stops on a fault writes the reason in `SCAN:MSG` and all of them in `SCAN:BLOCK`;
- `FROM` and `TO` must be inside the magnet's `min`/`max`;
- at each step it writes the setpoint, waits for the readback (at most `scan_timeout`), waits `SETTLE` seconds, then
  averages the fit (`FIT:X`, `Y`, `SX`, `SY`) of `SHOTS` new images, all with status `LIGHT`;
- it fails if the magnet does not arrive, stops answering or switches off, if the screen is pulled out, or if the
  spot is lost (status not `LIGHT`) or no image arrives for `scan_timeout`;
- `SCAN:STOP`, or any failure, **puts the setpoint back where it was**. At the end too, with `RESTORE` = `YES`
  (default).

Results, for any magnet:

| PV | Meaning |
|---|---|
| `I`, `X`, `Y`, `SX`, `SY` | setpoints and the beam measured at each, `MAX_STEPS` (101) long, NaN after the data |
| `DX_DI`, `DY_DI` | slope of the centroid against the setpoint: the response of the screen to the magnet (correctors) |
| `BEST_X`, `BEST_Y`, `MIN_SX`, `MIN_SY` | setpoint of the smallest sigma and that sigma, from a parabola through sigma^2 (quadrupoles, solenoids). NaN if the minimum is outside the scan, or the parabola explains less than 90 % of the change (a sigma the magnet does not change) |
| `FIT:SX`, `FIT:SY` | that parabola at each setpoint, for plotting |

| PV | Meaning |
|---|---|
| `SCREEN`, `ELEMENT` | screen and magnet, one of `ELEMENTS` (writable) |
| `ELEMENTS` | the magnets of `SCREEN`, the choices of `ELEMENT` (the panel's menu) |
| `FROM`, `TO`, `STEPS` | first and last setpoint, how many (2 to 101) (writable) |
| `SETTLE`, `SHOTS`, `RESTORE` | wait after the readback arrives, images averaged per step, setpoint back at the end (writable) |
| `START`, `STOP` | (writable) |
| `STATE`, `MSG`, `WHAT`, `STEP`, `PROGRESS` | `IDLE`, `RUNNING`, `DONE`, `STOPPED`, `FAILED`; why; screen and magnet; steps done |
| `READY`, `BLOCK` | a scan could start now; every fault or error that prevents it |
| `TIFF`, `TIFF:PATH` | the camera saves the images of each step (`NO`/`YES`); where, as the camera IOCs see it (writable) |
| `TIFF:DIR`, `TIFF:FILES`, `TIFF:LAST` | folder of the last scan that saved images; how many; the last one |
| `SAVE`, `SAVE:PATH` | write each scan to a CSV file (`NO`/`YES`); the folder, as this IOC sees it (writable) |
| `SAVE:FILE`, `DUMP` | the last file written; write the last scan to a file now (writable) |

### Scan files

With `SCAN:SAVE` = `YES` (the default when there is a folder) every scan that measured at least one step, done,
stopped or failed, is written by this IOC to `<SAVE:PATH>/<yyyymmdd-hhmmss>_<screen>_<magnet>.csv`. `SAVE:PATH` starts
from `scan_data_dir`, else `<data_dir>/scans` (at ELI `/nfs/data/beamimage/scans`). `SCAN:DUMP` writes the last scan
again, also one run with `SAVE` = `NO`. The file:

- `#` lines: real or simulated, screen and units, magnet, range, steps, settle and shots, start and end, the outcome
  and its message, every magnet of the screen at the start (setpoint and readback), the results (`DX_DI` ...
  `MIN_SY`), the folder of the images when they were saved;
- then a row per step measured: `step,setpoint,readback,x,y,sx,sy,sx_fit,sy_fit` (empty for an unknown value).

A file that cannot be written does not change the scan's outcome: `SCAN:MSG` says it.

### Images of a scan

With `SCAN:TIFF` = `YES` the camera of the screen saves, at each step, every image the scan averages (`SHOTS`): raw
and full size, written by the camera's own areaDetector TIFF plugin (`<pv>:TIFF1`, `scan_tiff_plugin`) on the camera
IOC's file system. For each scan:

- the plugin's settings are kept, and it writes in a new folder `<TIFF:PATH>/<yyyymmdd-hhmmss>_<screen>_<magnet>/`
  (made by the plugin), as `<screen>_<magnet>_<step>_<image>.tiff`, e.g. `SCN01_QUAD01_004_002.tiff`;
- if the camera cannot write there, or a write fails, or the images are late, the scan stops (and puts the magnet
  back), as for any other fault;
- afterwards, whatever the outcome, the plugin is put back as it was;
- `index.csv` in the same folder lists, per step: setpoint, readback, the fit (`x`, `y`, `sx`, `sy`, units) and the
  images. It is written by this IOC, so only if the IOC sees the folder at the same path (mount the same data volume,
  e.g. `/nfs/data`); otherwise its rows go to the IOC's log.

In simulation the images are written by the IOC itself, where it runs.

## Saving camera images

`<screen>:SNAP` saves the next `SNAP:SHOTS` images of a screen's camera at any moment, from the panel's **Save image**.
As in a scan, the camera's TIFF plugin writes them, raw and full size, and is put back afterwards: in
`<SCAN:TIFF:PATH>/snapshots/<yyyymmdd>/` as `<SNAP:NAME>_<hhmmss>_001.tiff`. `SNAP:NAME` is the screen's name
until changed (letters, digits, `-`, `.`, `_`; anything else becomes `_`); the time keeps two saves apart. No spot is needed (an image without beam
can be wanted too). When this IOC sees the folder, `index.csv` there gets a row per save: time, screen, status, the
fit, units, charge, every magnet's readback, the files. Not while a scan writes TIFF images, nor a scan with
`TIFF` = `YES` while a save runs: the plugin is one.

| PV (`<iocprefix>:<screen>:`) | |
|---|---|
| `SNAP`, `SNAP:SHOTS`, `SNAP:NAME` | save now; images each time, 1 to 100; name of the files (writable) |
| `SNAP:STATE`, `SNAP:MSG` | `IDLE`, `RUNNING`, `DONE`, `FAILED`; what happened |
| `SNAP:DIR`, `SNAP:LAST`, `SNAP:FILES` | folder, last image, images saved since the IOC started |

## Spectrometer

A screen after a dipole measures the beam's energy: give it a `spectrometer`. Everything is explicit in the
configuration, so any dipole and screen can be used:

```yaml
        - name: SCN06
          ...
          spectrometer:
            dipole: DIP01              # one of this screen's elements: its readback, and the setpoint CENTER moves
            angle_deg: 24              # bending angle of the line the screen is on
            calibration:               # field integral against current: k [T m/A], or a measured table
              current: [12, 24, 36]    # A
              int_b: [0.0200, 0.0382, 0.0568]   # T m
              method: ratio            # ratio: int_b = mean(int_b / current) * I; interp: interpolated (saturation)
            mass_mev: 0.511
            c: 300                     # MeV/c per T m: 299.792458 (default), or as a formula rounds it
            x0: 1109                   # where the reference trajectory lands (FIT:X units: mm with um_per_px, else px)
            dispersion: -23500         # spot shift for a relative momentum change of 1 (100 %), signed
            sigma0: 0                  # spot size with no energy spread, taken out of the spread (optional)
            tolerance: 10              # CENTER: centred within this, from x0
            max_step: 1                # CENTER: largest dipole move at once (A)
            settle: 2                  # CENTER: wait after each move (s)
            search_step: 2             # CENTER with no light: dipole step while searching for the spot (A), default max_step
```

From the dipole's readback the IOC knows the momentum of the reference trajectory, p0 = c * int_b / angle, and its
kinetic energy E0. From the spot:

- `DELTA` = (FIT:X - x0) / dispersion, the beam's relative momentum deviation from p0;
- `P`, `E`: the beam's momentum p0 * (1 + delta) and kinetic energy, from the centroid;
- `E_PEAK`: the energy at the maximum of the X profile, the most frequent one (differs from `E` for a skewed spectrum);
- `SPREAD`, `SPREAD_MEV`: the rms energy spread, from sigma x: sigma_delta = sqrt(sigma_x^2 - sigma0^2) / |dispersion|;
- `I_CENTER`: the dipole current that would put the spot on x0 (keeps int_b proportional to the beam's momentum).

`SPEC:CENTER` moves **only the dipole**, in steps of at most `MAX_STEP` with `SETTLE` after each, until the spot is
within `TOL` of x0. It starts from the dipole's current value, whatever it is: with **no light** on the screen (the
dipole far from the beam's momentum, even at 0 A with the screen off the beam path) it first **searches**, raising the
dipole by `SEARCH_STEP` with `SETTLE` after each towards its `max`, until two images in a row have a usable spot; no
spot up to the max: it fails and puts the dipole back. Keep `SEARCH_STEP` smaller than the dipole change that moves
the spot across the screen, or the spot can be stepped over. Any other fault (camera, screen out, charge, a magnet)
still refuses at once, without writing the dipole. As a scan: it needs `scan_enable`, everything that blocks a scan blocks it, a fault or `STOP` puts
the dipole back; a scan and a centring never run together.

| PV (`<iocprefix>:<screen>:SPEC:`) | |
|---|---|
| `I`, `INT_B`, `P0`, `E0` | dipole readback, its field integral, momentum and kinetic energy of the centre |
| `DELTA`, `P`, `E`, `E_PEAK` | the beam: deviation (%), momentum, energy from the centroid and at the profile's peak |
| `SPREAD`, `SPREAD_MEV` | rms energy spread, relative (%) and in MeV |
| `I_CENTER` | dipole current centring the spot |
| `CENTER`, `STOP`, `STATE`, `MSG` | centre with the dipole; `IDLE`, `RUNNING`, `DONE`, `STOPPED`, `FAILED`; why |
| `TOL`, `MAX_STEP`, `SETTLE`, `SEARCH_STEP` | writable, start from the configuration |
| `X0`, `DISPERSION` | from the configuration |

In simulation a spectrometer screen with `sim: {energy: <MeV>, energy_spread: <relative rms>}` puts the spot where
the calibration says, and widens it by the spread.

## Simulation

With `simulate: true` the IOC simulates, by itself, everything it would read or move: cameras, screen motors, charge,
shot counter and magnets. **Every PV of the configuration is replaced**, so nothing real is read or written, and a
scan cannot move a real magnet. `<iocprefix>:SIMULATED` is `YES`, and the panels say SIMULATION.

The same `values.yaml` entry runs real or simulated: the `sim` keys below are ignored when not simulating.

```yaml
      simulate: true
      sim_rate: 2                 # shots per second
      scan_enable: true
      devices:                    # in beam order: the beam stops on the first screen inserted
        - name: SCN01
          ...
          sim: {x: 1000, y: 600, sx: 60, sy: 40, r: 0.2, peak: 150, noise: 3, charge: 100, inserted: true}
          elements:
            - {name: HCOR01, pv: "LEL:MAG:CPSU01:HCOR01", type: hcor, min: -2, max: 2,
               sim: {i0: 0, dx: 20, ramp: 4}}
            - {name: QUAD01, pv: "LEL:MAG:QPSU01:QUAD01", type: quad,
               sim: {i0: 10, waist_x: 12, focus_x: 10, waist_y: 6, focus_y: 4, ramp: 10, noise: 0.002}}
```

The beam on a screen, in camera pixels:

- with every magnet at its `i0`: the screen's `sim` - centroid `x`, `y` (default: the aperture's centre), sigmas `sx`,
  `sy`, correlation `r`, `peak` and `noise` in counts, `charge` in pC and its relative `charge_jitter`;
- each magnet of the screen moves the centroid by `dx`, `dy` per unit of current away from `i0`, and, with `waist_x`
  (`waist_y`), changes sigma^2 by `focus_x`^2 x ((I - waist)^2 - (i0 - waist)^2): the smallest sigma at the waist. The
  same magnet can act differently on each screen (its `sim` under each);
- its power supply, from the first screen listing it: `ramp` (units/s the readback moves; 0 = at once), `noise` of the
  readback, `limit` (largest setpoint, default 1000). The magnet's current is its readback: a ramping magnet moves
  the beam as it goes.

This is a first-order model to try panels, scans and faults; it is not beam optics.

| PV (`<iocprefix>:SIM:`) | |
|---|---|
| `<magnet>:CURRENT_SP`, `CURRENT_RB`, `STATE_RB`, `STATE_SP` | the simulated power supply, as a real one: the magnet rows of the panel drive these |
| `<magnet>:FAULT` | `NONE`, `OFF`, `INTERLOCK`, `NO ANSWER` (its PVs stop answering), `STUCK` (the readback stops following) (writable) |
| `<screen>:IN` | the screen motor (writable); `inserted` in `sim` sets it at start (default: only the first screen) |
| `<screen>:FAULT` | `NONE`, `NO BEAM`, `SATURATED`, `CAMERA STOPPED`, `CAMERA OFF` (writable) |
| `<screen>:CHARGE` | the charge of each shot |
| `BEAM`, `SHOTS` | beam on or off (writable); shot counter, the `trigger` when one is configured |

A simulated IOC keeps charge sums only in a `charge_file` given on purpose, never in the real one.

## Deploy

```yaml
iocDefaults:                     # pyioc defaults --spec src/beamimage_ioc/pyioc.yaml
  beamimage:
    charturl: https://github.com/infn-epics/ioc-chart.git
    devtype: beamimage
    devgroup: diag
    image: ghcr.io/infn-epics/beam-image:0.2.0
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
          charge_pv: "LINAC:ICT01:CHARGE"     # Channel Access; pva://LINAC:ICT01:CHARGE for PV Access
```

- Do not set `gitinit` or keep a `start.sh` in `config/iocs/<ioc>`: it would run instead of `pyioc-run`.
- The configuration is read once, at start: restart the IOC after changing it.
- If clients go through a gateway with a fixed address list, that gateway needs the new IOC in its list, and usually a
  restart.

### What the camera needs

- the image as an uncompressed monochrome NTNDArray over PV Access, at `<pv>:PVA:OUTPUT`
- an areaDetector statistics plugin at `<pv>:Stats1`, readable over PV Access. With `ComputeCentroid` off, only `FIT` works
- `EPICS_CA_ADDR_LIST` reaching the IOCs of `inserted_pv`, `charge_pv` and `trigger` (ioc-chart sets it)

### Parameters

For the IOC:

| Parameter | Default | Meaning |
|---|---|---|
| `period` | 0.5 s | time between two readings |
| `stale` | 5 s | without a new image for this long, the camera counts as stopped |
| `min_signal` | 8 counts | peak below which there is no beam |
| `image_suffix`, `stats_suffix` | `:PVA:OUTPUT`, `:Stats1` | where image and statistics are, after `pv` |
| `trigger` | none | counter PV that increases at every shot: see [Charge](#charge) |
| `charge_file` | see [Charge](#charge) | JSON file keeping the summed charges across restarts |
| `simulate`, `sim_rate` | false, 2 Hz | simulate everything (see [Simulation](#simulation)), shots per second |
| `scan_enable` | false | allow automatic scans, which write the setpoint of the magnet scanned |
| `scan_data_dir` | `<data_dir>/scans` | where each scan is written to a CSV file (the start value of `SCAN:SAVE:PATH`) |
| `scan_tiff_path`, `scan_tiff_plugin` | `/nfs/data/scans`, `:TIFF1` | where the cameras save scan images (the start value of `SCAN:TIFF:PATH`); their TIFF plugin |
| `scan_timeout` | 30 s | a scan fails if the magnet does not arrive, or no usable image comes, within this time |
| `element_rb`, `element_sp`, `element_state` | `:CURRENT_RB`, `:CURRENT_SP`, `:STATE_RB` | PVs of a magnet after its `pv`; empty `sp` or `state`: not checked |
| `element_state_on` | 1 | value of the state when the magnet is on: any other (off, standby, interlock...) is a problem |
| `element_tolerance`, `element_tolerance_rel` | 0.05, 0.02 | readback farther from the setpoint than the first plus the second x setpoint is a problem |

For each screen (an entry of `devices`):

| Parameter | Default | Meaning |
|---|---|---|
| `name`, `pv` | required | name of the screen, PV prefix of its camera |
| `inserted_pv` | none | PV that is 1 when the screen is in the beam. Without it this is not checked |
| `width`, `height` | 1920, 1200 | size of the camera image. Another size gives `WRONG SIZE` |
| `binning` | 4 | pixels averaged into one, on each side |
| `aperture_x`, `aperture_y`, `aperture_r` | whole image | circle to look at, in pixels of the camera image |
| `um_per_px` | 0 | size of a pixel on the screen, in um: positions and sizes in mm. 0: results in pixels. A spectrometer's `x0`, `dispersion`, `sigma0` and `tolerance` are in the same units; the simulator still draws in pixels |
| `saturation` | 255 | counts of a saturated pixel: 255 for 8 bits, 4095 for 12 |
| `charge_pv` | none | PV of the charge of a shot reaching the screen |
| `spectrometer` | none | energy and energy spread, and centring with the dipole: see [Spectrometer](#spectrometer) |
| `path_pv`, `path_min`, `path_max` | none, -1e30, 1e30 | the beam can reach the screen only while this PV is in range, e.g. a dipole's readback |
| `sim` | none | the beam on this screen when simulating: see [Simulation](#simulation) |
| `charge_scale`, `charge_egu` | 1, `pC` | factor from `charge_pv` to `charge_egu` (negative to change the sign), and that unit |
| `elements` | none | magnets acting on the beam of the screen: see [Magnets](#magnets) |

The complete list, from the code: `pyioc docs --spec src/beamimage_ioc/pyioc.yaml`.

### Adding a screen

1. Take an image with the screen inserted and its frame visible.
2. Measure centre and radius of the screen, and set the aperture slightly smaller, so that the bright frame is outside.
3. Set `width`, `height` and `saturation` if the camera is binned or not 8 bits.
4. For results in mm, divide a known length on the screen (its diameter, or engraved marks) by its length in pixels and
   set `um_per_px`. The pixel size of the **sensor** is not the right number: it leaves out the magnification.
5. Restart the IOC. Measure again whenever the camera, its lens or its binning changes.

## PVs (`<iocprefix>:<name>:`, and `<iocprefix>:ACTIVE:`)

| PV | Meaning |
|---|---|
| `STATUS`, `MSG` | state of the screen, see below, and a short explanation |
| `MODEL` | what the virtual image is made of: `FIT` (at start) or `CAMERA` (writable) |
| `REAL`, `VIRTUAL`, `DIFF` | the images, `WIDTH` x `HEIGHT`, 8 bits, on one brightness scale. `DIFF` is 128 where they are equal, more where the real one is brighter |
| `PROF:X`, `PROF:REAL_X`, `PROF:VIRTUAL_X` (and `Y`) | projections of the two images, and their axis |
| `CAM:*`, `FIT:*` | `X`, `Y` (centroid), `SX`, `SY` (sigmas), `TILT` (deg), `MATCH` (%) |
| `UNITS` | unit of positions and sizes: `px` or `mm` |
| `PEAK`, `NOISE`, `LIGHT` | peak, noise and sum above the background, in counts |
| `SATURATED` | saturated part of the aperture, in % |
| `FRAME`, `AGE`, `SYNC` | number of the image, seconds since the last new one, image and statistics of the same frame |
| `DARK:TAKE`, `DARK:USE`, `DARK:MSG` | take the image shown as dark (writable), subtract it (writable), when it was taken |
| `CHARGE`, `CHARGE:ACC` | charge of the last shot, and summed while the screen is in |
| `CHARGE:SHOTS`, `CHARGE:SINCE`, `CHARGE:RESET` | shots summed, since when, back to 0 (writable) |
| `ELEM:JSON`, `ELEM:NAMES`, `ELEM:I` | the magnets as configured, their names, their readbacks in that order |
| `ELEM:BAD`, `ELEM:NBAD` | magnets with a problem, and how many |
| `SNAP`, `SNAP:*` | save camera images now: see [Saving camera images](#saving-camera-images) |

Under `ACTIVE:` all of these but `MODEL`, `DARK:TAKE`, `DARK:USE` and `SNAP`, and:

| PV | Meaning |
|---|---|
| `MODE` | `AUTO`: the first screen inserted; `MANUAL`: the one in `SELECT` (writable) |
| `SELECT` | screen to show; writing it sets `MANUAL` (writable) |
| `NAME`, `INDEX` | screen shown, and its place in `devices` from 0 (-1: none yet) |
| `INSERTED` | screens inserted, in beam order |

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
- `ACTIVE:` assumes the screens are listed in beam order, and that a screen in stops the beam.
- Scans move one magnet at a time and use the fit only. Emittance needs, besides the waist scan, the energy, the
  magnet's calibration and the distance to the screen: not computed yet.

## Develop

```sh
pip install -e '.[test]' && pytest       # analysis, and the IOC on a simulated camera over PV Access on localhost
pyioc-run example.yaml --check           # validate a configuration and show it resolved
```

| File | Content |
|---|---|
| `src/beamimage_ioc/analysis.py` | background, fit, virtual image and match; only numpy, no EPICS |
| `src/beamimage_ioc/ioc.py` | reading the camera, records and status, active screen, charge, magnets |
| `src/beamimage_ioc/scan.py` | automatic scans, what blocks them, their fits |
| `src/beamimage_ioc/snap.py` | camera images saved on request (SNAP) |
| `src/beamimage_ioc/spectro.py` | spectrometer: dipole calibration, energy, spread, centring |
| `src/beamimage_ioc/tiff.py` | saving a scan's images through the camera's TIFF plugin; index.csv |
| `src/beamimage_ioc/sim.py` | the simulation: cameras, motors, charge, power supplies, faults |
| `src/beamimage_ioc/pyioc.yaml` | parameters, as epik8s-pyioc validates them |
| `tests/sim.yaml`, `tests/test_sim.py` | a simulated beamline, and the tests run on it: magnets, scans, every fault |
| `tests/fake_camera.py` | simulated camera, two screen motors, a charge, and a magnet that moves and focuses the beam |
