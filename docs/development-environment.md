# Development environment

The full local development environment includes the API, workflow agents, and
test dependencies. From the project root, install them into the project
virtual environment with PowerShell:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q
```

`requirements-agents.txt` lists the Python dependencies for the geospatial,
OD, and route agents. `requirements-api-test.txt` includes the API runtime and
its test client dependencies; `requirements-dev.txt` combines these with
pytest.

The full workflow also uses the SUMO executables `netconvert` and `sumo`.
Install SUMO separately and ensure its `bin` directory is on `PATH`; the SUMO
Python package does not provide these executables. Set
`simulation.sumo_executable` to `sumo` to resolve it from `PATH`; absolute and
project-relative executable paths are also supported, but absolute paths are
machine-specific.
