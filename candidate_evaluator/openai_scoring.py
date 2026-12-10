from __future__ import annotations

import hashlib
import json
from datetime import date
from typing import Any, Optional

from json_repair import repair_json
from openai import OpenAI

from .cardboard import CARDBOARD_ROLE_KEY, cardboard_output_schema
from .evidence import custom_evidence_payload
from .extractor import merge_duplicate_experiences
from .providers import DEEPSEEK_PROVIDER_KEY, DEFAULT_PROVIDER_KEY, ProviderProfile, get_provider
from . import safegold_performance_marketer as safegold_marketing
from .roles import CARDBOARD_BACKEND_ROLE_KEY, COPYWRITER_ROLE_KEY, RoleProfile, get_role_profile
from .rubric_contract import rubric_input_issue

BATCH_SIZE = 5
OPENAI_MAX_RETRIES = 2
DEEPSEEK_NONE_MAX_OUTPUT_TOKENS = 16000
DEEPSEEK_THINKING_MAX_OUTPUT_TOKENS = 64000
DEEPSEEK_MAX_EFFORT_OUTPUT_TOKENS = 128000


class BatchEvaluationResults(list[tuple[dict[str, Any], dict[str, Any]]]):
    """Candidate results plus the provider-reported usage for this API response."""

    def __init__(
        self,
        values: list[tuple[dict[str, Any], dict[str, Any]]],
        usage: dict[str, int],
    ) -> None:
        super().__init__(values)
        self.usage = usage


def evaluate_candidate(
    *,
    api_key: str,
    model: str,
    rubric_text: str,
    candidate: dict[str, Any],
    role_key: str = "design",
    role_profile: Optional[RoleProfile] = None,
    provider_key: str = DEFAULT_PROVIDER_KEY,
    reasoning_effort: str = "none",
    max_retries: int = OPENAI_MAX_RETRIES,
    max_format_retries: int = 0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    # Kept for compatibility with older callers. Formatting failures are not
    # retried because that would resend the full rubric and candidate payload.
    del max_format_retries
    results = evaluate_candidates(
        api_key=api_key,
        model=model,
        rubric_text=rubric_text,
        candidates=[candidate],
        role_key=role_key,
        role_profile=role_profile,
        provider_key=provider_key,
        reasoning_effort=reasoning_effort,
        max_retries=max_retries,
    )
    return results[0]


def evaluate_candidates(
    *,
    api_key: str,
    model: str,
    rubric_text: str,
    candidates: list[dict[str, Any]],
    role_key: str = "design",
    role_profile: Optional[RoleProfile] = None,
    provider_key: str = DEFAULT_PROVIDER_KEY,
    reasoning_effort: str = "none",
    max_retries: int = OPENAI_MAX_RETRIES,
) -> BatchEvaluationResults:
    if not 1 <= len(candidates) <= BATCH_SIZE:
        raise ValueError(f"An evaluation batch must contain between 1 and {BATCH_SIZE} candidates.")

    provider = get_provider(provider_key)
    role = role_profile or get_role_profile(role_key, rubric_text=rubric_text)
    if role.key == "portfolio_links":
        from .url_links import evaluate
        return BatchEvaluationResults(
            [(evaluate(candidate), {"method": "local_url_extraction"}) for candidate in candidates],
            usage={},
        )
    rubric_issue = rubric_input_issue(rubric_text, role)
    if rubric_issue:
        raise ValueError(rubric_issue)
    # SDE3 owns bounded score-format recovery and generates explanations only
    # after the numeric evaluation has been validated and calculated.
    client_retries = 0 if role.key == "sde3" else max_retries
    client_kwargs: dict[str, Any] = {"api_key": api_key, "max_retries": client_retries}
    if provider.base_url:
        client_kwargs["base_url"] = provider.base_url
    client = OpenAI(**client_kwargs)
    if role.key == "sde3":
        from .sde3_scoring import evaluate_sde3_candidates

        return evaluate_sde3_candidates(
            candidates=candidates,
            payloads=[_candidate_payload(candidate, role) for candidate in candidates],
            role=role,
            rubric_text=rubric_text,
            provider=provider,
            request=lambda prompt, payload, schema, name: _structured_response(
                client, provider, model, reasoning_effort, prompt,
                json.dumps(payload, ensure_ascii=False), schema, name,
            ),
        )
    response = _create_response(client, provider, model, rubric_text, candidates, role, reasoning_effort)
    usage = _response_usage(response)

    content = ""
    try:
        content = _response_content(response, provider)
        raw = _parse_response_json(content, allow_surrounding_text=provider.key == DEEPSEEK_PROVIDER_KEY)
        format_repaired = bool(raw.pop("_response_format_repaired", False))
        evaluations = raw["evaluations"]
        if not isinstance(evaluations, list):
            raise TypeError("The evaluations field is not a JSON array.")
        expected_numbers = list(range(1, len(candidates) + 1))
        actual_numbers = [item.get("candidate_number") for item in evaluations]
        if len(evaluations) != len(candidates) or actual_numbers != expected_numbers:
            raise ValueError(
                f"{provider.label} returned a different number or order of candidate evaluations "
                f"(expected {expected_numbers}, received {actual_numbers})."
            )
        results = []
        for item in evaluations:
            grading = item.get("grading")
            if not isinstance(grading, dict):
                raise TypeError("An evaluation grading field is not a JSON object.")
            if role.key == "fe_orange":
                invalid = [
                    f"{column} must be an explicit JSON integer from 0 to {maximum}"
                    for column, maximum in role.component_score_maxima.items()
                    if type(grading.get(column)) is not int or not 0 <= grading[column] <= maximum
                ]
                if invalid:
                    item = {**item, "evaluation_error": "; ".join(invalid)}
            if format_repaired:
                item = {**item, "_response_format_repaired": True}
            results.append((grading, item))
        return BatchEvaluationResults(results, usage)
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise ModelOutputFormatError(str(exc), content, usage) from exc


class ModelOutputFormatError(ValueError):
    """Preserve unreadable provider output for diagnostics without retrying it."""

    def __init__(self, message: str, raw_content: str, usage: Optional[dict[str, int]] = None) -> None:
        super().__init__(message)
        self.raw_content = raw_content
        self.usage = usage or _empty_usage()


def _response_usage(response: Any) -> dict[str, int]:
    """Normalize usage returned by Chat Completions or Responses-style providers."""
    usage = _field(response, "usage")
    if usage is None:
        return _empty_usage()

    input_tokens = _integer_field(usage, "prompt_tokens", "input_tokens")
    output_tokens = _integer_field(usage, "completion_tokens", "output_tokens")
    total_tokens = _integer_field(usage, "total_tokens") or input_tokens + output_tokens
    input_details = _field(usage, "prompt_tokens_details") or _field(usage, "input_tokens_details")
    output_details = _field(usage, "completion_tokens_details") or _field(usage, "output_tokens_details")
    return {
        "api_calls": 1,
        "input_tokens": input_tokens,
        "cached_input_tokens": _integer_field(input_details, "cached_tokens"),
        "cache_write_tokens": _integer_field(input_details, "cache_write_tokens"),
        "output_tokens": output_tokens,
        "reasoning_tokens": _integer_field(output_details, "reasoning_tokens"),
        "total_tokens": total_tokens,
    }


def _empty_usage() -> dict[str, int]:
    return {
        "api_calls": 0,
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "cache_write_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "total_tokens": 0,
    }


def _field(value: Any, name: str) -> Any:
    if value is None:
        return None
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


def _integer_field(value: Any, *names: str) -> int:
    for name in names:
        item = _field(value, name)
        if item is not None:
            try:
                return int(item)
            except (TypeError, ValueError):
                return 0
    return 0


def _parse_response_json(content: str, *, allow_surrounding_text: bool) -> dict[str, Any]:
    repaired = False
    if not allow_surrounding_text:
        parsed = json.loads(content)
    else:
        stripped = content.lstrip()
        object_start = stripped.find("{")
        if object_start < 0:
            raise json.JSONDecodeError("No JSON object found", content, 0)
        candidate_json = stripped[object_start:]
        try:
            parsed, _ = json.JSONDecoder().raw_decode(candidate_json)
        except json.JSONDecodeError as original_error:
            try:
                parsed = repair_json(
                    candidate_json,
                    return_objects=True,
                    skip_json_loads=True,
                    ensure_ascii=False,
                )
            except (TypeError, ValueError, IndexError) as repair_error:
                raise original_error from repair_error
            if parsed in (None, ""):
                raise original_error
            repaired = True
    if not isinstance(parsed, dict):
        raise TypeError("The candidate evaluation response is not a JSON object.")
    if repaired:
        parsed["_response_format_repaired"] = True
    return parsed


def _create_response(
    client: OpenAI,
    provider: ProviderProfile,
    model: str,
    rubric_text: str,
    candidates: list[dict[str, Any]],
    role: RoleProfile,
    reasoning_effort: str,
) -> Any:
    fixed_prompt = _fixed_prompt(role, rubric_text)
    request_input = json.dumps(
        {
            "candidates": [
                {
                    "candidate_number": index,
                    "candidate": _candidate_payload(candidate, role),
                }
                for index, candidate in enumerate(candidates, start=1)
            ]
        },
        ensure_ascii=False,
    )
    schema = _batch_response_schema(role)
    return _structured_response(
        client, provider, model, reasoning_effort, fixed_prompt, request_input,
        schema, "candidate_evaluation_batch",
    )


def _structured_response(
    client: OpenAI,
    provider: ProviderProfile,
    model: str,
    reasoning_effort: str,
    fixed_prompt: str,
    request_input: str,
    schema: dict[str, Any],
    schema_name: str,
) -> Any:
    if provider.transport == "responses":
        return client.responses.create(
            model=model,
            instructions=fixed_prompt,
            input=request_input,
            reasoning={"effort": reasoning_effort or provider.default_reasoning_effort},
            max_output_tokens=_deepseek_max_output_tokens(reasoning_effort),
            text={
                "format": {
                    "type": "json_schema",
                    "name": schema_name,
                    "schema": schema,
                }
            },
        )
    return client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": fixed_prompt},
            {"role": "user", "content": request_input},
        ],
        response_format={
            "type": "json_schema",
            "json_schema": {
                "name": schema_name,
                "strict": True,
                "schema": schema,
            },
        },
        prompt_cache_key=_prompt_cache_key(model, fixed_prompt),
    )


def _deepseek_max_output_tokens(reasoning_effort: str) -> int:
    """Use DeepSeek's documented allowances for each thinking mode."""
    effort = (reasoning_effort or "none").lower()
    if effort in {"max", "ultra"}:
        return DEEPSEEK_MAX_EFFORT_OUTPUT_TOKENS
    if effort in {"low", "high", "minimal", "medium", "xhigh"}:
        return DEEPSEEK_THINKING_MAX_OUTPUT_TOKENS
    return DEEPSEEK_NONE_MAX_OUTPUT_TOKENS


def _response_content(response: Any, provider: ProviderProfile) -> str:
    if provider.transport == "responses":
        content = getattr(response, "output_text", "") or ""
    else:
        content = response.choices[0].message.content or ""
        finish_reason = _field(response.choices[0], "finish_reason")
        if finish_reason in {"length", "content_filter"}:
            raise ValueError(f"{provider.label} returned an incomplete response (finish_reason={finish_reason}).")
    status = _field(response, "status")
    incomplete_reason = _field(_field(response, "incomplete_details"), "reason")
    error = _field(response, "error")
    error_message = _field(error, "message")
    if status == "incomplete" or incomplete_reason:
        if incomplete_reason == "max_output_tokens":
            raise ValueError(
                f"{provider.label} used the full output allowance before producing the final JSON."
            )
        if incomplete_reason == "content_filter":
            raise ValueError(f"{provider.label} stopped the response because of its content filter.")
        reason_note = f": {incomplete_reason}" if incomplete_reason else ""
        raise ValueError(f"{provider.label} returned an incomplete response{reason_note}.")
    if status == "failed":
        detail = f": {error_message}" if error_message else "."
        raise ValueError(f"{provider.label} response failed{detail}")
    if not content.strip():
        status_note = f" (response status: {status})" if status else ""
        raise ValueError(f"{provider.label} returned an empty response{status_note}.")
    return content


def _candidate_payload(candidate: dict[str, Any], role: RoleProfile) -> dict[str, Any]:
    if role.key == CARDBOARD_ROLE_KEY:
        evidence = candidate.get("cardboard_evidence")
        if not isinstance(evidence, dict):
            raise ValueError("Re-import this profile using the Cardboard role to retain original evidence paths.")
        return {
            "Candidate": candidate.get("candidate_name", ""),
            "Profile URL": candidate.get("linkedin_url", ""),
            **evidence,
        }
    experiences = candidate.get("experiences") or []
    if role.key in {"backend", "ai_engineer_trj", "head_sales", "zeiss_visiogen", "peeko", "peeko2", "sde3", "fe_orange", "safegold", "lucio", COPYWRITER_ROLE_KEY, CARDBOARD_BACKEND_ROLE_KEY}:
        experiences = merge_duplicate_experiences(
            experiences, preserve_employment_details=role.key in {"peeko", "peeko2", "safegold", "lucio", COPYWRITER_ROLE_KEY, CARDBOARD_BACKEND_ROLE_KEY}
        )
    candidate = {**candidate, "experiences": experiences}
    payload = {
        "LinkedIn Profile ID": candidate.get("linkedin_profile_id", ""),
        "LinkedIn URL": candidate.get("linkedin_url", ""),
        "Candidate Name": candidate.get("candidate_name", ""),
        "Headline": candidate.get("headline", ""),
        "About": candidate.get("about", ""),
        "Website": candidate.get("website", ""),
        "Education 0": (candidate.get("education") or [""])[0] if candidate.get("education") else "",
        "Education 1": (candidate.get("education") or ["", ""])[1]
        if len(candidate.get("education") or []) > 1
        else "",
        "experiences": experiences,
    }
    if role.evidence_sources is None:
        return payload
    filtered_payload = {
        "LinkedIn Profile ID": candidate.get("linkedin_profile_id", ""),
        "LinkedIn URL": candidate.get("linkedin_url", ""),
        "Candidate Name": candidate.get("candidate_name", ""),
        **custom_evidence_payload(candidate, role.evidence_sources),
    }
    if role.key == "lucio":
        for key, label in (("employer_data", "Employer Data"), ("volunteer_experiences", "Volunteer Experience")):
            if candidate.get(key):
                filtered_payload[label] = candidate[key]
    if role.experience_fields and filtered_payload.get("experiences"):
        filtered_payload["experiences"] = [
            {field: experience.get(field) for field in role.experience_fields if field in experience}
            for experience in filtered_payload["experiences"]
        ]
    if role.key in {"sde3", "fe_orange", CARDBOARD_BACKEND_ROLE_KEY} and filtered_payload.get("experiences"):
        from .dates import prepare_experience_dates

        filtered_payload["experiences"] = prepare_experience_dates(filtered_payload["experiences"], date.today())
    if role.key in {"fe_orange", CARDBOARD_BACKEND_ROLE_KEY} and filtered_payload.get("Projects"):
        from .dates import prepare_experience_dates

        filtered_payload["Projects"] = prepare_experience_dates(filtered_payload["Projects"], date.today())
    if role.key == CARDBOARD_BACKEND_ROLE_KEY:
        for key in ("LinkedIn Profile ID", "LinkedIn URL", "Candidate Name"):
            filtered_payload.pop(key)
    if role.key == COPYWRITER_ROLE_KEY:
        # The name helps match bylines. Other identity fields stay in Python.
        for key in ("LinkedIn Profile ID", "LinkedIn URL"):
            filtered_payload.pop(key)
        for section in ("Projects", "Volunteer Experience"):
            if section in filtered_payload:
                filtered_payload[section] = [
                    {field: value for field, value in project.items() if field != "technologies"}
                    for project in filtered_payload[section]
                    if project.get("name") or project.get("description")
                ]
    if role.key == "safegold" and filtered_payload.get("Projects"):
        filtered_payload["Projects"] = [
            {field: project[field] for field in ("name", "description", "technologies") if field in project}
            for project in filtered_payload["Projects"]
        ]
    if role.key == safegold_marketing.ROLE_KEY:
        from .dates import prepare_experience_dates

        for section in ("experiences", "Projects"):
            if section in filtered_payload:
                if section == "Projects":
                    filtered_payload[section] = [
                        {field: value for field, value in project.items() if field != "technologies"}
                        for project in filtered_payload[section]
                    ]
                filtered_payload[section] = prepare_experience_dates(filtered_payload[section], date.today())
                for entry in filtered_payload[section]:
                    entry["calculated_dates"].pop("months_since_end", None)
        filtered_payload["Source Text"] = candidate.get("marketing_source_text", {})
        filtered_payload["Source Availability"] = {
            "visibility": candidate.get("source_visibility", ""),
            "throttled_sections": candidate.get("throttled_sections", []),
        }
    return filtered_payload


def _system_prompt(role: RoleProfile) -> str:
    return f"{role.system_prompt} Evaluation date: {date.today().isoformat()}."


def _fixed_prompt(role: RoleProfile, rubric_text: str, *, preserve_candidate_numbers: bool = False) -> str:
    role_instructions = "\n".join(f"- {instruction}" for instruction in role.instructions)
    numbering_rule = (
        "- Return exactly one evaluation per candidate, preserving the supplied candidate_number values, including during individual recovery.\n"
        if preserve_candidate_numbers else
        "- Return exactly one evaluation per candidate, in the supplied order, using consecutive candidate_number values starting at 1.\n"
    )
    prompt = (
        f"{_system_prompt(role)}\n\n"
        "UNIVERSAL EVALUATION RULES\n"
        "- Apply the supplied rubric using only the supplied candidate evidence; do not use external information or invent missing facts.\n"
        "- Ignore profile-platform metadata such as images, logos, followers, connections, internal IDs, and scraper metadata if present.\n"
        "- Evaluate every candidate independently; do not compare candidates with one another.\n"
        f"{numbering_rule}"
        "- Return only fields required by the JSON schema."
    )
    if role_instructions:
        prompt += f"\n\nROLE-SPECIFIC SAFEGUARDS\n{role_instructions}"
    return f"{prompt}\n\nRUBRIC\n{rubric_text}"


def _prompt_cache_key(model: str, fixed_prompt: str) -> str:
    digest = hashlib.sha256(f"{model}\0{fixed_prompt}".encode("utf-8")).hexdigest()[:32]
    return f"candidate-evaluator-{digest}"


def _batch_response_schema(role: RoleProfile) -> dict[str, Any]:
    candidate_schema = _response_schema(role)
    candidate_schema["required"] = ["candidate_number", *candidate_schema["required"]]
    candidate_schema["properties"] = {
        "candidate_number": {"type": "integer", "minimum": 1, "maximum": BATCH_SIZE},
        **candidate_schema["properties"],
    }
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["evaluations"],
        "properties": {
            "evaluations": {
                "type": "array",
                "minItems": 1,
                "maxItems": BATCH_SIZE,
                "items": candidate_schema,
            }
        },
    }


def _response_schema(role: RoleProfile) -> dict[str, Any]:
    if role.key in {"peeko", "peeko2"}:
        from . import peeko, peeko2

        grading_schema = (peeko2 if role.key == "peeko2" else peeko).grading_schema

        return {
            "type": "object",
            "additionalProperties": False,
            "required": ["grading"],
            "properties": {"grading": grading_schema()},
        }
    model_columns = role.model_grading_columns
    grading_props = _grading_properties(role, model_columns)
    if role.key == "safegold":
        from .roles import SAFEGOLD_CHANNELS_COLUMN
        from .safegold import CHANNELS

        grading_props[SAFEGOLD_CHANNELS_COLUMN] = {
            "type": "array", "items": {"type": "string", "enum": list(CHANNELS)},
        }
    if role.key == safegold_marketing.ROLE_KEY:
        grading_props[safegold_marketing.AUDIT] = safegold_marketing.audit_schema()
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["grading"],
        "properties": {
            "grading": {
                "type": "object",
                "additionalProperties": False,
                "required": list(grading_props),
                "properties": grading_props,
            }
        },
    }


def _grading_properties(role: RoleProfile, columns: list[str]) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    for column in columns:
        if column in role.component_score_maxima:
            properties[column] = {
                "type": "number" if column in role.decimal_component_columns else "integer",
                "minimum": 0,
                "maximum": role.component_score_maxima[column],
            }
        elif column in role.category_scores:
            schema: dict[str, Any] = {
                "type": "number" if role.numeric_scores else "integer",
                "minimum": 0,
                "maximum": role.category_scores[column],
            }
            if column in role.allowed_scores:
                schema["enum"] = sorted(role.allowed_scores[column])
            properties[column] = schema
        elif column == role.total_column:
            properties[column] = {
                "type": "number" if role.numeric_scores else "integer",
                "minimum": 0,
                "maximum": role.total_max,
            }
        elif column == role.outcome_column and role.outcome_bands:
            properties[column] = {"type": "string", "enum": [band[2] for band in role.outcome_bands]}
        elif column == "Evidence Confidence":
            properties[column] = {"type": "string", "enum": role.evidence_confidence_values}
        elif role.column_enums and column in role.column_enums:
            properties[column] = {"type": "string", "enum": role.column_enums[column]}
        elif column in (role.ranking_tiebreaker_columns or []):
            properties[column] = {"type": "number", "minimum": 0}
        elif column.endswith("— Months"):
            properties[column] = {"type": "integer", "minimum": 0}
        else:
            properties[column] = {"type": "string"}
    if role.key == CARDBOARD_ROLE_KEY:
        properties.update(cardboard_output_schema(role))
    return properties
