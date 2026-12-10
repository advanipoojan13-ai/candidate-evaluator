from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import _default_rubric_path, _load_inputs
from candidate_evaluator.openai_scoring import _candidate_payload, _response_schema
from candidate_evaluator.roles import CARDBOARD_BACKEND_ROLE_KEY, get_role_profile, prepare_output_rows, role_options
from candidate_evaluator.rubric_contract import rubric_input_issue
from candidate_evaluator.validation import apply_calculated_fields, coerce_fixed_row, validate_output_row


ROLE = get_role_profile(CARDBOARD_BACKEND_ROLE_KEY)


def test_builtin_role_loads_upload_and_filters_evidence():
    assert role_options()[ROLE.label] == ROLE.key
    path = _default_rubric_path(ROLE.key)
    rubric = Path(path).read_text(encoding="utf-8")
    replacement = rubric.replace("A generic title does not prove any capability.", "A generic title earns no evidence.")
    assert rubric_input_issue(replacement, ROLE) == ""
    assert rubric_input_issue(rubric.replace("x1.4 | 14", "x1.5 | 15"), ROLE)

    experience = {
        "companyName": "Hidden Company", "title": "Backend Engineer",
        "description": "Maintained FFmpeg workers.", "startDate": "2022", "endDate": "2024",
        "skills": ["FFmpeg"], "technologies": ["Node.js"], "employmentType": "Hidden Employment Type",
    }
    profile = {
        "fullName": "Hidden Name", "publicIdentifier": "hidden-id", "headline": "Engineer",
        "about": "Builds media pipelines.", "skills": ["Global Skill"],
        "experience": [experience, {**experience, "skills": ["Kafka"]}],
        "projects": [{"name": "Exporter", "description": "Released a video exporter.",
                      "technologies": ["Mux"], "startDate": "2024-02", "endDate": "2025-01"}],
    }
    candidates, loaded = _load_inputs(
        SimpleNamespace(getvalue=lambda: json.dumps([profile]).encode()), "",
        SimpleNamespace(getvalue=lambda: replacement.encode()), path, ROLE.key,
    )
    assert loaded == replacement
    payload = _candidate_payload(candidates[0], ROLE)
    assert set(payload) == {"Headline", "About", "experiences", "Projects"}
    assert not any(word in str(payload) for word in ("Hidden", "hidden-id", "Global Skill"))
    assert len(payload["experiences"]) == 1
    assert payload["experiences"][0]["experience_skills"] == ["FFmpeg", "Node.js", "Kafka"]
    assert payload["experiences"][0]["calculated_dates"]["duration_months"] == 20
    assert payload["Projects"][0]["calculated_dates"]["duration_months"] == 11


def test_schema_scores_and_export_order():
    schema = _response_schema(ROLE)["properties"]["grading"]
    assert len(ROLE.component_score_maxima) == 12
    assert set(schema["required"]) == set(ROLE.model_grading_columns)
    assert not set(ROLE.output_columns).intersection(ROLE.component_score_maxima)
    assert ROLE.total_column not in schema["properties"]
    grades = {
        **ROLE.component_score_maxima,
        "Media Processing Unverified": "No", "TypeScript Unverified": "No", "Date-Quality Warning": "No",
        "Strongest Evidence": "Media pipelines", "Missing or Unclear Information": "None stated",
        "Score Rationale": "Explicit evidence of all four capabilities.",
    }
    raw = {**grades, "Candidate": "Example", "Profile URL": "", "Rank Number": ""}
    candidate = {"experiences": [{"start_date": "2025", "end_date": "2020", "company_name": "Former Co"}]}
    row = coerce_fixed_row(apply_calculated_fields(raw, candidate, ROLE), ROLE)
    assert validate_output_row(row, ROLE) == []
    assert row[ROLE.total_column] == 56
    assert row["Date-Quality Warning"] == "Yes"
    assert row["Current Company"] == ""
    second = {**row, "Candidate": "A Second Example", next(iter(ROLE.category_scores)): 19}
    assert prepare_output_rows([second, row], ROLE)[0]["Candidate"] == "Example"

    column = next(iter(ROLE.component_score_maxima))
    for invalid in (None, "4", 4.0, True, -1, 5):
        with pytest.raises(ValueError, match="explicit JSON integer"):
            apply_calculated_fields({**raw, column: invalid}, {}, ROLE)


def test_batch_rejects_incomplete_components_and_keeps_valid_candidate(monkeypatch):
    from app import _evaluate_candidate_batch_for_run
    from candidate_evaluator import openai_scoring
    from candidate_evaluator.extractor import normalize_candidate

    candidate = normalize_candidate({
        "fullName": "Example", "publicIdentifier": "example",
        "headline": "Backend engineer", "about": "Maintained FFmpeg workers.",
    }, 0, cardboard_backend=True)
    grades = {
        **dict.fromkeys(ROLE.component_score_maxima, 0),
        "Media Processing Unverified": "No", "TypeScript Unverified": "Yes", "Date-Quality Warning": "No",
        "Strongest Evidence": "About: maintained FFmpeg workers",
        "Missing or Unclear Information": "Dates and backend language were not stated.",
        "Score Rationale": "Media processing is stated. The other capabilities are unclear.",
    }
    component = next(iter(ROLE.component_score_maxima))
    grades[component] = 2
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({
        "evaluations": [
            {"candidate_number": 1, "grading": grades},
            {"candidate_number": 2, "grading": {key: value for key, value in grades.items() if key != component}},
        ],
    })))])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kwargs: response)))
    monkeypatch.setattr(openai_scoring, "OpenAI", lambda **kwargs: client)
    rubric = Path(_default_rubric_path(ROLE.key)).read_text(encoding="utf-8")
    results = _evaluate_candidate_batch_for_run("fake", "test", rubric, [candidate, candidate], ROLE)["results"]
    assert results[0]["state"] == "completed"
    assert results[0]["row"][ROLE.total_column] == 4
    assert results[1]["state"] == "failed"
    assert "explicit JSON integer" in results[1]["error"]
