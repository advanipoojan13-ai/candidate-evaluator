"""Collect Cardboard's permitted profile evidence with original field paths."""

from __future__ import annotations

from calendar import monthrange
from datetime import date
from typing import Any

from .dates import _parse_date
from .extractor import _first_raw, _normalize_experience


PROFILE_FIELDS = ("headline", "description", "about", "summary", "bio", "location", "industry")
ROLE_FIELDS = (
    "companyName", "company", "company_description", "companyDescription", "industry",
    "position", "title", "role", "job_title", "description", "location", "employmentType",
    "employment_type", "status", "workplaceType", "workplace_type",
    "startDate", "start", "started_on", "endDate", "end", "ended_on", "duration",
    "isCurrent", "is_current", "current", "skills",
)
PROJECT_FIELDS = (
    "name", "title", "projectName", "description", "summary", "skills", "technologies",
    "techStack", "startDate", "start", "started_on", "endDate", "end", "ended_on", "duration",
)
# For provider objects, preserve descriptive values while dropping URLs, IDs,
# endorsement counts, logos and other nested platform metadata.
DESCRIPTIVE_KEYS = {
    "name", "title", "text", "description", "industry", "linkedinText", "parsed",
    "city", "state", "country", "countryFull", "year", "month", "day",
}


def _source_values(value: Any, path: str) -> dict[str, Any]:
    if isinstance(value, dict):
        return {
            key: leaf
            for name, item in value.items() if name in DESCRIPTIVE_KEYS
            for key, leaf in _source_values(item, f"{path}.{name}").items()
        }
    if isinstance(value, list):
        return {
            key: leaf
            for index, item in enumerate(value)
            for key, leaf in _source_values(item, f"{path}[{index}]").items()
        }
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip()):
        return {path: value}
    return {}


def _select_fields(record: dict[str, Any], fields: tuple[str, ...], path: str) -> dict[str, Any]:
    return {
        key: leaf
        for field in fields
        for key, leaf in _source_values(record.get(field), f"{path}.{field}").items()
    }


def extract_cardboard_evidence(profile: dict[str, Any], *, unipile: bool) -> dict[str, Any]:
    containers = [("$", profile)]
    specifics = profile.get("specifics")
    if isinstance(specifics, dict):
        containers.append(("$.specifics", specifics))
        linkedin = specifics.get("linkedin")
        if isinstance(linkedin, dict):
            containers.append(("$.specifics.linkedin", linkedin))

    profile_sources: dict[str, Any] = {}
    experiences: list[dict[str, Any]] = []
    projects: list[dict[str, Any]] = []
    for path, record in containers:
        profile_sources.update(_select_fields(record, PROFILE_FIELDS, path))
        for field in ("experience", "experiences", "work_experience", "positions", "current_positions", "currentPositions", "currentPosition"):
            records = record.get(field)
            if isinstance(records, dict):
                entries = [(f"{path}.{field}", records)]
            elif isinstance(records, list):
                entries = [(f"{path}.{field}[{i}]", item) for i, item in enumerate(records) if isinstance(item, dict)]
            else:
                continue
            for source, item in entries:
                sources = _select_fields(item, ROLE_FIELDS, source)
                if not sources:
                    continue
                current_position = field in {"current_positions", "currentPositions", "currentPosition"}
                normalized = _normalize_experience(item, len(experiences), unipile=unipile, current_position=current_position)
                role = {
                    key: normalized[key]
                    for key in ("company_name", "position_or_title", "start_date", "end_date", "is_current")
                }
                if _first_raw(item, "isCurrent", "is_current", "current") is False and not current_position:
                    role["is_current"] = False
                role["date_conflict"] = bool(role["is_current"] and _date_bounds(role["end_date"]))
                role["sources"] = sources
                experiences.append(role)

        existing_projects = record.get("projects")
        if isinstance(existing_projects, list):
            for index, item in enumerate(existing_projects):
                source = f"{path}.projects[{index}]"
                sources = _select_fields(item, PROJECT_FIELDS, source) if isinstance(item, dict) else _source_values(item, source)
                if sources:
                    projects.append(sources)

    return {"profile": profile_sources, "experiences": _merge_roles(experiences), "projects": projects}


def _role_identity(role: dict[str, Any]) -> tuple[str, str]:
    return role["company_name"].casefold(), role["position_or_title"].casefold()


def _known_date(value: str) -> str:
    if value.casefold() in {"present", "current"}:
        return "present"
    try:
        parsed = _parse_date(value)
    except ValueError:
        return value.casefold()
    if parsed is None:
        return ""
    if parsed.day is not None:
        return f"{parsed.month_text}-{parsed.day:02d}"
    return parsed.month_text or str(parsed.year)


def _date_bounds(value: str) -> tuple[date, date] | None:
    try:
        parsed = _parse_date(value)
    except ValueError:
        return None
    if parsed is None:
        return None
    if parsed.month is None:
        return date(parsed.year, 1, 1), date(parsed.year, 12, 31)
    if parsed.day is not None:
        day = date(parsed.year, parsed.month, parsed.day)
        return day, day
    return date(parsed.year, parsed.month, 1), date(parsed.year, parsed.month, monthrange(parsed.year, parsed.month)[1])


def _dates_compatible(left: str, right: str) -> bool:
    return not left or not right or _known_date(left) == _known_date(right)


def _compatible_roles(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return (
        all(_role_identity(left))
        and _role_identity(left) == _role_identity(right)
        and _dates_compatible(left["start_date"], right["start_date"])
        and _dates_compatible(left["end_date"], right["end_date"])
        and not (left["is_current"] and _date_bounds(right["end_date"]))
        and not (right["is_current"] and _date_bounds(left["end_date"]))
    )


def _merge_roles(roles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # Reconcile fully dated records first so an undated current-position stub
    # cannot erase or combine two separate tenures with the same title.
    ordered = sorted(roles, key=lambda role: sum(bool(role[key]) for key in ("start_date", "end_date")), reverse=True)
    merged: list[dict[str, Any]] = []
    for role in ordered:
        matches = [other for other in merged if _compatible_roles(role, other)]
        if len(matches) == 1:
            existing = matches[0]
            existing["start_date"] = existing["start_date"] or role["start_date"]
            existing["end_date"] = existing["end_date"] or role["end_date"]
            existing["is_current"] |= role["is_current"]
            existing["date_conflict"] |= role["date_conflict"]
            existing["sources"].update(role["sources"])
        else:
            if len(matches) > 1:
                role["date_conflict"] = True
            merged.append(role)

    for index, role in enumerate(merged):
        start = _date_bounds(role["start_date"])
        end = _date_bounds(role["end_date"])
        if start and end and start[0] > end[1]:
            role["date_conflict"] = True
        for other in merged[index + 1:]:
            if not all(_role_identity(role)) or _role_identity(role) != _role_identity(other):
                continue
            other_start = _date_bounds(other["start_date"])
            other_end = _date_bounds(other["end_date"])
            separate = (end and other_start and end[1] < other_start[0]) or (
                other_end and start and other_end[1] < start[0]
            )
            if not separate:
                role["date_conflict"] = other["date_conflict"] = True
    return merged


def evidence_sources(evidence: dict[str, Any]) -> dict[str, Any]:
    return {
        **evidence.get("profile", {}),
        **{path: value for role in evidence.get("experiences", []) for path, value in role["sources"].items()},
        **{path: value for project in evidence.get("projects", []) for path, value in project.items()},
    }


def current_company_and_title(candidate: dict[str, Any]) -> tuple[str, str]:
    roles = candidate["cardboard_evidence"]["experiences"]
    current = [role for role in roles if role["is_current"] and not _date_bounds(role["end_date"])]
    choices = current or [role for role in roles if _date_bounds(role["end_date"])]
    date_key = "start_date" if current else "end_date"
    dated = [(role, _date_bounds(role[date_key])) for role in choices]
    latest_earliest = max((bounds[0] for _, bounds in dated if bounds), default=date.min)
    finalists = [
        role for role, bounds in dated
        if (bounds and bounds[1] >= latest_earliest) or (not bounds and current)
    ]
    companies = " | ".join(dict.fromkeys(role["company_name"] for role in finalists if role["company_name"]))
    titles = " | ".join(dict.fromkeys(role["position_or_title"] for role in finalists if role["position_or_title"]))
    return companies, titles
