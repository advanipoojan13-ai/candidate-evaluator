from __future__ import annotations

import json
import os
import time
import uuid
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

try:
    import fcntl
except ImportError:  # pragma: no cover - non-Unix fallback
    fcntl = None

from . import safegold_performance_marketer as safegold_marketing
from .constants import OUTPUTS_DIR, RUNS_DIR
from .providers import DEFAULT_PROVIDER_KEY, get_provider
from .cardboard import CARDBOARD_ROLE_KEY
from .roles import DEFAULT_ROLE_KEY, RoleProfile, get_role_profile, prepare_output_rows
from .validation import normalize_rationale_row


def make_run_id() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def run_dir(run_id: str) -> Path:
    return Path(RUNS_DIR) / run_id


def init_run(
    run_id: str,
    candidates: list[dict[str, Any]],
    rubric_text: str,
    model: str,
    role_key: str = DEFAULT_ROLE_KEY,
    custom_role_config: Optional[dict[str, Any]] = None,
    provider_key: str = DEFAULT_PROVIDER_KEY,
    reasoning_effort: str = "none",
) -> Path:
    if role_key == CARDBOARD_ROLE_KEY:
        get_role_profile(role_key, rubric_text=rubric_text)
    path = run_dir(run_id)
    path.mkdir(parents=True, exist_ok=True)
    _write_json(path / "candidates.json", candidates)
    _write_json(
        path / "status.json",
        _initial_status(candidates, model, role_key, custom_role_config, provider_key, reasoning_effort),
    )
    (path / "rubric.md").write_text(rubric_text, encoding="utf-8")
    for name in ("rows.jsonl", "failed.jsonl", "skipped.jsonl", "raw_responses.jsonl"):
        (path / name).touch(exist_ok=True)
    return path


def list_runs() -> list[str]:
    root = Path(RUNS_DIR)
    if not root.exists():
        return []
    return sorted([p.name for p in root.iterdir() if p.is_dir()], reverse=True)


def run_select_options() -> dict[str, str]:
    options: dict[str, str] = {}
    for run_id in list_runs():
        status = load_status(run_id)
        if status.get("_load_error"):
            options[f"{run_id} — progress file temporarily unreadable"] = run_id
            continue
        try:
            role = role_for_run(run_id)
        except (ValueError, OSError):
            options[f"{run_id} — invalid saved role configuration"] = run_id
            continue
        counts = _counts_from_status(status)
        provider = get_provider(status.get("provider", DEFAULT_PROVIDER_KEY))
        label = (
            f"{run_id} — {role.label} — {provider.label} / {status.get('model', 'unknown model')} — "
            f"{counts['completed']} done / "
            f"{counts['failed']} failed / {counts['skipped']} skipped"
        )
        options[label] = run_id
    return options


def load_candidates(run_id: str) -> list[dict[str, Any]]:
    return json.loads((run_dir(run_id) / "candidates.json").read_text(encoding="utf-8"))


def load_status(run_id: str) -> dict[str, Any]:
    path = run_dir(run_id) / "status.json"
    if not path.exists():
        return {}
    try:
        return json.loads(_read_text_with_retries(path))
    except (OSError, TimeoutError, json.JSONDecodeError) as exc:
        return {"role": DEFAULT_ROLE_KEY, "candidates": {}, "_load_error": str(exc)}


def save_status(run_id: str, status: dict[str, Any]) -> None:
    if status.get("_load_error"):
        raise RuntimeError(f"Refusing to overwrite unreadable status for run {run_id}: {status['_load_error']}")
    with _locked_run(run_id):
        _write_json(run_dir(run_id) / "status.json", status)


def record_api_usage(run_id: str, usage: dict[str, Any]) -> None:
    """Add one provider-reported API usage receipt to a run."""
    if not usage or not usage.get("api_calls"):
        return
    with _locked_run(run_id):
        status = load_status(run_id)
        if status.get("_load_error"):
            raise RuntimeError(f"Could not update API usage for run {run_id}: {status['_load_error']}")
        totals = status.setdefault("api_usage", _empty_api_usage())
        for field in _empty_api_usage():
            try:
                totals[field] = int(totals.get(field, 0)) + int(usage.get(field, 0))
            except (TypeError, ValueError):
                totals[field] = int(totals.get(field, 0))
        _write_json(run_dir(run_id) / "status.json", status)


def commit_batch_results(
    run_id: str,
    candidates: list[dict[str, Any]],
    batch_result: dict[str, Any],
) -> None:
    """Durably stage a full API response before applying any candidate updates."""
    results = batch_result.get("results") or []
    if len(results) != len(candidates):
        raise ValueError(
            f"Cannot commit batch: received {len(results)} results for {len(candidates)} candidates."
        )
    receipt = {
        "receipt_id": uuid.uuid4().hex,
        "usage": batch_result.get("usage") or {},
        "candidates": [
            {
                "candidate_id": candidate["linkedin_profile_id"],
                "result": result,
            }
            for candidate, result in zip(candidates, results)
        ],
    }
    receipt_path = run_dir(run_id) / "batch_receipts" / f"{receipt['receipt_id']}.json"
    _write_json(receipt_path, receipt)
    _apply_batch_receipt(run_id, receipt)


def recover_batch_results(run_id: str) -> int:
    """Replay staged responses after a page rerun or process interruption."""
    receipts_dir = run_dir(run_id) / "batch_receipts"
    if not receipts_dir.exists():
        return 0
    recovered = 0
    for receipt_path in sorted(receipts_dir.glob("*.json")):
        receipt = json.loads(_read_text_with_retries(receipt_path))
        if _apply_batch_receipt(run_id, receipt):
            recovered += 1
    return recovered


def _apply_batch_receipt(run_id: str, receipt: dict[str, Any]) -> bool:
    receipt_id = str(receipt.get("receipt_id") or "")
    if not receipt_id:
        raise ValueError("Batch receipt is missing its receipt ID.")
    with _locked_run(run_id):
        path = run_dir(run_id)
        status = load_status(run_id)
        if status.get("_load_error"):
            raise RuntimeError(f"Could not commit batch results for run {run_id}: {status['_load_error']}")
        applied = status.setdefault("applied_batch_receipts", [])
        if receipt_id in applied:
            return False

        completed_items = []
        raw_items = []
        failed_items = []
        skipped_items = []
        updated_at = datetime.now().isoformat(timespec="seconds")
        for item in receipt.get("candidates") or []:
            candidate_id = item["candidate_id"]
            result = item.get("result") or {}
            state = result.get("state")
            entry = status["candidates"].setdefault(candidate_id, {})
            elapsed = result.get("elapsed_seconds")
            if state == "completed":
                completed_items.append({"candidate_id": candidate_id, "row": result["row"]})
                raw_items.append({"candidate_id": candidate_id, "raw_response": result.get("raw") or {}})
                entry.update({"state": "completed", "error": "", "updated_at": updated_at})
            elif state == "skipped":
                reason = str(result.get("error") or "Skipped after API call.")
                skipped_items.append(
                    {"candidate_id": candidate_id, "reason": reason, "raw_response": result.get("raw") or {}}
                )
                entry.update({"state": "skipped", "error": reason, "updated_at": updated_at})
            else:
                error = str(result.get("error") or "Evaluation failed.")
                failed_items.append(
                    {"candidate_id": candidate_id, "error": error, "raw_response": result.get("raw") or {}}
                )
                entry.update({"state": "failed", "error": error, "updated_at": updated_at})
            if elapsed is None:
                entry.pop("elapsed_seconds", None)
            else:
                entry["elapsed_seconds"] = round(float(elapsed), 3)

        _upsert_jsonl(path / "rows.jsonl", completed_items)
        _upsert_jsonl(path / "raw_responses.jsonl", raw_items)
        _upsert_jsonl(path / "failed.jsonl", failed_items)
        _upsert_jsonl(path / "skipped.jsonl", skipped_items)

        totals = status.setdefault("api_usage", _empty_api_usage())
        usage = receipt.get("usage") or {}
        for field in _empty_api_usage():
            try:
                totals[field] = int(totals.get(field, 0)) + int(usage.get(field, 0))
            except (TypeError, ValueError):
                totals[field] = int(totals.get(field, 0))
        applied.append(receipt_id)
        if not any(item.get("state") == "running" for item in status.get("candidates", {}).values()):
            status["current_candidate"] = ""
        _write_json(path / "status.json", status)
        return True


def append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def _upsert_jsonl(path: Path, payloads: list[dict[str, Any]]) -> None:
    if not payloads:
        return
    existing = load_jsonl(path)
    positions = {item.get("candidate_id"): index for index, item in enumerate(existing)}
    for payload in payloads:
        candidate_id = payload.get("candidate_id")
        if candidate_id in positions:
            existing[positions[candidate_id]] = payload
        else:
            positions[candidate_id] = len(existing)
            existing.append(payload)
    text = "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in existing)
    _write_text(path, text)


def mark_completed(
    run_id: str,
    candidate_id: str,
    row: dict[str, Any],
    raw_response: dict[str, Any],
    elapsed_seconds: Optional[float] = None,
) -> None:
    with _locked_run(run_id):
        path = run_dir(run_id)
        append_jsonl(path / "rows.jsonl", {"candidate_id": candidate_id, "row": row})
        append_jsonl(path / "raw_responses.jsonl", {"candidate_id": candidate_id, "raw_response": raw_response})
        status = load_status(run_id)
        if status.get("_load_error"):
            raise RuntimeError(f"Could not update progress for {candidate_id}: {status['_load_error']}")
        entry = status["candidates"].setdefault(candidate_id, {})
        entry.update({"state": "completed", "error": "", "updated_at": datetime.now().isoformat(timespec="seconds")})
        if elapsed_seconds is not None:
            entry["elapsed_seconds"] = round(elapsed_seconds, 3)
        _write_json(path / "status.json", status)


def mark_failed(
    run_id: str,
    candidate_id: str,
    error: str,
    raw_response: Optional[dict[str, Any]] = None,
    elapsed_seconds: Optional[float] = None,
) -> None:
    with _locked_run(run_id):
        path = run_dir(run_id)
        append_jsonl(path / "failed.jsonl", {"candidate_id": candidate_id, "error": error, "raw_response": raw_response or {}})
        status = load_status(run_id)
        if status.get("_load_error"):
            raise RuntimeError(f"Could not update failed status for {candidate_id}: {status['_load_error']}")
        entry = status["candidates"].setdefault(candidate_id, {})
        entry.update({"state": "failed", "error": error, "updated_at": datetime.now().isoformat(timespec="seconds")})
        if elapsed_seconds is not None:
            entry["elapsed_seconds"] = round(elapsed_seconds, 3)
        _write_json(path / "status.json", status)


def mark_skipped(
    run_id: str,
    candidate_id: str,
    reason: str,
    raw_response: Optional[dict[str, Any]] = None,
    elapsed_seconds: Optional[float] = None,
) -> None:
    with _locked_run(run_id):
        path = run_dir(run_id)
        append_jsonl(
            path / "skipped.jsonl",
            {"candidate_id": candidate_id, "reason": reason, "raw_response": raw_response or {}},
        )
        status = load_status(run_id)
        if status.get("_load_error"):
            raise RuntimeError(f"Could not update skipped status for {candidate_id}: {status['_load_error']}")
        entry = status["candidates"].setdefault(candidate_id, {})
        entry.update({"state": "skipped", "error": reason, "updated_at": datetime.now().isoformat(timespec="seconds")})
        if elapsed_seconds is None:
            entry.pop("elapsed_seconds", None)
        else:
            entry["elapsed_seconds"] = round(elapsed_seconds, 3)
        _write_json(path / "status.json", status)


def set_current(run_id: str, candidate_id: str) -> None:
    with _locked_run(run_id):
        status = load_status(run_id)
        if status.get("_load_error"):
            raise RuntimeError(f"Could not update current candidate for {candidate_id}: {status['_load_error']}")
        status["current_candidate"] = candidate_id
        entry = status["candidates"].setdefault(candidate_id, {})
        entry.update({"state": "running", "error": "", "updated_at": datetime.now().isoformat(timespec="seconds")})
        entry.pop("elapsed_seconds", None)
        _write_json(run_dir(run_id) / "status.json", status)


def reset_running(run_id: str) -> None:
    with _locked_run(run_id):
        status = load_status(run_id)
        if status.get("_load_error"):
            raise RuntimeError(f"Could not reset running candidates for run {run_id}: {status['_load_error']}")
        changed = False
        for entry in status.get("candidates", {}).values():
            if entry.get("state") == "running":
                entry["state"] = "pending"
                changed = True
        if status.get("current_candidate"):
            status["current_candidate"] = ""
            changed = True
        if changed:
            _write_json(run_dir(run_id) / "status.json", status)


def result_rows(run_id: str) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for item in load_jsonl(run_dir(run_id) / "rows.jsonl"):
        by_id[item["candidate_id"]] = item["row"]
    candidate_order = [candidate["linkedin_profile_id"] for candidate in load_candidates(run_id)]
    role = role_for_run(run_id)
    return [normalize_rationale_row(by_id[key], role) for key in candidate_order if key in by_id]


def result_rows_by_id(run_id: str) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for item in load_jsonl(run_dir(run_id) / "rows.jsonl"):
        rows[item["candidate_id"]] = item["row"]
    role = role_for_run(run_id)
    return {key: normalize_rationale_row(row, role) for key, row in rows.items()}


def candidate_status_rows(run_id: str, role_key: Optional[str] = None) -> list[dict[str, Any]]:
    role = role_for_run(run_id, role_key)
    candidates = load_candidates(run_id)
    status = load_status(run_id)
    status_by_id = status.get("candidates", {})
    rows_by_id = result_rows_by_id(run_id)
    ranked_rows = prepare_output_rows(list(rows_by_id.values()), role) if role.ranked else []
    rank_by_url = {row.get("Profile URL"): row.get(role.outcome_column, "") for row in ranked_rows}
    rows = []
    for candidate in candidates:
        candidate_id = candidate["linkedin_profile_id"]
        state = status_by_id.get(candidate_id, {}).get("state", "pending")
        result = rows_by_id.get(candidate_id, {})
        if result:
            state = "completed"
        source_row = candidate.get("source_row") or {}
        if role.key == safegold_marketing.ROLE_KEY:
            score_fields = {role.total_column: safegold_marketing.report_row(result)[role.total_column] if result else ""}
        else:
            score_fields = {
                role.total_column: result.get(role.total_column, ""),
                **({role.outcome_column: (
                    rank_by_url.get(result.get("Profile URL"), "")
                    if role.ranked
                    else result.get(role.outcome_column, "")
                )} if role.outcome_column else {}),
            }
        rows.append(
            {
                "Candidate Name": candidate.get("candidate_name") or source_row.get("Candidate Name") or candidate_id,
                "Status": _display_state(state),
                **score_fields,
                "Error Message": status_by_id.get(candidate_id, {}).get("error", ""),
            }
        )
    return rows


def completed_preview_rows(run_id: str, role_key: Optional[str] = None) -> list[dict[str, Any]]:
    role = role_for_run(run_id, role_key)
    if role.key == safegold_marketing.ROLE_KEY:
        return [
            {
                "Candidate Name": row.get("Candidate", ""),
                role.total_column: row[role.total_column],
                "Score Rationale": row.get("Score Rationale", ""),
            }
            for row in prepare_output_rows(result_rows(run_id), role)
        ]
    rows = prepare_output_rows(result_rows(run_id), role) if role.ranked else result_rows(run_id)
    return [
        {
            "Candidate Name": row.get("Candidate Name") or row.get("Candidate", ""),
            role.total_column: row.get(role.total_column, ""),
            **({role.outcome_column: row.get(role.outcome_column, "")} if role.outcome_column else {}),
            "Score Rationale": row.get("Score Rationale", ""),
        }
        for row in rows
    ]


def role_for_run(run_id: str, override_role_key: Optional[str] = None) -> RoleProfile:
    status = load_status(run_id)
    role_key = override_role_key or status.get("role", DEFAULT_ROLE_KEY)
    if role_key == CARDBOARD_ROLE_KEY:
        rubric_text = (run_dir(run_id) / "rubric.md").read_text(encoding="utf-8")
        return get_role_profile(role_key, rubric_text=rubric_text)
    role = get_role_profile(role_key, status.get("custom_role_config"))
    if role_key == "safegold":
        from .safegold import LEGACY_OUTPUT_COLUMNS, LEGACY_SCORES, LEGACY_TOTAL

        rubric_path = run_dir(run_id) / "rubric.md"
        if rubric_path.is_file() and LEGACY_TOTAL in rubric_path.read_text(encoding="utf-8"):
            # Old runs can still be viewed and exported with their original scores.
            return replace(role, export_columns=LEGACY_OUTPUT_COLUMNS, total_column=LEGACY_TOTAL,
                           total_max=53, ranking_tiebreaker_columns=LEGACY_SCORES)
    if role_key == "peeko":
        rubric_path = run_dir(run_id) / "rubric.md"
        if rubric_path.is_file():
            from . import peeko
            from .rubric_contract import rubric_input_issue

            if rubric_input_issue(rubric_path.read_text(encoding="utf-8"), role):
                return replace(role, export_columns=peeko.LEGACY_OUTPUT_COLUMNS,
                               total_column="Final Score (/40)", total_max=40)
    return role


def progress_counts(run_id: str) -> dict[str, Any]:
    status = load_status(run_id)
    entries = status.get("candidates", {})
    completed_ids = set(result_rows_by_id(run_id))
    completed = len(completed_ids)
    failed = sum(1 for candidate_id, item in entries.items() if item.get("state") == "failed" and candidate_id not in completed_ids)
    skipped = sum(1 for candidate_id, item in entries.items() if item.get("state") == "skipped" and candidate_id not in completed_ids)
    running = sum(1 for item in entries.values() if item.get("state") == "running")
    total = len(entries)
    evaluated = completed + failed + skipped
    elapsed_values = [
        float(item["elapsed_seconds"])
        for item in entries.values()
        if item.get("state") in {"completed", "failed", "skipped"} and item.get("elapsed_seconds") is not None
    ]
    avg_seconds = sum(elapsed_values) / len(elapsed_values) if elapsed_values else 0.0
    usage = {**_empty_api_usage(), **(status.get("api_usage") or {})}
    return {
        "total": total,
        "evaluated": evaluated,
        "completed": completed,
        "failed": failed,
        "skipped": skipped,
        "running": running,
        "remaining": max(total - evaluated, 0),
        "current_candidate": _running_candidate_names(run_id, entries),
        "export_ready": completed > 0,
        "avg_seconds_per_candidate": avg_seconds,
        "api_usage": usage,
    }


def save_exports(run_id: str, rows: list[dict[str, Any]], role_key: Optional[str] = None) -> tuple[Path, Path]:
    import pandas as pd

    role = role_for_run(run_id, role_key)
    output_dir = Path(OUTPUTS_DIR)
    output_dir.mkdir(parents=True, exist_ok=True)
    frame = pd.DataFrame(prepare_output_rows(rows, role), columns=role.output_columns)
    csv_path = output_dir / f"candidate_evaluation_{role.key}_{run_id}.csv"
    xlsx_path = output_dir / f"candidate_evaluation_{role.key}_{run_id}.xlsx"
    frame.to_csv(csv_path, index=False, float_format="%.2f" if role.key in {"peeko", "peeko2"} else None)
    if role.key in {"peeko", "peeko2"}:
        from .peeko import write_excel

        write_excel(frame, xlsx_path)
    elif role.key == safegold_marketing.ROLE_KEY:
        safegold_marketing.write_excel(frame, xlsx_path)
    else:
        frame.to_excel(xlsx_path, index=False)
    return csv_path, xlsx_path


def _initial_status(
    candidates: list[dict[str, Any]],
    model: str,
    role_key: str,
    custom_role_config: Optional[dict[str, Any]] = None,
    provider_key: str = DEFAULT_PROVIDER_KEY,
    reasoning_effort: str = "none",
) -> dict[str, Any]:
    return {
        "model": model,
        "provider": provider_key,
        "reasoning_effort": reasoning_effort,
        "role": role_key,
        "custom_role_config": custom_role_config if role_key == "custom" else None,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "current_candidate": "",
        "api_usage": _empty_api_usage(),
        "candidates": {
            candidate["linkedin_profile_id"]: {"state": "pending", "error": "", "source_index": candidate["source_index"]}
            for candidate in candidates
        },
    }


def _empty_api_usage() -> dict[str, int]:
    return {
        "api_calls": 0,
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "cache_write_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "total_tokens": 0,
    }


def _counts_from_status(status: dict[str, Any]) -> dict[str, int]:
    entries = status.get("candidates", {})
    return {
        "completed": sum(1 for item in entries.values() if item.get("state") == "completed"),
        "failed": sum(1 for item in entries.values() if item.get("state") == "failed"),
        "skipped": sum(1 for item in entries.values() if item.get("state") == "skipped"),
    }


def _display_state(state: str) -> str:
    return {
        "pending": "Pending",
        "running": "Running",
        "completed": "Done",
        "failed": "Failed",
        "skipped": "Skipped",
    }.get(state, state.title())


def _running_candidate_names(run_id: str, entries: dict[str, Any]) -> str:
    running_ids = {candidate_id for candidate_id, item in entries.items() if item.get("state") == "running"}
    if not running_ids:
        return ""
    names = []
    for candidate in load_candidates(run_id):
        candidate_id = candidate["linkedin_profile_id"]
        if candidate_id in running_ids:
            source_row = candidate.get("source_row") or {}
            names.append(candidate.get("candidate_name") or source_row.get("Candidate Name") or candidate_id)
    return ", ".join(names)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    temp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    temp_path.replace(path)


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    temp_path.write_text(text, encoding="utf-8")
    temp_path.replace(path)


@contextmanager
def _locked_run(run_id: str):
    path = run_dir(run_id)
    path.mkdir(parents=True, exist_ok=True)
    lock_path = path / ".progress.lock"
    with lock_path.open("a", encoding="utf-8") as handle:
        if fcntl is not None:
            fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(handle, fcntl.LOCK_UN)


def _read_text_with_retries(path: Path, attempts: int = 3, delay_seconds: float = 0.2) -> str:
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            return path.read_text(encoding="utf-8")
        except (OSError, TimeoutError) as exc:
            last_error = exc
            if attempt < attempts - 1:
                time.sleep(delay_seconds * (attempt + 1))
    if last_error:
        raise last_error
    return path.read_text(encoding="utf-8")
