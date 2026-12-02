# District Profile Platform

A modular Python platform and local **FastAPI** workbench for generating, simulating, and evaluating building energy demand and PV generation profiles using RWTH-EBC's **DistrictGenerator**.

The platform decouples input preparation from the untouched upstream **DistrictGenerator** simulation engine. Three independent input pipelines produce an identical 18-column scenario contract (`ScenarioArtifactContract`):

- **Real-World GIS (ALKIS):** Filters building datasets, classifies TABULA archetypes and age classes, back-calculates reference floor areas using TEASER 1.3.0 geometry factors, and calibrates roof PV fractions.
- **Statistical Synthetic Districts:** Profiles real ALKIS districts into validated JSON distributions and samples synthetic, topologically valid building stocks.
- **Parametric User Scenarios:** Builds custom building groups directly from user parameters without requiring GIS files.

## Prerequisites

- **Git** (with submodule support)
- **Python 3.10+**

## Quick Setup (Recommended)

1. Clone the repository including the pinned **DistrictGenerator** submodule:

```bash
git clone --recurse-submodules <repository-url>
cd buildsim
```

2. Run the automated setup script to initialize submodules, create `.venv`, install `external/districtgenerator` and `requirements.txt` in editable mode, and verify imports:

```bash
# Linux / macOS / Git Bash
./setup.sh
```

```powershell
# Windows PowerShell (via Git Bash)
& "C:\Program Files\Git\bin\bash.exe" setup.sh
```

3. Activate the virtual environment:

```bash
# Linux / macOS
source .venv/bin/activate
```

```powershell
# Windows PowerShell
.\.venv\Scripts\Activate.ps1
```

### Manual Setup (Alternative)

```bash
git submodule update --init --recursive
python -m venv .venv
# Activate .venv, then install upstream DistrictGenerator and platform dependencies:
pip install -e ./external/districtgenerator
pip install -r requirements.txt
```

## How to Use

Place raw source files (such as ALKIS `.parquet`/`.geojson` files or DistrictGenerator `.env` configs) in `data/raw/`, or upload them directly through the web interface.

### 1. Local Web Application

Start the **FastAPI** server and open `http://127.0.0.1:8000`:

```bash
python scripts/run_web.py --host 127.0.0.1 --port 8000
```

The dashboard is organized into five sequential tabs:

1. **Data Prep & GIS:** Upload files to `data/raw/` or `data/interim/`, filter and trim GIS datasets into `data/interim/filtered_gis/`, and preprocess them into DistrictGenerator scenario CSVs.
2. **Synthetic District:** Profile a real ALKIS dataset into `data/interim/profiles/` and generate synthetic GeoParquet districts and scenarios.
3. **User Scenario:** Define custom building groups (archetype, year/epoch, footprint or reference area, retrofit, heater, PV) to build scenarios without GIS data.
4. **Simulation:** Launch asynchronous **DistrictGenerator** runs on any generated scenario, monitor background jobs, and inspect per-building summary metrics.
5. **Results & Evaluation:** Inspect annual demand tables, render timeseries and occupancy diagnostic charts, and benchmark simulated annual electricity against real-world GIS consumption.

### 2. Command-Line Interface

Preprocess a GIS dataset and run **DistrictGenerator** (add `--dry-run` to export the scenario CSV without simulating):

```bash
python scripts/run_district.py -f data/interim/filtered_gis/filtered_mfh_elec_5.parquet --retrofit 0
```

Render and export plots from completed simulation outputs:

```bash
python scripts/plot_district.py --scenario filtered_mfh_elec_5_dg --plot balance --cols elec,pv --freq ME
```

### 3. Interactive Notebooks

Thin notebooks under `notebooks/` import directly from `src/` for custom exploration:

- `notebooks/alkis_district_profiler.ipynb` — Interactive district profiling, footprint mapping, and synthetic generation.
- `notebooks/compare_elec_mfh.ipynb` — Step-by-step GIS filtering and real-versus-simulated electricity benchmarking.

## Updating Upstream DistrictGenerator

Because `external/districtgenerator/` is tracked as an isolated Git submodule, pull upstream updates without altering local code:

```bash
git submodule update --remote external/districtgenerator
```

## Directory Layout

- `external/districtgenerator/` — Untouched upstream **DistrictGenerator** Git submodule.
- `src/core/` — Shared constants (`constants.py`), TEASER 1.3.0 TABULA geometry factors (`tabula_geometry.py`), GIS loader (`gis_loader.py`), and Pydantic contracts (`contracts.py`).
- `src/pipelines/` — Input pipelines (`gis_preprocessing`, `synthetic_gis`, `user_scenario`) emitting standardized scenario artifacts.
- `src/simulation/` — Isolated **DistrictGenerator** runner (`runner.py`) and timeseries postprocessor (`postprocessor.py`).
- `src/evaluation/` — Independent GIS filtering, report-linked comparison metrics (`comparator.py`), and Matplotlib visualization builders (`plots.py`).
- `src/web/` — FastAPI server (`server.py`), background job manager (`jobs.py`), path guards (`paths.py`), API routers (`routes/`), and HTML/CSS/JS frontend (`templates/`, `static/`).
- `scripts/` — CLI entry points (`run_district.py`, `plot_district.py`, `run_web.py`).
- `notebooks/` — Interactive Jupyter notebooks.
- `data/` — Separated storage tiers (`raw/`, `interim/filtered_gis/`, `interim/profiles/`, `interim/scenarios/`, `results/demands/`, `results/generation/`, `results/evaluations/`).
- `setup.sh`, `requirements.txt`, `pyproject.toml` — Automated onboarding and package configuration.