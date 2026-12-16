"""Serve a local browser-based corridor configuration wizard."""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Any, Literal

import uvicorn
import yaml
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from api import create_app as create_registry_read_app
from corridor_config import (
    UnsupportedCorridorSchemaError,
    assess_corridor_readiness,
    normalize_corridor_config,
)
from dashboard_insights import create_dashboard_insights_router
from dashboard_workflow_control import create_workflow_control_router
from project_setup_agent import (
    PROJECT_SETUP_REQUIRED_AGENT_SCRIPTS,
    PROJECT_SETUP_REQUIRED_PATH_INPUTS,
)
from simulation_readiness import evaluate_full_pipeline_readiness


PROJECT_ROOT = Path(__file__).resolve().parents[1]
WEB_ROOT = PROJECT_ROOT / "web"
CONFIG_FILENAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.yaml\Z")


class ReadinessRequest(BaseModel):
    config: dict[str, Any]
    profile: Literal["project_setup", "full_pipeline"] = "project_setup"
    target: Literal["smoke", "production", "workflow_complete"] = "smoke"
    run_id: str | None = None
    execution_id: str | None = None


class SaveConfigurationRequest(BaseModel):
    filename: str
    config: dict[str, Any]


def _validate_filename(filename: str) -> None:
    if not CONFIG_FILENAME_PATTERN.fullmatch(filename):
        raise HTTPException(
            status_code=422,
            detail=(
                "Filename must contain only letters, numbers, dots, underscores, "
                "or hyphens and end in .yaml."
            ),
        )


def _config_path(config_directory: Path, filename: str) -> Path:
    _validate_filename(filename)
    candidate = config_directory / filename
    try:
        candidate.resolve(strict=True).relative_to(config_directory.resolve())
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Configuration not found")
    except ValueError:
        raise HTTPException(
            status_code=404,
            detail="Configuration path must remain inside the configs directory",
        )
    if candidate.is_symlink() or not candidate.is_file():
        raise HTTPException(status_code=404, detail="Configuration not found")
    return candidate


def create_app(project_root: str | Path = PROJECT_ROOT) -> FastAPI:
    root = Path(project_root).expanduser().resolve()
    config_directory = root / "configs"
    web_page = WEB_ROOT / "corridor_setup_wizard.html"
    app = FastAPI(title="Corridor Simulation Dashboard", version="1.0.0")

    @app.get("/", include_in_schema=False)
    def wizard_page() -> FileResponse:
        if not web_page.is_file():
            raise HTTPException(status_code=500, detail="Wizard page is unavailable")
        return FileResponse(web_page, media_type="text/html")

    @app.get("/api/configs")
    def list_configurations() -> dict[str, list[str]]:
        if not config_directory.is_dir():
            return {"configurations": []}
        filenames = sorted(
            path.name
            for path in config_directory.glob("*.yaml")
            if path.is_file() and not path.is_symlink()
        )
        return {"configurations": filenames}

    @app.get("/api/configs/{filename}")
    def get_configuration(filename: str) -> dict[str, Any]:
        path = _config_path(config_directory, filename)
        try:
            config = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Configuration YAML could not be parsed: {exc}",
            ) from exc
        except OSError as exc:
            raise HTTPException(
                status_code=500,
                detail=f"Configuration could not be read: {exc}",
            ) from exc
        if not isinstance(config, dict):
            raise HTTPException(
                status_code=422,
                detail="Configuration YAML must contain a top-level mapping",
            )
        try:
            normalize_corridor_config(config)
        except UnsupportedCorridorSchemaError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"filename": filename, "config": config}

    @app.post("/api/readiness")
    def check_readiness(request: ReadinessRequest) -> dict[str, Any]:
        if request.profile == "full_pipeline":
            try:
                report = evaluate_full_pipeline_readiness(
                    request.config,
                    project_root=root,
                    target=request.target,
                    run_id=request.run_id,
                    execution_id=request.execution_id,
                )
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            return {"report": report}
        report = assess_corridor_readiness(
            request.config,
            project_root=root,
            required_path_inputs=PROJECT_SETUP_REQUIRED_PATH_INPUTS,
            required_agent_scripts=PROJECT_SETUP_REQUIRED_AGENT_SCRIPTS,
        )
        try:
            normalized = normalize_corridor_config(request.config)
        except (UnsupportedCorridorSchemaError, ValueError):
            return {"report": report, "yaml_preview": None}
        yaml_preview = yaml.safe_dump(
            normalized.config,
            sort_keys=False,
            allow_unicode=True,
        )
        return {
            "report": report,
            "normalized_config": normalized.config,
            "yaml_preview": yaml_preview,
        }

    @app.post("/api/configs", status_code=201)
    def save_configuration(
        request: SaveConfigurationRequest,
    ) -> dict[str, Any]:
        _validate_filename(request.filename)
        try:
            normalized = normalize_corridor_config(request.config)
        except UnsupportedCorridorSchemaError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        try:
            yaml_text = yaml.safe_dump(
                normalized.config,
                sort_keys=False,
                allow_unicode=True,
            )
        except (TypeError, yaml.YAMLError) as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Configuration cannot be written as YAML: {exc}",
            ) from exc

        config_directory.mkdir(parents=True, exist_ok=True)
        destination = config_directory / request.filename
        created = False
        try:
            handle = destination.open("x", encoding="utf-8", newline="\n")
            created = True
            with handle:
                handle.write(yaml_text)
        except FileExistsError as exc:
            raise HTTPException(
                status_code=409,
                detail="A configuration with that filename already exists",
            ) from exc
        except OSError as exc:
            if created:
                destination.unlink(missing_ok=True)
            raise HTTPException(
                status_code=500,
                detail=f"Configuration could not be saved: {exc}",
            ) from exc

        report = assess_corridor_readiness(
            normalized,
            project_root=root,
            required_path_inputs=PROJECT_SETUP_REQUIRED_PATH_INPUTS,
            required_agent_scripts=PROJECT_SETUP_REQUIRED_AGENT_SCRIPTS,
        )
        return {
            "filename": request.filename,
            "path": str(destination.relative_to(root)),
            "report": report,
            "normalized_config": normalized.config,
            "yaml_preview": yaml_text,
        }

    app.mount(
        "/api/registry",
        create_registry_read_app(
            database=root / "runs" / "runs.db",
            project_root=root,
        ),
    )
    app.include_router(create_dashboard_insights_router(root))
    app.include_router(
        create_workflow_control_router(
            root,
            lambda filename: _config_path(config_directory, filename),
        )
    )

    return app


app = create_app()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8001)
    args = parser.parse_args()
    uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
