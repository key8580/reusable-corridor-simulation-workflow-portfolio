"""Load, normalize, and assess reusable freeway corridor configuration."""

from __future__ import annotations

import copy
import math
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import yaml


SUPPORTED_DIRECTIONS = ("EB", "WB", "NB", "SB")
AGENT_SCRIPT_KEYS = (
    "corridor_definition",
    "data_preparation",
    "od_generation",
    "route_generation",
    "simulation",
    "validation",
    "traffic_analysis",
    "scenario_analysis",
    "report",
)
SUPPORTED_SCHEMA_VERSION = 1


class UnsupportedCorridorSchemaError(ValueError):
    """The corridor configuration version is not supported by this reader."""


@dataclass(frozen=True)
class NormalizedCorridorConfig:
    config: dict[str, Any]
    source_schema_version: int | None
    legacy_unversioned: bool


def normalize_corridor_config(config: Any) -> NormalizedCorridorConfig:
    """Normalize legacy unversioned configuration without mutating its source."""
    if isinstance(config, NormalizedCorridorConfig):
        return config
    if not isinstance(config, dict):
        raise ValueError("Corridor configuration must be a YAML mapping")

    legacy_unversioned = "schema_version" not in config
    source_schema_version = None if legacy_unversioned else config["schema_version"]
    if not legacy_unversioned and (
        type(source_schema_version) is not int
        or source_schema_version != SUPPORTED_SCHEMA_VERSION
    ):
        raise UnsupportedCorridorSchemaError(
            "Unsupported corridor configuration schema_version: "
            f"{source_schema_version!r}"
        )

    normalized = copy.deepcopy(config)
    normalized["schema_version"] = SUPPORTED_SCHEMA_VERSION
    return NormalizedCorridorConfig(
        config=normalized,
        source_schema_version=source_schema_version,
        legacy_unversioned=legacy_unversioned,
    )


def load_corridor_config_document(
    path: str | Path,
) -> NormalizedCorridorConfig:
    """Load a configuration with its legacy/version provenance."""
    config_path = Path(path)
    if not config_path.exists():
        raise FileNotFoundError(f"Corridor configuration not found: {config_path}")

    raw_config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    normalized = normalize_corridor_config(raw_config)
    validate_corridor_config(normalized.config)
    return normalized


def load_corridor_config(path: str | Path) -> dict[str, Any]:
    """Load and validate configuration, preserving the existing dict API."""
    return load_corridor_config_document(path).config


def resolve_sumo_executable(
    configured_path: str | Path,
    project_root: str | Path,
) -> Path:
    """Resolve SUMO from an absolute path, project-relative path, or PATH."""
    configured_text = str(configured_path).strip()
    if not configured_text:
        raise ValueError("simulation.sumo_executable must not be empty.")

    configured = Path(configured_text).expanduser()
    if configured.is_absolute():
        candidate = configured
    elif "/" in configured_text or "\\" in configured_text:
        candidate = Path(project_root).expanduser() / configured
    else:
        located = shutil.which(configured_text)
        candidate = (
            Path(located)
            if located
            else Path(project_root).expanduser() / configured
        )

    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError as exc:
        raise FileNotFoundError(
            f"SUMO executable {configured_text!r} was not found. Configure an "
            "absolute path, a project-relative path, or a command on PATH."
        ) from exc
    if not resolved.is_file():
        raise FileNotFoundError(
            f"SUMO executable {configured_text!r} is not a file: {resolved}"
        )
    return resolved


def enabled_directions(config: dict[str, Any]) -> list[str]:
    directions = config.get("directions", {})
    if not isinstance(directions, dict):
        return []
    return [
        direction
        for direction in SUPPORTED_DIRECTIONS
        if isinstance(directions.get(direction), dict)
        and directions[direction].get("enabled") is True
    ]


def _finding(code: str, field: str, message: str) -> dict[str, str]:
    return {"code": code, "field": field, "message": message}


def _configuration_blockers(config: dict[str, Any]) -> list[dict[str, str]]:
    blockers: list[dict[str, str]] = []

    def add(code: str, field: str, message: str) -> None:
        blockers.append(_finding(code, field, message))

    sections: dict[str, dict[str, Any]] = {}
    for section in (
        "project",
        "network",
        "boundaries",
        "directions",
        "inputs",
        "simulation",
        "outputs",
    ):
        value = config.get(section)
        if section not in config:
            add(
                "missing_section",
                section,
                f"Missing corridor configuration section: {section}",
            )
        elif not isinstance(value, dict):
            add(
                "invalid_section",
                section,
                f"Corridor configuration section {section} must be a mapping",
            )
        else:
            sections[section] = value

    project = sections.get("project")
    if project is not None:
        for field in ("id", "name"):
            if not isinstance(project.get(field), str) or not project[field].strip():
                add(
                    "missing_project_identity",
                    f"project.{field}",
                    "project.id and project.name are required",
                )

    network = sections.get("network")
    if network is not None and (
        not isinstance(network.get("type"), str)
        or not network["type"].strip()
    ):
        add("missing_network_type", "network.type", "network.type is required")

    boundaries = sections.get("boundaries")
    if boundaries is not None:
        for name in ("north", "south", "east", "west"):
            field = f"boundaries.{name}"
            if name not in boundaries:
                add("missing_boundary", field, f"Missing boundary: {name}")
                continue
            boundary = boundaries[name]
            if not isinstance(boundary, dict):
                add(
                    "invalid_boundary",
                    field,
                    f"Boundary {name} must be a mapping",
                )
                continue
            if not isinstance(boundary.get("active"), bool):
                add(
                    "invalid_boundary_active",
                    f"{field}.active",
                    f"Boundary {name}.active must be a boolean",
                )
            elif boundary["active"] and (
                not isinstance(boundary.get("name"), str)
                or not boundary["name"].strip()
            ):
                add(
                    "missing_boundary_name",
                    f"{field}.name",
                    f"Active boundary {name} requires a name",
                )

    directions = sections.get("directions")
    active_directions: list[tuple[str, dict[str, Any]]] = []
    if directions is not None:
        for direction in directions:
            if direction not in SUPPORTED_DIRECTIONS:
                add(
                    "unsupported_direction",
                    f"directions.{direction}",
                    f"Unsupported direction: {direction}",
                )
        for direction in SUPPORTED_DIRECTIONS:
            definition = directions.get(direction)
            if definition is None:
                continue
            if not isinstance(definition, dict):
                add(
                    "invalid_direction",
                    f"directions.{direction}",
                    f"{direction} direction must be a mapping",
                )
                continue
            if "enabled" in definition and not isinstance(
                definition["enabled"], bool
            ):
                add(
                    "invalid_direction_enabled",
                    f"directions.{direction}.enabled",
                    f"{direction}.enabled must be a boolean",
                )
            if definition.get("enabled") is True:
                active_directions.append((direction, definition))

    if directions is not None and not active_directions:
        add(
            "no_enabled_directions",
            "directions",
            "At least one traffic direction must be enabled",
        )

    if boundaries is not None:
        for direction, definition in active_directions:
            for role in ("origin", "destination"):
                boundary_name = definition.get(f"{role}_boundary")
                field = f"directions.{direction}.{role}_boundary"
                if not isinstance(boundary_name, str) or boundary_name not in boundaries:
                    add(
                        "invalid_direction_boundary",
                        field,
                        f"{direction} {role}_boundary is invalid",
                    )
                    continue
                boundary = boundaries[boundary_name]
                if (
                    not isinstance(boundary, dict)
                    or boundary.get("active") is not True
                ):
                    add(
                        "inactive_direction_boundary",
                        field,
                        f"{direction} {role}_boundary must reference an active boundary",
                    )

    for direction, definition in active_directions:
        for field_name in (
            "origin_edges",
            "destination_edges",
            "origin_roadways",
            "destination_roadways",
        ):
            values = definition.get(field_name)
            if (
                not isinstance(values, list)
                or not values
                or any(not isinstance(value, str) or not value.strip() for value in values)
            ):
                add(
                    "missing_direction_mapping",
                    f"directions.{direction}.{field_name}",
                    f"{direction} {field_name} must be a non-empty list of strings",
                )
        corridor_order = definition.get("corridor_order")
        if corridor_order is not None and (
            not isinstance(corridor_order, str)
            or corridor_order not in {"ascending", "descending"}
        ):
            add(
                "invalid_corridor_order",
                f"directions.{direction}.corridor_order",
                f"{direction} corridor_order must be ascending or descending",
            )

    od = config.get("od", {})
    if not isinstance(od, dict):
        add("invalid_section", "od", "Corridor configuration section od must be a mapping")
    else:
        allocation_method = od.get("allocation_method", "event_sweep")
        if not isinstance(allocation_method, str) or allocation_method not in {
            "event_sweep",
            "capped_proportional_downstream",
        }:
            add(
                "invalid_allocation_method",
                "od.allocation_method",
                f"Unsupported OD allocation method: {allocation_method}",
            )

    simulation = sections.get("simulation")
    if simulation is not None:
        for field in (
            "smoke_duration",
            "production_duration",
            "step_length",
            "truck_share",
        ):
            if field not in simulation:
                add(
                    "missing_simulation_setting",
                    f"simulation.{field}",
                    f"Missing simulation setting: {field}",
                )
                continue
            value = simulation[field]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                add(
                    "invalid_simulation_setting",
                    f"simulation.{field}",
                    f"simulation.{field} must be a finite number",
                )
            elif field == "truck_share":
                if not 0 <= value <= 1:
                    add(
                        "invalid_truck_share",
                        "simulation.truck_share",
                        "truck_share must be between zero and one",
                    )
            elif value <= 0:
                add(
                    "invalid_simulation_setting",
                    f"simulation.{field}",
                    f"simulation.{field} must be greater than zero",
                )

    outputs = sections.get("outputs")
    if outputs is not None and (
        not isinstance(outputs.get("runs"), str) or not outputs["runs"].strip()
    ):
        add(
            "missing_runs_output",
            "outputs.runs",
            "outputs.runs must be a non-empty path",
        )

    agents = config.get("agents")
    if agents is not None:
        if not isinstance(agents, dict):
            add("invalid_section", "agents", "Corridor configuration agents must be a mapping")
        else:
            for name, value in agents.items():
                field = f"agents.{name}"
                if name not in AGENT_SCRIPT_KEYS:
                    add(
                        "unknown_agent_script",
                        field,
                        f"Unknown configured agent script: {name}",
                    )
                if not isinstance(value, str) or not value.strip():
                    add(
                        "invalid_agent_script",
                        field,
                        f"{field} must be a non-empty project-relative path",
                    )
                    continue
                agent_path = Path(value).expanduser()
                if agent_path.is_absolute() or ".." in agent_path.parts:
                    add(
                        "invalid_agent_script",
                        field,
                        f"{field} must remain inside the project root",
                    )

    shortfalls = config.get("accepted_shortfalls")
    if shortfalls is not None:
        if not isinstance(shortfalls, dict):
            add(
                "invalid_accepted_shortfalls",
                "accepted_shortfalls",
                "accepted_shortfalls must be a mapping of numeric tolerances",
            )
        else:
            for name, value in shortfalls.items():
                if (
                    not isinstance(name, str)
                    or isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                ):
                    add(
                        "invalid_accepted_shortfall",
                        f"accepted_shortfalls.{name}",
                        "Accepted shortfalls must be finite numeric tolerances",
                    )

    scenario = config.get("scenario")
    if scenario is not None:
        if not isinstance(scenario, dict):
            add(
                "invalid_section",
                "scenario",
                "Corridor configuration section scenario must be a mapping",
            )
        elif "multipliers" in scenario:
            multipliers = scenario["multipliers"]
            if (
                not isinstance(multipliers, list)
                or any(
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                    or value <= 0
                    for value in multipliers
                )
            ):
                add(
                    "invalid_scenario_multipliers",
                    "scenario.multipliers",
                    "Scenario multipliers must be positive finite numbers",
                )

    return blockers


def validate_corridor_config(config: dict[str, Any]) -> None:
    normalized = normalize_corridor_config(config)
    blockers = _configuration_blockers(normalized.config)
    if blockers:
        raise ValueError(blockers[0]["message"])


def assess_corridor_readiness(
    config: Any,
    *,
    project_root: str | Path,
    required_path_inputs: Iterable[str] | None = None,
    required_agent_scripts: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Return blockers and warnings without changing or writing the config."""
    blockers: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    if isinstance(config, NormalizedCorridorConfig):
        raw_version = config.source_schema_version
        legacy_unversioned = config.legacy_unversioned
    else:
        raw_version = (
            config.get("schema_version") if isinstance(config, dict) else None
        )
        legacy_unversioned = (
            isinstance(config, dict) and "schema_version" not in config
        )

    try:
        normalized = normalize_corridor_config(config)
    except UnsupportedCorridorSchemaError as exc:
        blockers.append(_finding("unsupported_schema_version", "schema_version", str(exc)))
        normalized = None
    except ValueError as exc:
        blockers.append(_finding("invalid_config", "configuration", str(exc)))
        normalized = None

    corridor_id = None
    if normalized is not None:
        project = normalized.config.get("project")
        if isinstance(project, dict) and isinstance(project.get("id"), str):
            corridor_id = project["id"]
        blockers.extend(_configuration_blockers(normalized.config))
        if normalized.legacy_unversioned:
            warnings.append(
                _finding(
                    "legacy_unversioned_config",
                    "schema_version",
                    "This legacy configuration is normalized as schema_version 1 "
                    "in memory; the source file is unchanged.",
                )
            )

    if required_path_inputs is None:
        warnings.append(
            _finding(
                "input_requirements_not_supplied",
                "inputs",
                "Workflow-required input paths were not supplied; file readiness "
                "cannot be certified.",
            )
        )
    elif normalized is not None:
        if isinstance(required_path_inputs, str):
            blockers.append(
                _finding(
                    "invalid_input_requirements",
                    "inputs",
                    "required_path_inputs must be an iterable of input keys, "
                    "not one string.",
                )
            )
        else:
            try:
                required_keys = list(dict.fromkeys(required_path_inputs))
            except TypeError:
                blockers.append(
                    _finding(
                        "invalid_input_requirements",
                        "inputs",
                        "required_path_inputs must be an iterable of input keys.",
                    )
                )
                required_keys = []

            input_values = normalized.config.get("inputs")
            for key in required_keys:
                if not isinstance(key, str) or not key.strip():
                    blockers.append(
                        _finding(
                            "invalid_input_key",
                            "inputs",
                            "Required input keys must be non-empty strings.",
                        )
                    )
                    continue
                if not isinstance(input_values, dict) or key not in input_values:
                    blockers.append(
                        _finding(
                            "required_input_missing",
                            f"inputs.{key}",
                            f"Required input {key!r} is not configured.",
                        )
                    )
                    continue
                value = input_values[key]
                if not isinstance(value, str) or not value.strip():
                    blockers.append(
                        _finding(
                            "invalid_required_input_path",
                            f"inputs.{key}",
                            f"Required input {key!r} must be a non-empty file path.",
                        )
                    )
                    continue
                input_path = Path(value).expanduser()
                if input_path.is_absolute():
                    warnings.append(
                        _finding(
                            "external_input_path",
                            f"inputs.{key}",
                            f"Input {key!r} uses an absolute path and may not be "
                            "portable to another machine.",
                        )
                    )
                else:
                    input_path = Path(project_root).expanduser() / input_path
                try:
                    resolved_input = input_path.resolve(strict=True)
                except FileNotFoundError:
                    blockers.append(
                        _finding(
                            "required_input_unavailable",
                            f"inputs.{key}",
                            f"Required input file for {key!r} does not exist: "
                            f"{input_path}",
                        )
                    )
                    continue
                except (OSError, RuntimeError) as exc:
                    blockers.append(
                        _finding(
                            "required_input_unavailable",
                            f"inputs.{key}",
                            f"Required input file for {key!r} cannot be resolved: "
                            f"{exc}",
                        )
                    )
                    continue
                if not Path(value).expanduser().is_absolute():
                    try:
                        resolved_input.relative_to(
                            Path(project_root).expanduser().resolve()
                        )
                    except ValueError:
                        blockers.append(
                            _finding(
                                "required_input_outside_project",
                                f"inputs.{key}",
                                f"Relative input path for {key!r} resolves outside "
                                "the project root.",
                            )
                        )
                        continue
                if not resolved_input.is_file():
                    blockers.append(
                        _finding(
                            "required_input_not_file",
                            f"inputs.{key}",
                            f"Required input for {key!r} is not a file: "
                            f"{resolved_input}",
                        )
                    )

    if normalized is not None:
        configured_agents = normalized.config.get("agents")
        if required_agent_scripts is not None:
            if isinstance(required_agent_scripts, str):
                blockers.append(
                    _finding(
                        "invalid_agent_requirements",
                        "agents",
                        "required_agent_scripts must be an iterable of agent keys, "
                        "not one string.",
                    )
                )
            else:
                try:
                    required_agent_keys = list(dict.fromkeys(required_agent_scripts))
                except TypeError:
                    blockers.append(
                        _finding(
                            "invalid_agent_requirements",
                            "agents",
                            "required_agent_scripts must be an iterable of agent keys.",
                        )
                    )
                    required_agent_keys = []
                for key in required_agent_keys:
                    if not isinstance(key, str) or key not in AGENT_SCRIPT_KEYS:
                        blockers.append(
                            _finding(
                                "invalid_agent_key",
                                "agents",
                                f"Required agent script key is invalid: {key!r}.",
                            )
                        )
                    elif not isinstance(configured_agents, dict) or key not in configured_agents:
                        blockers.append(
                            _finding(
                                "required_agent_script_missing",
                                f"agents.{key}",
                                f"Required agent script {key!r} is not configured.",
                            )
                        )
        if isinstance(configured_agents, dict):
            root = Path(project_root).expanduser().resolve()
            for name, value in configured_agents.items():
                if name not in AGENT_SCRIPT_KEYS or not isinstance(value, str):
                    continue
                agent_path = Path(value).expanduser()
                if agent_path.is_absolute() or ".." in agent_path.parts:
                    continue
                agent_path = (root / agent_path).resolve()
                try:
                    agent_path.relative_to(root)
                except ValueError:
                    blockers.append(
                        _finding(
                            "configured_agent_outside_project",
                            f"agents.{name}",
                            f"Configured agent script {name!r} resolves outside "
                            "the project root.",
                        )
                    )
                    continue
                if not agent_path.is_file():
                    blockers.append(
                        _finding(
                            "configured_agent_unavailable",
                            f"agents.{name}",
                            f"Configured agent script {name!r} is not an available "
                            f"file: {agent_path}",
                        )
                    )

    simulation = (
        normalized.config.get("simulation")
        if normalized is not None
        and isinstance(normalized.config.get("simulation"), dict)
        else {}
    )
    sumo_executable = simulation.get("sumo_executable")
    if isinstance(sumo_executable, str) and sumo_executable.strip():
        executable_path = Path(sumo_executable).expanduser()
        if executable_path.is_absolute():
            warnings.append(
                _finding(
                    "machine_specific_sumo_path",
                    "simulation.sumo_executable",
                    "The configured SUMO executable is an absolute path and may "
                    "not be portable to another machine.",
                )
            )
        try:
            resolve_sumo_executable(sumo_executable, project_root)
        except FileNotFoundError as exc:
            blockers.append(
                _finding(
                    "sumo_executable_unavailable",
                    "simulation.sumo_executable",
                    str(exc),
                )
            )

    if blockers:
        status = "BLOCKED"
    elif required_path_inputs is None:
        status = "INCOMPLETE"
    else:
        status = "READY"

    return {
        "status": status,
        "ready": status == "READY",
        "corridor_id": corridor_id,
        "source_schema_version": (
            raw_version if type(raw_version) is int else None
        ),
        "normalized_schema_version": (
            SUPPORTED_SCHEMA_VERSION if normalized is not None else None
        ),
        "legacy_unversioned": legacy_unversioned,
        "blockers": blockers,
        "warnings": warnings,
    }
