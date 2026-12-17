# Real-data samples (fetch lists)

Repo-relative paths of annexed files to `git annex get` for development. The data stays in the
user's annex repos; only these lists live here.

- `fetch_dtu.txt`: DTU PTC (`D:\testdata\DTU_dettest2`, remote `deimosdev`, needs campus network/VPN),
  14 files, 364 MB. Slot 1 flats at levels 0.000 / 0.485 / 1.514 / 2.939 / 3.000, both reps where
  useful (confirms level = lit time and dark + lit = 3 s); slot 5 at three levels + bias (second CCD);
  bias + one flat from a second run (20261008-031855) for per-run variation.
- `fetch_opmd.txt`: Oxford opmd teststand (`D:\testdata\opmd_teststand`, remote `cluster`, also on
  pplxdaq13), 36 files, 464 MB. Different instrument and DAQ, 2018-2024: wavelength scan (`lambda`),
  PTCs from 2019 and 2020 (different naming eras), flat run with `spectrum` frames (2021), dark (2021),
  Fe55 (2018 and 2024), pocket pumping (`trap`), superflat at 550 nm. Includes annexed sidecars
  (`metadata.json`, `git_repo_patch.patch`); sidecars stored in plain git are already present.
  Some older runs (e.g. flat/1 2018-early 2019) have no recorded copies anywhere and were avoided.

opmd raw files are WSL-created symlinks, invisible to Windows git-annex `find` and to Windows Python;
fetch from WSL, and labcatalog's annex backend must resolve keys via git, not the filesystem.
