from __future__ import annotations

import csv
import json
import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from openpyxl import load_workbook

import app
from candidate_evaluator import openai_scoring, progress
from candidate_evaluator.cardboard import AUDIT_COLUMN, CARDBOARD_ROLE_KEY, CARDBOARD_ROLE_LABEL, CARDBOARD_RUBRIC
from candidate_evaluator.cardboard_evidence import current_company_and_title, evidence_sources
from candidate_evaluator.extractor import normalize_candidate
from candidate_evaluator.roles import get_role_profile, role_options
from candidate_evaluator.rubric_contract import rubric_input_issue
from candidate_evaluator.validation import apply_calculated_fields, coerce_fixed_row, validate_output_row


@pytest.fixture
def role():
    return get_role_profile(CARDBOARD_ROLE_KEY)


@pytest.fixture
def rubric():
    return CARDBOARD_RUBRIC.read_text(encoding="utf-8")


def candidate(**fields):
    return normalize_candidate(
        {"public_identifier": "sample", "name": "Sample Candidate", **fields},
        0,
        preserve_cardboard_evidence=True,
    )


def grading(role, score=0, citations=()):
    output = {column: "" for column in role.model_grading_columns}
    output[AUDIT_COLUMN] = {}
    for index, (criterion, column) in enumerate(zip(role.criterion_ids, role.category_scores)):
        value = score if index == 0 else 0
        output[column] = value
        output[AUDIT_COLUMN][criterion] = {
            "evidence_state": "Supported" if value else "No qualifying evidence",
            "role_or_project": "Paid Marketer" if value else "",
            "anchor_matched": "Personally managed Google campaigns" if value else "",
            "reason": "Direct execution" if value else "No qualifying evidence supplied",
            "sources": list(citations) if value else [],
        }
    output["Missing or Unclear Information"] = "The profile has no qualifying evidence for the remaining criteria."
    output["Score Rationale"] = "The available evidence establishes the listed campaign activity."
    return output


def modified_rubric(rubric):
    rubric = rubric.replace("0, 1, 3, 5, 8 | 8 | Google", "0, 1, 3, 5, 10 | 10 | Google", 1)
    rubric = re.sub(r"(?m)^(\| 8 \|[^\n]*)$", lambda m: m[0].replace("| 8 |", "| 10 |", 1), rubric, count=1)
    return rubric.replace("**50**", "**52**").replace("**50 points**", "**52 points**").replace("(/50)", "(/52)").replace(
        "Google Ads depth score (/8)", "Google Ads depth score (/10)"
    ).replace("Google Ads depth — 8", "Google Ads depth — 10")


def test_role_is_named_and_bundled_with_seven_discrete_scores(role, rubric):
    assert role_options()[CARDBOARD_ROLE_LABEL] == CARDBOARD_ROLE_KEY
    assert app._default_rubric_path(CARDBOARD_ROLE_KEY) == str(CARDBOARD_RUBRIC)
    assert role.total_max == 50 and role.total_column == "Final Score (/50)"
    assert list(role.category_scores.values()) == [8, 8, 9, 4, 8, 7, 6]
    assert list(role.allowed_scores.values()) == [
        {0, 1, 3, 5, 8}, {0, 1, 3, 5, 8}, {0, 1, 3, 6, 9}, {0, 1, 2, 3, 4},
        {0, 1, 3, 5, 8}, {0, 1, 3, 5, 7}, {0, 1, 2, 4, 6},
    ]
    assert not role.outcome_bands and not role.ranked and role.rationale_max_words == 50
    assert len(role.output_columns) == 19
    assert rubric_input_issue(rubric, role) == ""


def test_writing_edits_and_new_score_tiers_do_not_require_python_changes(role, rubric):
    wording = rubric + "\nUse the same definitions for relevant live client projects.\n"
    assert get_role_profile(CARDBOARD_ROLE_KEY, rubric_text=wording) == role
    revised = get_role_profile(CARDBOARD_ROLE_KEY, rubric_text=modified_rubric(rubric))
    schema = openai_scoring._response_schema(revised)["properties"]["grading"]["properties"]
    assert revised.total_column == "Final Score (/52)"
    assert schema["Google Ads depth score (/10)"]["enum"] == [0, 1, 3, 5, 10]
    assert rubric_input_issue(modified_rubric(rubric), role)


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("Criteria and weights", "Other table", "missing its Criteria and weights"),
        ("0, 1, 3, 5, 8 | 8 | Google", "1, 3, 5, 8 | 8 | Google", "including 0"),
        ("0, 1, 3, 5, 8 | 8 | Google", "0, 1, 3, 3, 8 | 8 | Google", "unique integer scores"),
        ("0, 1, 3, 5, 8 | 8 | Google", "0, 1, 3, 4, 8 | 8 | Google", "scoring rows must match"),
        ("**50** |", "**90** |", "sum of the criterion maxima"),
        ("| C2 | Meta Ads depth", "| C1 | Meta Ads depth", "IDs must be unique"),
        ("| C2 | Meta Ads depth", "| C2 | Google Ads depth", "labels must be unique"),
    ],
)
def test_bad_rubric_fails_before_evaluation(rubric, old, new, message):
    assert old in rubric
    with pytest.raises(ValueError, match=message):
        get_role_profile(CARDBOARD_ROLE_KEY, rubric_text=rubric.replace(old, new, 1))


def test_all_relevant_fields_keep_original_paths_and_noise_is_removed(role):
    work = [
        {
            "company": f"Company {i}", "role": "Marketer", "description": f"Work {i}\n  exact bullet",
            "start": {"year": 2018 + i}, "end": {"year": 2019 + i},
            "skills": [{"name": "Paid Media", "endorsement_count": 500}],
            "logo": "NOISE_LOGO",
        }
        for i in range(7)
    ]
    work[6]["company_description"] = "Develops a consumer app serving US customers."
    work[6]["industry"] = "Consumer Software"
    work[6]["location"] = "Bengaluru"
    work[6]["location_id"] = "NOISE_ID"
    record = candidate(
        headline="Performance Marketer", summary="Managed campaigns\n  in US.",
        location={"text": "Bengaluru"},
        work_experience=work,
        projects=[{"name": "Video launch", "description": "Made 3 paid ads", "start": {"year": 2025, "month": 10}, "skills": ["Premiere"]}],
        skills=["NOISE_GLOBAL_SKILL"], topSkills=["NOISE_TOP_SKILL"],
        education=[{"schoolName": "NOISE_EDUCATION"}], certifications=[{"name": "NOISE_CERTIFICATION"}],
        followers_count=5000, recommendations=["NOISE_RECOMMENDATION"], profile_picture_url="NOISE_PHOTO",
    )
    payload = openai_scoring._candidate_payload(record, role)
    sources = evidence_sources(payload)
    assert len(payload["experiences"]) == 7
    assert sources["$.work_experience[6].description"] == "Work 6\n  exact bullet"
    assert sources["$.work_experience[6].company_description"].endswith("US customers.")
    assert sources["$.work_experience[6].industry"] == "Consumer Software"
    assert sources["$.work_experience[6].skills[0].name"] == "Paid Media"
    assert sources["$.projects[0].start.month"] == 10
    assert sources["$.projects[0].skills[0]"] == "Premiere"
    assert sources["$.summary"] == "Managed campaigns\n  in US."
    assert sources["$.location.text"] == "Bengaluru"
    assert "NOISE_" not in json.dumps(payload)
    assert all("endorsement_count" not in path for path in sources)


def test_duplicate_experience_preserves_sources_and_promotions(role):
    record = candidate(
        work_experience=[
            {"company": "Example", "role": "Manager", "start": {"year": 2024, "month": 3}, "description": "Managed Google"},
            {"company": "Example", "role": "Analyst", "start": "Jan 2020", "end": "Feb 2024", "description": "Ran reports"},
        ],
        current_positions=[{"company": "Example", "role": "Manager", "description": "Managed Meta"}],
        specifics={"linkedin": {"experience": [
            {"company": "Example", "role": "Manager", "start": "Mar 2024", "end": "Present", "skills": ["Meta Ads"]},
        ]}},
    )
    payload = openai_scoring._candidate_payload(record, role)
    assert len(payload["experiences"]) == 2
    manager = next(row for row in payload["experiences"] if row["position_or_title"] == "Manager")
    assert set(manager["sources"].values()) >= {"Managed Google", "Managed Meta", "Meta Ads"}
    assert current_company_and_title(record) == ("Example", "Manager")


def test_conflicting_dates_preserve_both_versions_and_mark_uncertainty(role):
    record = candidate(
        experience=[
            {"company": "Example", "title": "Marketer", "start": "2021", "end": "2024", "description": "First version"},
            {"company": "Example", "title": "Marketer", "start": "2021", "end": "2025", "description": "Second version"},
        ]
    )
    experiences = openai_scoring._candidate_payload(record, role)["experiences"]
    assert len(experiences) == 2
    assert all(entry["date_conflict"] for entry in experiences)
    assert {entry["end_date"] for entry in experiences} == {"2024", "2025"}


@pytest.mark.parametrize(
    ("roles", "expected"),
    [
        ([("Older", "Marketer", "2020", "Present"), ("Recent", "Lead", "2024-06", "Present")], ("Recent", "Lead")),
        ([("A", "Marketer", "2024", "Present"), ("B", "Lead", "2024-06", "Present")], ("A | B", "Marketer | Lead")),
        ([("Old", "Marketer", "2019", "2020"), ("Most recent", "Lead", "2021", "2023")], ("Most recent", "Lead")),
        ([("Indeterminate", "Marketer", "", "")], ("", "")),
        ([], ("", "")),
    ],
)
def test_company_and_title_use_dates_and_handle_ties(roles, expected):
    record = candidate(experience=[{"company": c, "title": t, "start": s, "end": e} for c, t, s, e in roles])
    assert current_company_and_title(record) == expected


@pytest.mark.parametrize("invalid", [None, "", "Unknown", "0", True, 0.0, 2, -1, 9])
def test_invalid_score_is_never_converted_to_zero(role, invalid):
    row = grading(role)
    row[next(iter(role.category_scores))] = invalid
    with pytest.raises(ValueError, match="JSON integer"):
        apply_calculated_fields(row, candidate(), role)


def test_missing_score_and_incomplete_audit_are_errors(role):
    row = grading(role)
    del row[next(iter(role.category_scores))]
    with pytest.raises(ValueError, match="JSON integer"):
        apply_calculated_fields(row, candidate(), role)
    row = grading(role)
    del row[AUDIT_COLUMN]["C7"]
    with pytest.raises(ValueError, match="every criterion"):
        apply_calculated_fields(row, candidate(), role)


def test_sparse_profile_has_valid_explicit_zero_but_unavailable_profile_is_skipped(role):
    sparse = candidate(skills=["Google Ads"])
    assert app._candidate_input_issue_for_role(sparse, role) == ""
    final = apply_calculated_fields(grading(role), sparse, role)
    assert final[role.total_column] == 0
    assert validate_output_row(coerce_fixed_row(final, role), role) == []
    assert "partial" in app._candidate_input_issue_for_role(candidate(visibility="partial"), role)
    assert "projects" in app._candidate_input_issue_for_role(candidate(throttled_sections=["linkedin_projects"]), role)
    missing_identity = normalize_candidate({"name": "No URL"}, 0, preserve_cardboard_evidence=True)
    assert "URL is empty" in app._candidate_input_issue_for_role(missing_identity, role)


@pytest.mark.parametrize(
    ("citations", "message"),
    [
        ([], "requires an anchor and original quote"),
        ([{"source_path": "$.headline", "quote": "Managed Meta"}], "does not match"),
        ([{"source_path": "$.skills[0]", "quote": "Google Ads"}], "does not match"),
        ([{"source_path": "$.headline", "quote": "Oversaw Google Ads"}], "does not match"),
        ([{"source_path": [], "quote": "Google Ads"}], "does not match"),
    ],
)
def test_positive_evidence_must_match_a_permitted_original_field(role, citations, message):
    record = candidate(headline="Managed  Google Ads", summary="Managed Meta", skills=["Google Ads"])
    with pytest.raises(ValueError, match=message):
        apply_calculated_fields(grading(role, score=3, citations=citations), record, role)


def test_score_total_and_sources_are_separate_from_raw_text(role):
    proof = [{"source_path": "$.headline", "quote": "Managed  Google Ads"}]
    row = grading(role, score=3, citations=proof)
    row[role.total_column] = 50
    record = candidate(headline="Managed  Google Ads")
    final = coerce_fixed_row(apply_calculated_fields(row, record, role), role)
    assert validate_output_row(final, role) == []
    assert final[role.total_column] == 3
    assert final["Strongest Evidence"] == "$.headline — Managed  Google Ads"
    assert final[AUDIT_COLUMN]["C1"]["sources"] == proof
    assert AUDIT_COLUMN not in role.output_columns
    row["Score Rationale"] = " ".join(["word"] * 51)
    final = apply_calculated_fields(row, record, role)
    assert any("50 words" in error for error in validate_output_row(final, role))


def test_audit_states_and_gap_notes_are_checked(role):
    proof = [{"source_path": "$.headline", "quote": "Google Ads"}]
    record = candidate(headline="Google Ads")
    row = grading(role, score=1, citations=proof)
    row[AUDIT_COLUMN]["C1"]["evidence_state"] = "Mention only"
    assert apply_calculated_fields(row, record, role)[role.total_column] == 1
    row["Missing or Unclear Information"] = ""
    with pytest.raises(ValueError, match="explain zero scores"):
        apply_calculated_fields(row, record, role)
    row["Missing or Unclear Information"] = "No other evidence."
    row[AUDIT_COLUMN]["C1"]["evidence_state"] = "No qualifying evidence"
    with pytest.raises(ValueError, match="does not match"):
        apply_calculated_fields(row, record, role)



@pytest.mark.parametrize("score", [0, 2, 3])
def test_mention_only_uses_the_criteria_lowest_positive_rubric_score(rubric, score):
    edited = rubric.replace("0, 1, 3, 5, 8 | 8 | Google", "0, 2, 3, 5, 8 | 8 | Google", 1)
    edited = edited.replace("| 1 | Google Ads", "| 2 | Google Ads", 1)
    role = get_role_profile(CARDBOARD_ROLE_KEY, rubric_text=edited)
    record = candidate(headline="Google Ads Specialist")
    proof = [{"source_path": "$.headline", "quote": "Google Ads Specialist"}]
    row = grading(role, score=score, citations=proof)
    row[AUDIT_COLUMN]["C1"]["evidence_state"] = "Mention only"

    if score == 2:
        assert apply_calculated_fields(row, record, role)[role.total_column] == 2
    else:
        with pytest.raises(ValueError, match="audit state does not match|requires the lowest positive rubric score"):
            apply_calculated_fields(row, record, role)


def test_quote_formatting_is_normalized_and_original_excerpt_is_saved(role):
    original = 'Managed  “Google Ads” —\n  Search campaigns.'
    proof = [{"source_path": "$.headline", "quote": 'Managed "Google Ads" - Search campaigns.'}]
    row = grading(role, score=3, citations=proof)
    final = apply_calculated_fields(row, candidate(headline=original), role)
    assert final[AUDIT_COLUMN]["C1"]["sources"] == [{"source_path": "$.headline", "quote": original}]
    assert final["Strongest Evidence"] == f"$.headline — {original}"
    assert row[AUDIT_COLUMN]["C1"]["sources"] == proof


def test_strongest_evidence_is_built_from_unique_validated_audit_quotes(role):
    excerpts = ["Ran Google Ads", "Optimized bids", "Managed budgets", "Reported CPA"]
    original = " / ".join(excerpts)
    proof = [{"source_path": "$.headline", "quote": excerpt} for excerpt in excerpts]
    row = grading(role, score=3, citations=[proof[0], *proof])
    row["Strongest Evidence"] = [{"source_path": "$.headline", "quote": "Invented claim"}] * 4
    row[AUDIT_COLUMN]["C2"]["sources"] = [proof[3]]
    final = apply_calculated_fields(row, candidate(headline=original), role)
    assert final["Strongest Evidence"].splitlines() == [f"$.headline — {excerpt}" for excerpt in excerpts[:3]]


@pytest.mark.parametrize("provider", ["openai", "deepseek"])
def test_mocked_provider_batch_validates_each_cardboard_candidate(monkeypatch, role, rubric, provider):
    records = [candidate(headline="Managed Google Ads"), candidate(public_identifier="bad", headline="Google Ads")]
    good = grading(role, score=3, citations=[{"source_path": "$.headline", "quote": "Managed Google Ads"}])
    bad = grading(role)
    bad[next(iter(role.category_scores))] = "Unknown"
    body = json.dumps({"evaluations": [
        {"candidate_number": 1, "grading": good}, {"candidate_number": 2, "grading": bad},
    ]})
    response = SimpleNamespace(
        output_text=body, choices=[SimpleNamespace(message=SimpleNamespace(content=body), finish_reason="stop")]
    )
    client = Mock()
    monkeypatch.setattr(openai_scoring, "OpenAI", Mock(return_value=client))
    create = client.responses.create if provider == "deepseek" else client.chat.completions.create
    create.return_value = response
    receipt = app._evaluate_candidate_batch_for_run("fake-key", "mock-model", rubric, records, role, provider)
    assert [item["state"] for item in receipt["results"]] == ["completed", "failed"]
    assert receipt["results"][0]["row"][role.total_column] == 3
    assert "JSON integer" in receipt["results"][1]["error"]
    create.assert_called_once()
    kwargs = create.call_args.kwargs
    if provider == "deepseek":
        request, schema = kwargs["input"], kwargs["text"]["format"]["schema"]
    else:
        request, schema = kwargs["messages"][1]["content"], kwargs["response_format"]["json_schema"]["schema"]
    assert json.loads(request)["candidates"][0]["candidate"]["profile"]["$.headline"] == "Managed Google Ads"
    fields = schema["properties"]["evaluations"]["items"]["properties"]["grading"]["properties"]
    assert fields["Google Ads depth score (/8)"]["enum"] == [0, 1, 3, 5, 8]
    assert not {role.total_column, "Current Company", "Strongest Evidence"} & fields.keys()


def test_saved_run_restores_uploaded_contract_and_exports_csv_and_xlsx(monkeypatch, tmp_path, rubric):
    monkeypatch.setattr(progress, "RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setattr(progress, "OUTPUTS_DIR", str(tmp_path / "outputs"))
    edited = modified_rubric(rubric)
    record = candidate()
    progress.init_run("test-run", [record], edited, "mock-model", CARDBOARD_ROLE_KEY)
    restored = progress.role_for_run("test-run")
    assert restored.total_max == 52 and get_role_profile(CARDBOARD_ROLE_KEY).total_max == 50
    assert CARDBOARD_ROLE_LABEL in next(iter(progress.run_select_options()))
    assert app._run_matches_role_config("test-run", CARDBOARD_ROLE_KEY, None, "openai", "mock-model", "none", rubric_text=edited)
    assert not app._run_matches_role_config("test-run", CARDBOARD_ROLE_KEY, None, "openai", "mock-model", "none", rubric_text=rubric)
    row = apply_calculated_fields(grading(restored), progress.load_candidates("test-run")[0], restored)
    csv_path, xlsx_path = progress.save_exports("test-run", [row])
    with csv_path.open(encoding="utf-8", newline="") as stream:
        result = list(csv.DictReader(stream))[0]
    assert list(result) == restored.output_columns
    assert result[restored.total_column] == "0"
    with xlsx_path.open("rb") as stream:
        data = load_workbook(stream, read_only=True)
        header, values = tuple(data.active.values)
        assert header == tuple(restored.output_columns)
        assert values[header.index(restored.total_column)] == 0
        data.close()


def test_all_maxima_yield_fifty_with_integer_scores(role):
    references = [{"source_path": "$.headline", "quote": "Managed Google Ads"}]
    row = grading(role, score=8, citations=references)
    exemplar = row[AUDIT_COLUMN]["C1"]
    for criterion, column in zip(role.criterion_ids, role.category_scores):
        row[column] = role.category_scores[column]
        row[AUDIT_COLUMN][criterion] = {**exemplar}
    row["Missing or Unclear Information"] = ""
    result = coerce_fixed_row(apply_calculated_fields(row, candidate(headline="Managed Google Ads"), role), role)
    assert result[role.total_column] == 50 and type(result[role.total_column]) is int
    assert validate_output_row(result, role) == []


def test_adding_a_criterion_updates_schema_without_python_changes(role, rubric):
    row = "| C8 | Retention experiments | 0, 2 | 2 | Relevant follow-on experience. |\n"
    extended = re.sub(r"(?m)^\|\s*\|\s*\*\*Total\*\*.*$", lambda m: row + m[0].replace("**50**", "**52**"), rubric)
    detail = "\n### C8. Retention experiments — 2\n\n| Score | Required evidence |\n|---:|---|\n| 2 | Ran a retention test. |\n| 0 | No evidence. |\n\n"
    extended = extended.replace("### 4\\.", detail + "### 4\\.")
    configured = get_role_profile(CARDBOARD_ROLE_KEY, rubric_text=extended)
    assert configured.total_max == 52 and configured.criterion_ids == (*role.criterion_ids, "C8")
    assert configured.allowed_scores["Retention experiments score (/2)"] == {0, 2}
    schema = openai_scoring._response_schema(configured)["properties"]["grading"]["properties"]
    assert "C8" in schema[AUDIT_COLUMN]["required"]


def test_streamlit_role_selection_loads_rubric_and_profile(tmp_path, monkeypatch):
    from pathlib import Path
    from streamlit.testing.v1 import AppTest

    monkeypatch.delenv("APP_PASSWORD", raising=False)
    monkeypatch.delenv("RAILWAY_ENVIRONMENT_ID", raising=False)
    monkeypatch.setattr(progress, "RUNS_DIR", str(tmp_path / "runs"))
    input_path = tmp_path / "test-recruiter.json"
    input_path.write_text(json.dumps({"items": [
        {"name": "Candidate", "public_identifier": "example", "headline": "Ran paid Google campaigns"}
    ]}), encoding="utf-8-sig")
    page = AppTest.from_file(str(Path(app.__file__)), default_timeout=30).run()
    next(widget for widget in page.selectbox if widget.label == "Evaluation role").select(CARDBOARD_ROLE_LABEL).run()
    assert not page.exception
    assert next(widget for widget in page.text_input if widget.label == "Or rubric file path").value == str(CARDBOARD_RUBRIC)
    next(widget for widget in page.text_input if widget.label == "Or JSON file path").set_value(str(input_path)).run()
    assert not page.exception
    assert any("Candidates loaded: 1" in item.value for item in page.markdown)
    assert any("Rubric loaded: yes" in item.value for item in page.markdown)
