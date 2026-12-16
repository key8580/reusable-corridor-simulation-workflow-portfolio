# Reusable Corridor Simulation Workflow

A local-first research prototype for preparing, running, validating, and
reporting freeway corridor simulations with SUMO. The workflow is organized
into gated stages G0–G11 and includes a local dashboard for setup, execution,
and results review.

**Case study and demo:** <https://key8580.github.io/reusable-corridor-simulation-workflow-portfolio/>

![Example dashboard results](docs/images/dashboard-results.webp)

![SUMO corridor simulation view](docs/images/sumo-run.gif)

## What is included

- Workflow services, dashboard, canonical agent implementations, and tests.
- A generic template and I-4, I-75, and I-10 configuration examples.
- Project documentation and an I-10 dashboard-results showcase.

This is a research prototype, not a field-calibrated traffic model or a
production planning tool. Demand uses static traffic data and design-hour
factors; review the corridor-specific limitations before interpreting results.

## Quick start

Requires Python 3.11 or newer. SUMO is required for simulation stages. The
dashboard and automated tests can be run without SUMO.

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe src\corridor_setup_wizard.py --port 8001
```

Open <http://127.0.0.1:8001/>.

## Demo inputs

The I-10 example is the featured showcase. Corridor configs are references;
raw GIS inputs, source networks, approval records, and generated run outputs
are intentionally not bundled in this portfolio copy. Obtain or prepare
required inputs locally and review their terms before use. See
[DATA_SOURCES.md](DATA_SOURCES.md).

The full test suite runs without SUMO. The I-75 readiness test is skipped
unless SUMO and that profile's source inputs are available locally.

## Documentation

- [Reusable workflow](docs/Reusable_Freeway_Corridor_Simulation_Agent.md)
- [Generic corridor configuration](docs/v4_Generic_Corridor_Configuration.md)
- [Network and data preparation](docs/config-driven-network-and-data-preparation.md)
- [Dashboard and lineage API](docs/v4.3_FastAPI_Read_Service.md)
- [Contracts](docs/contracts/)

## License

The MIT license applies to project source code only. External data has separate
terms; see [DATA_SOURCES.md](DATA_SOURCES.md).
