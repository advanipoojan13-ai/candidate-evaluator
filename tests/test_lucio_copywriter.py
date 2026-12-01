from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from app import (
    _default_rubric_path, _evaluate_candidate_batch_for_run, _load_inputs,
    _rows_to_csv_bytes, _rows_to_xlsx_bytes,
)
from candidate_evaluator import openai_scoring
from candidate_evaluator.extractor import normalize_candidate
from candidate_evaluator.openai_scoring import _candidate_payload, _response_schema
from candidate_evaluator.roles import COPYWRITER_ROLE_KEY, get_role_profile, prepare_output_rows, role_options
from candidate_evaluator.rubric_contract import rubric_input_issue

ROLE = get_role_profile(COPYWRITER_ROLE_KEY)
RUBRIC_PATH = _default_rubric_path(ROLE.key)
RUBRIC = Path(RUBRIC_PATH).read_text(encoding="utf-8")
RESEARCH, SPECIALISTS, OWNERSHIP = list(ROLE.category_scores)[2:]


def profile():
    role = {
        "role": "Legal Writer", "company": "Example Firm", "start": "2024-01", "end": "Present",
        "description": "Wrote a policy brief.", "skills": [{"name": "Legal Writing"}],
        "location": "Excluded city", "company_description": "Excluded employer description",
    }
    return {
        "fullName": "Example Writer", "public_profile_url": "https://linkedin.com/in/example-writer",
        "public_identifier": "example-writer", "headline": "Legal Writer", "summary": "Researches policy.",
        "work_experience": [role, {**role, "description": "Interviewed lawyers."}],
        "education": [{"degree": "LLB", "field_of_study": "Law", "school": "Excluded school",
                       "start": "2023", "is_current": True}],
        "projects": [{"name": "Policy briefing", "start": "2025-02", "skills": ["Excluded project skill"]}],
        "publications": [{"title": "Policy briefing", "authors": [{"name": "Example Writer"}],
                          "publishedDate": {"year": 2025, "month": 5}, "url": "https://example.org/brief"}],
        "featured": [{"url": "https://example.org/unspecified"},
                     {"title": "Campaign copy", "excerpt": "A sample excerpt."}],
        "volunteering": [{"title": "Newsletter", "description": "Planned its editorial calendar."}],
        "skills": [{"name": "Research", "endorsement_count": 32}], "location": "Excluded city",
        "websites": ["https://example.org/portfolio"], "employer_data": {"description": "Excluded employer"},
        "is_open_to_work": True, "languages": ["Excluded language"], "connections_count": 900,
    }


def grading():
    return {
        "C1 Evidence": 1.5, "C1 Recency": 2, "C1 Duration": 1,
        "C2 Evidence": 4, "C2 Recency": 3, "C2 Duration": 3,
        RESEARCH: 8, SPECIALISTS: 6, OWNERSHIP: 4, "Law Degree": "Yes",
        "Strongest Evidence": "Experience: authored a brief",
        "Missing or Unclear Information": "", "Score Rationale": "Writing evidence is supported.",
    }


def uploaded(text):
    return SimpleNamespace(getvalue=lambda: text.encode("utf-8"))


def fake_provider(monkeypatch, responses):
    requests = []

    def create(**kwargs):
        requests.append(kwargs)
        content = json.dumps({"evaluations": [
            {"candidate_number": n, "grading": response}
            for n, response in enumerate(responses, start=1)
        ]})
        return SimpleNamespace(
            output_text=content, choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        )

    client = SimpleNamespace(
        responses=SimpleNamespace(create=create),
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
    )
    monkeypatch.setattr(openai_scoring, "OpenAI", lambda **kwargs: client)
    return requests


def test_wrapped_recruiter_upload_preserves_only_allowed_evidence():
    assert role_options()["Lucio - Copywriter"] == ROLE.key
    candidates, rubric = _load_inputs(
        uploaded(json.dumps({"items": [profile()]})), "", None, RUBRIC_PATH, ROLE.key,
    )
    assert rubric == RUBRIC
    payload = _candidate_payload(candidates[0], ROLE)
    assert set(payload) == {
        "Candidate Name", "Headline", "About", "experiences", "Education", "Projects",
        "Volunteer Experience", "Publications", "Writing Samples", "Skills",
    }
    assert payload["Education"] == ["LLB | Law | 2023 | In progress"]
    assert payload["Skills"] == ["Research"]
    assert len(payload["experiences"]) == 1
    experience = payload["experiences"][0]
    assert set(experience) == set(ROLE.experience_fields)
    assert "Interviewed lawyers." in experience["description"]
    assert experience["is_current"]
    assert payload["Projects"][0]["start_date"] == "2025-02"
    assert "technologies" not in payload["Projects"][0]
    assert payload["Volunteer Experience"][0]["description"] == "Planned its editorial calendar."
    assert payload["Publications"] == [{
        "title": "Policy briefing", "byline": "Example Writer", "published_date": "2025-05",
    }]
    assert payload["Writing Samples"] == [{"title": "Campaign copy", "excerpt": "A sample excerpt."}]
    assert "Excluded" not in json.dumps(payload)
    assert "https://" not in json.dumps(payload)
    # The source URL stays available for the output row.
    assert candidates[0]["linkedin_url"] == profile()["public_profile_url"]


def test_rubric_override_and_output_schema_are_separate():
    override = RUBRIC.replace("The method is unspecified. | 6 |", "The method is unspecified. | 5 |")
    assert override != RUBRIC
    _, chosen = _load_inputs(None, "", uploaded(override), RUBRIC_PATH, ROLE.key)
    assert chosen == override
    assert rubric_input_issue(chosen, ROLE) == ""
    schema = _response_schema(ROLE)["properties"]["grading"]
    assert set(schema["required"]) == set(grading())
    assert schema["properties"]["C1 Evidence"]["type"] == "number"
    assert schema["properties"]["C2 Evidence"]["type"] == "number"
    assert schema["properties"]["C2 Duration"]["type"] == "integer"
    assert 5 in schema["properties"][RESEARCH]["enum"]
    assert schema["properties"]["Law Degree"]["enum"] == ["Yes", "No"]


@pytest.mark.parametrize("provider", ["openai", "deepseek"])
def test_provider_batch_calculates_scores_and_exports_only_rubric_columns(monkeypatch, provider):
    first = normalize_candidate(profile(), 0, lucio_copywriter=True)
    second = normalize_candidate({"fullName": "No visible work"}, 1, lucio_copywriter=True)
    zero = {key: 0 for key in ROLE.component_score_maxima}
    weak = {**grading(), **zero, RESEARCH: 0, SPECIALISTS: 0, OWNERSHIP: 0, "Law Degree": "No",
            "Strongest Evidence": "", "Score Rationale": "No qualifying evidence."}
    requests = fake_provider(monkeypatch, [weak, grading()])
    result = _evaluate_candidate_batch_for_run("fake", "test", RUBRIC, [second, first], ROLE, provider)
    assert [item["state"] for item in result["results"]] == ["completed", "completed"]
    assert len(requests) == 1
    rows = [result["results"][1]["row"], result["results"][0]["row"]]
    assert rows[0][ROLE.total_column] == 32.5
    assert rows[0]["Long-Form Writing score (/10)"] == 4.5
    assert rows[0]["Short-Form Writing score (/10)"] == 10
    assert rows[0]["Current Company"] == "Example Firm"
    assert rows[1][ROLE.total_column] == 0
    visible = prepare_output_rows(list(reversed(rows)), ROLE)
    assert [row[ROLE.total_column] for row in visible] == [32.5, 0]
    assert list(visible[0]) == ROLE.output_columns
    assert not (set(ROLE.component_score_maxima) & visible[0].keys())
    for frame in (
        pd.read_csv(io.BytesIO(_rows_to_csv_bytes(visible, ROLE.output_columns))),
        pd.read_excel(io.BytesIO(_rows_to_xlsx_bytes(visible, ROLE.output_columns))),
    ):
        assert list(frame.columns) == ROLE.output_columns
        assert frame[ROLE.total_column].tolist() == [32.5, 0]


@pytest.mark.parametrize("field,value", [
    ("C1 Evidence", -1), ("C2 Evidence", 4.5), ("C2 Duration", 1.5),
    (RESEARCH, 9), (SPECIALISTS, 2.5), (OWNERSHIP, -1), ("Law Degree", "Maybe"),
    ("C2 Recency", None),
])
def test_invalid_score_fails_only_its_candidate_and_maximum_is_38(monkeypatch, field, value):
    upper = {**grading(), **ROLE.component_score_maxima}
    invalid = {**upper, field: value}
    if value is None:
        invalid.pop(field)
    fake_provider(monkeypatch, [upper, invalid])
    candidate = normalize_candidate({"fullName": "Former Writer", "experience": [
        {"title": "Writer", "companyName": "Past Company", "start": "2022", "end": "2024"},
    ]}, 0, lucio_copywriter=True)
    result = _evaluate_candidate_batch_for_run("fake", "test", RUBRIC, [candidate, candidate], ROLE)
    valid_row, invalid_row = result["results"]
    assert valid_row["state"] == "completed"
    assert valid_row["row"][ROLE.total_column] == 38
    assert valid_row["row"]["Current Company"] == ""
    assert invalid_row["state"] == "failed"
    assert field in invalid_row["error"]
