from __future__ import annotations

import math
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from . import safegold_performance_marketer as safegold_marketing
from .cardboard import CARDBOARD_ROLE_KEY, finalize_cardboard_row
from .roles import CARDBOARD_BACKEND_ROLE_KEY, COPYWRITER_ROLE_KEY, RoleProfile, get_role_profile


SDE3_RATIONALE_MAX_WORDS = 150


def limit_rationale(text: str, max_words: int = SDE3_RATIONALE_MAX_WORDS) -> str:
    """Keep at most ``max_words`` Unicode-whitespace-separated words.

    Prefer ending at a complete sentence within the budget. If there is no
    sentence boundary, cut at the final allowed word and add an ellipsis to
    that word, so the marker cannot add a word beyond the limit.
    """
    text = text.strip()
    words = list(re.finditer(r"\S+", text))
    if max_words <= 0:
        return ""
    if len(words) <= max_words:
        return text
    prefix = text[:words[max_words - 1].end()].rstrip()
    sentence_ends = list(re.finditer(r"[.!?…。](?:[\"'”’\)\]]*)(?=\s|$)", prefix))
    if sentence_ends:
        return prefix[:sentence_ends[-1].end()].rstrip()
    return prefix.rstrip(";,:–—-") + "…"


def normalize_rationale_row(
    row: dict[str, Any], role_or_key: str | RoleProfile = "design"
) -> dict[str, Any]:
    """Cap rationale for roles with export-time limits, preserving numeric scores."""
    role = _resolve_role(role_or_key)
    normalized = dict(row)
    if role.key in {"sde3", "fe_orange", "safegold", safegold_marketing.ROLE_KEY, CARDBOARD_BACKEND_ROLE_KEY} and "Score Rationale" in normalized:
        normalized["Score Rationale"] = limit_rationale(
            str(normalized["Score Rationale"] or ""), max_words=role.rationale_max_words
        )
    return normalized


def expected_outcome(total_score: float, role: RoleProfile) -> str:
    for low, high, label in role.outcome_bands:
        if low <= total_score <= high:
            return label
    raise ValueError(f"Total Score {total_score} is outside the 0-{role.total_max} range.")


def validate_output_row(row: dict[str, Any], role_or_key: str | RoleProfile = "design") -> list[str]:
    role = _resolve_role(role_or_key)
    if role.key == "portfolio_links":
        missing = [column for column in role.output_columns if column not in row]
        errors = [f"Missing required column: {column}" for column in missing]
        if row.get("Link Found") not in (0, 1):
            errors.append("Link Found must be 0 or 1.")
        return errors
    errors: list[str] = []
    missing = [column for column in role.output_columns if column not in row]
    if missing:
        errors.append(f"Missing required columns: {', '.join(missing)}")

    marketing = role.key == safegold_marketing.ROLE_KEY
    category_scores = []
    for column, maximum in (() if marketing else role.category_scores.items()):
        score = _as_number(row.get(column), column, errors, integer_only=not role.numeric_scores)
        if score is None:
            continue
        allowed = role.allowed_scores.get(column)
        if allowed and score not in allowed:
            errors.append(f"{column} must be one of {sorted(allowed)}; got {score}.")
        elif score < 0 or score > maximum:
            errors.append(f"{column} must be between 0 and {maximum}; got {score}.")
        category_scores.append(score)

    for column, maximum in role.component_score_maxima.items():
        score = _as_number(
            row.get(column), column, errors, integer_only=column not in role.decimal_component_columns,
        )
        if score is not None and (score < 0 or score > maximum):
            errors.append(f"{column} must be between 0 and {maximum}; got {score}.")

    total = None
    if marketing:
        try:
            expected = safegold_marketing.calculate_total(row)
            value = row.get(role.total_column)
            if type(value) is not type(expected) or value != expected:
                errors.append(f"{role.total_column} must match the calculated result: {expected}.")
        except ValueError as exc:
            errors.append(str(exc))
    else:
        total = _as_number(row.get(role.total_column), role.total_column, errors, integer_only=not role.numeric_scores)
    if total is not None:
        if total > role.total_max:
            errors.append(f"{role.total_column} must be no more than {role.total_max}; got {total}.")
        if len(category_scores) == len(role.category_scores) and not _numbers_equal(total, sum(category_scores)):
            errors.append(f"{role.total_column} must equal category score sum {sum(category_scores)}; got {total}.")
        if role.outcome_bands:
            try:
                expected = expected_outcome(total, role)
                actual = row.get(role.outcome_column)
                if actual != expected:
                    errors.append(f"{role.outcome_column} must be {expected!r} for {role.total_column} {total}; got {actual!r}.")
            except ValueError as exc:
                errors.append(str(exc))

    for column, allowed_values in (role.column_enums or {}).items():
        if row.get(column) not in allowed_values:
            errors.append(f"{column} must be one of {allowed_values}; got {row.get(column)!r}.")

    evidence_columns = role.strongest_evidence_columns or [f"Strongest Evidence {i}" for i in range(1, 4)]
    evidence_items = []
    for column in evidence_columns:
        value = str(row.get(column, "") or "").strip()
        if not value:
            continue
        if len(evidence_columns) == 1:
            evidence_items.extend(_split_evidence_items(value))
        else:
            evidence_items.append(value)
    if len(evidence_items) > 3:
        errors.append("Strongest Evidence has more than three items.")

    rationale = str(row.get("Score Rationale", "") or "")
    rationale_words = _word_count(rationale)
    if role.rationale_min_words and rationale_words < role.rationale_min_words:
        unit = "word" if role.rationale_min_words == 1 else "words"
        errors.append(f"Score Rationale must be at least {role.rationale_min_words} {unit}; got {rationale_words}.")
    if (
        role.enforce_rationale_word_limit
        and role.rationale_max_words
        and rationale_words > role.rationale_max_words
    ):
        errors.append(f"Score Rationale must be no longer than {role.rationale_max_words} words; got {rationale_words}.")

    required_sections = role.rationale_required_sections if role.enforce_rationale_sections else []
    if required_sections:
        folded_rationale = rationale.casefold()
        section_positions = [folded_rationale.find(section.casefold()) for section in required_sections]
        missing_sections = [
            section.removesuffix(":")
            for section, position in zip(required_sections, section_positions)
            if position < 0
        ]
        if missing_sections:
            errors.append(
                "Score Rationale must cover all required sections: " + ", ".join(missing_sections) + "."
            )
        elif section_positions != sorted(section_positions):
            errors.append("Score Rationale sections must appear in the required order.")

    return errors


def coerce_fixed_row(row: dict[str, Any], role_or_key: str | RoleProfile = "design") -> dict[str, Any]:
    role = _resolve_role(role_or_key)
    columns = list(dict.fromkeys(role.output_columns + role.grading_columns))
    fixed = {column: row.get(column, "") for column in columns}
    numeric_columns = (
        list(role.category_scores)
        + list(role.component_score_maxima)
        + [role.total_column]
        + (role.ranking_tiebreaker_columns or [])
    )
    for column in numeric_columns:
        if fixed[column] != "":
            errors: list[str] = []
            integer_only = (
                column not in role.decimal_component_columns
                if column in role.component_score_maxima else not role.numeric_scores
            )
            number = _as_number(fixed[column], column, errors, integer_only=integer_only)
            if errors:
                raise ValueError(errors[0])
            fixed[column] = number
    evidence_columns = role.strongest_evidence_columns or [f"Strongest Evidence {i}" for i in range(1, 4)]
    if len(evidence_columns) == 1:
        column = evidence_columns[0]
        items = _split_evidence_items(str(fixed.get(column, "") or ""))
        if len(items) > 3:
            fixed[column] = " | ".join(items[:3])
    return normalize_rationale_row(fixed, role)


def apply_calculated_fields(
    row: dict[str, Any],
    candidate: dict[str, Any],
    role_or_key: str | RoleProfile = "design",
) -> dict[str, Any]:
    """Add fields that are more reliable and cheaper to calculate in Python."""
    role = _resolve_role(role_or_key)
    if role.key == "portfolio_links":
        from .url_links import evaluate
        return evaluate(candidate)
    if role.key in {"peeko", "peeko2"}:
        from . import peeko, peeko2

        scoring = peeko2 if role.key == "peeko2" else peeko

        # The run path combines source and provider fields for legacy roles.
        # Peeko derives identity directly from the source candidate.
        return scoring.calculate_grading(
            {key: row[key] for key in scoring.grading_schema()["required"] if key in row}, candidate, date.today(),
        )
    calculated = finalize_cardboard_row(row, candidate, role) if role.key == CARDBOARD_ROLE_KEY else dict(row)
    if role.key == safegold_marketing.ROLE_KEY:
        calculated[role.total_column] = safegold_marketing.calculate_total(calculated)
        calculated[safegold_marketing.AUDIT] = safegold_marketing.assessed_audit(
            calculated, candidate.get("marketing_source_text", {}),
        )
        if not str(calculated.get(safegold_marketing.NOTES) or "").strip():
            calculated[safegold_marketing.NOTES] = " | ".join(
                f"{name}: {calculated[safegold_marketing.AUDIT][criterion]['reason']}"
                for criterion, (name, column, _) in safegold_marketing.CRITERIA.items()
                if calculated[column] == 0
            )
        calculated["Current Company"], calculated["Current Title"] = safegold_marketing.current_employment(
            candidate.get("experiences") or [], date.today(),
        )
        return calculated
    if role.key == "safegold":
        from .safegold import normalize_grading

        normalize_grading(calculated, role.allowed_scores)

    if role.key == CARDBOARD_BACKEND_ROLE_KEY:
        from .dates import prepare_experience_dates

        for column, maximum in role.component_score_maxima.items():
            value = calculated.get(column)
            if type(value) is not int or not 0 <= value <= maximum:
                raise ValueError(f"{column} must be an explicit JSON integer from 0 to {maximum}.")
        for column, allowed in (role.column_enums or {}).items():
            if calculated.get(column) not in allowed:
                raise ValueError(f"{column} must be Yes or No.")
        dated_records = [*(candidate.get("experiences") or []), *(candidate.get("projects") or [])]
        if any(record["calculated_dates"]["date_quality_warning"]
               for record in prepare_experience_dates(dated_records, date.today())):
            calculated["Date-Quality Warning"] = "Yes"

    for category_column, rule in (role.component_scoring or {}).items():
        component_values = [calculated.get(column) for column in rule.columns]
        if all(_is_number(value) for value in component_values):
            raw_score = sum(float(value) for value in component_values)
            weighted_score = raw_score * rule.multiplier
            if math.isfinite(weighted_score):
                calculated[category_column] = round(weighted_score, 10)

    scores = [calculated.get(column) for column in role.category_scores]
    if all(_is_number(score) for score in scores):
        total = round(sum(float(score) for score in scores), 10)
        if math.isfinite(total):
            calculated[role.total_column] = total if role.numeric_scores else int(total)
            if role.outcome_bands:
                calculated[role.outcome_column] = expected_outcome(total, role)

    for column in role.grading_columns:
        if not column.endswith("— Years and Months"):
            continue
        months_column = column.removesuffix("Years and Months") + "Months"
        months = calculated.get(months_column)
        if _is_number(months) and float(months) >= 0:
            calculated[column] = _format_years_and_months(int(float(months)))

    if role.key == CARDBOARD_ROLE_KEY:
        return calculated

    experiences = candidate.get("experiences") or []
    current = next((experience for experience in experiences if experience.get("is_current")), None)
    current = current or (experiences[0] if experiences and role.key not in {"safegold", "lucio", COPYWRITER_ROLE_KEY, CARDBOARD_BACKEND_ROLE_KEY} else {})
    if "Current Company" in role.grading_columns:
        calculated["Current Company"] = current.get("company_name", "")
    if "Current Title" in role.grading_columns:
        calculated["Current Title"] = current.get("position_or_title", "")

    return calculated


def _resolve_role(role_or_key: str | RoleProfile) -> RoleProfile:
    return role_or_key if isinstance(role_or_key, RoleProfile) else get_role_profile(role_or_key)


def _as_int(value: Any, name: str, errors: list[str]) -> Optional[int]:
    try:
        if isinstance(value, bool):
            raise ValueError
        number = float(value)
        if not math.isfinite(number) or not number.is_integer():
            raise ValueError
        if isinstance(value, str):
            # Legacy numeric strings are accepted only when their exact value is
            # integral; float conversion can round a small fraction into an int.
            exact = Decimal(value)
            if exact != exact.to_integral_value():
                raise ValueError
            return int(exact)
        if isinstance(value, int):
            return value
        return int(number)
    except (TypeError, ValueError, OverflowError, InvalidOperation):
        errors.append(f"{name} must be a whole number; got {value!r}.")
        return None


def _as_number(value: Any, name: str, errors: list[str], integer_only: bool) -> Optional[float]:
    if integer_only:
        return _as_int(value, name, errors)
    try:
        if isinstance(value, bool):
            raise ValueError
        number = float(value)
        if not math.isfinite(number):
            raise ValueError
        return number
    except (TypeError, ValueError, OverflowError):
        errors.append(f"{name} must be a number; got {value!r}.")
        return None


def _numbers_equal(left: float, right: float) -> bool:
    return abs(float(left) - float(right)) < 1e-9


def _is_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _format_years_and_months(total_months: int) -> str:
    years, months = divmod(total_months, 12)
    parts = []
    if years:
        parts.append(f"{years} year" if years == 1 else f"{years} years")
    if months or not parts:
        parts.append(f"{months} month" if months == 1 else f"{months} months")
    return " ".join(parts)


def _word_count(text: str) -> int:
    return len(text.split())


def _split_evidence_items(value: str) -> list[str]:
    return [item.strip() for item in re.split(r"\s*(?:\||\n|•)\s*", value) if item.strip()]
