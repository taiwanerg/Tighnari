# Third-party software, assets and data

Tighnari-SeisLOC's original code is AGPL-3.0-only (see LICENSE). This does not relicense third-party data or assets.

- TWERG branding: `assets/twerg_logo_clear.png` is copied from `TWERG-Bot/photos/twerg_logo_clear.png`. The logo and trademark remain with Taiwan Earthquake Recording Group. The map uses a white translucent watermark; provenance is in `assets/branding.provenance.json`.
- SeisBench: GPL-3.0, https://github.com/seisbench/seisbench . Model weights are downloaded separately from its official repository; the original PhaseNet v2 metadata states original MIT release, and geofon v2 metadata requests citation of SeisBench. Metadata/hashes are saved locally. No weights are redistributed in this project.
- PhaseNet: Zhu & Beroza, https://doi.org/10.1093/gji/ggy423 . Weights/model metadata retain upstream provenance.
- ObsPy and its dependencies: retain their respective upstream licenses; https://github.com/obspy/obspy . NumPy/SciPy, FastAPI, Uvicorn, HTTPX, Pillow, PyTorch, Shapely and pyproj remain under their own published terms.
- Noto Sans TC: SIL Open Font License 1.1. Original license is bundled in `legacy/assets/NotoSansTC-OFL.txt`; the bundled font retains its original license.
- Natural Earth: public domain, https://www.naturalearthdata.com/about/terms-of-use/ . Regional geometries are clipped/simplified; they are geographic context, not an assertion about disputed borders.
- NLSC Taiwan town boundaries: Government Data Open License v1.0. Source: https://maps.nlsc.gov.tw/pro/download.jsp . 368 administrative polygons, including the official corrected Majia/Sanhe geometry. Source/output hashes, CRS limitations and simplification details are in package `assets/geography.provenance.json`. TWD97 geographic coordinates are used as WGS84-compatible at approximately metre-level datum precision.
- EarthScope/IRIS: https://www.earthscope.org/data/terms-and-conditions/ . Cite individual networks (e.g. TW, IU, JP) and their FDSN network DOIs where applicable. Metadata and archived waveforms do not acquire the project's software license. Raw records are local downloads, not part of the distribution.
- GEOFON/GFZ: https://geofon.gfz.de/ . Provider/station availability, restrictions and network attribution remain recorded in acquisition manifests. Metadata availability alone does not establish waveform access.
- GlobalQuake historical design: public SHA c96985c86d5fb10c05d46054b0efc27d9cab7f53, MIT, Copyright 2023 xspanger3770. Public design reference.
- Shin (1993) ML, Tsuboi et al. (1995) Mwp and the other method references are listed in `README.md`. Early-est (https://doi.org/10.5194/nhess-15-2019-2015) and FilterPicker (https://doi.org/10.1785/gssrl.83.3.531) are public method references. The project uses an independent implementation.

## QuakeNeko (ExpTech)

QuakeNeko, AGPL-3.0-only, https://github.com/ExpTechTW/QuakeNeko , by YuYu1015 (GitHub whes1015, ExpTech). The repository's LICENSE is the unmodified AGPL text with no copyright line and the source files carry no headers; the workspace `Cargo.toml` lists `authors = ["YuYu1015"]` (checked 2026-12-22). Tighnari is AGPL-3.0-only, so the ported parts stay under the same license. Benchmarks used commit 01efd56f197b680e9fb4d5d01ccf497e465236c8. QuakeNeko's `cmt.rs` is itself ported from gdms-eq (`internal/cmt`, `internal/focal`).

- Ported code: `processing/channel_qc.py` is a Python port of `qn-pipeline` `qc.rs` (dead/stuck, railed and baseline-drift checks on raw counts, with QuakeNeko's thresholds). Tighnari's changes are listed in the module docstring.
- Reimplemented algorithm: `processing/aqua.py` follows the NIED AQUA-CMT recipe as implemented in QuakeNeko `qn-magnitude` `cmt.rs`: magnitude-scaled band and window, deviatoric least squares with one centroid shift, grid search, station screens, worst-quarter drop, A-D grade and the M0 definition. It runs on Tighnari's own Green's function stores.
- Derived data: the TW-PS-H14 grid (below); the `BEND_KM` lateness curve in `processing/travel3d.py`, fitted against QuakeNeko's fast-marching travel-time tables (commit 01efd56); and the 1-D averaging box (`taiwan_h14_1d`) plus two gdms-eq conventions in the same module (Vs at most Vp/1.4, vertical legs above sea level).
- Design ideas, independent code: post-location rescan (`processing/rescan.py`), best-first association with re-search and the median/MAD residual gate (`processing/location.py`, both off by default).

ExpTech's historical travel table has no verified license at the referenced commit and is not bundled; existing local copies are only available through explicit legacy comparison workflows.


## Optional GDMS manual login

- Selenium: Apache-2.0, https://github.com/SeleniumHQ/selenium. Opens a visible Microsoft Edge window for a person to log in; no automatic login, Chrome attachment or data scraping.

## Optional regional CMT and W-phase research

- Pyrocko and Fomosto/QSEIS: GPLv3. The optional Pyrocko package and the QSEIS 2006b executable are installed separately. QSEIS source and license are at https://git.pyrocko.org/pyrocko/fomosto-qseis .
- Taiwan Green-function models use Wu et al. (2007), Table 1 (https://doi.org/10.1029/2007JB004983), and Pyrocko's default ak135-f density and attenuation. The model provenance is written into the locally generated stores.
- The locator's first-arrival table (`assets/taiwan_wu2007_first_arrival.npz`) is computed with ObsPy TauP from the same Wu et al. (2007) Table 1 crust over iasp91.
- TW-PS-H14 3-D Vp/Vs model (Huang et al. 2014, EPSL 392:177; IRIS/EarthScope EMC model EMC-TW-PS-H14). The grid in `assets/tw_ps_h14.npz` is converted from QuakeNeko's `assets/velocity/tw_ps_h14.bin` at commit 01efd56, now `assets/traveltime/regional/taiwan/tw_ps_h14.bin.gz` (AGPL-3.0, https://github.com/ExpTechTW/QuakeNeko), the same grid gdms-eq uses. The locator's 1-D table, ray paths and TauP model (`assets/taiwan_h14*.npz`) are derived from it with `scripts/build_h14_model.py`. Source hash and build details are in `assets/tw_ps_h14.provenance.json`. Cite the model authors and the EMC when publishing locations.
- Geoscience Australia's ga-wphase is used through a standalone offline adapter with a separately installed backend and W-phase Green-function database. Upstream source and license are at https://github.com/GeoscienceAustralia/ga-wphase .
