#!/usr/bin/env python3
"""Normalize glossary terms while preserving raw transcript evidence."""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Any

from common import (
    Cue,
    format_timestamp,
    parse_subtitles,
    read_json,
    render_srt,
    sha256_json,
    update_pipeline_state,
    write_jsonl,
)


AUTHORIZED = {"public", "authenticated", "member_authorized"}


def resolution_key(cue_index: int, occurrence: int, observed: str, canonical: str) -> str:
    return f"{cue_index}|{occurrence}|{observed.casefold()}|{canonical.casefold()}"


def load_term_resolutions(job_dir: Path) -> dict[str, dict[str, Any]]:
    path = job_dir / "terms" / "term_resolutions.json"
    if not path.exists():
        return {}
    payload = read_json(path)
    resolutions = payload.get("resolutions")
    return resolutions if isinstance(resolutions, dict) else {}


def alias_pattern(value: str) -> re.Pattern[str]:
    escaped = re.escape(value)
    if value and all(character.isascii() for character in value) and re.match(r"^\w+$", value):
        escaped = rf"(?<!\w){escaped}(?!\w)"
    return re.compile(escaped, flags=re.IGNORECASE)


def window_text(cues: list[Cue], index: int) -> str:
    start = max(0, index - 1)
    end = min(len(cues), index + 2)
    return " ".join(cue.text for cue in cues[start:end]).casefold()


def normalize_cues(
    cues: list[Cue],
    terms: list[dict[str, Any]],
    resolutions: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[Cue], list[dict[str, Any]]]:
    normalized: list[Cue] = []
    corrections: list[dict[str, Any]] = []
    correction_number = 1
    resolution_map = resolutions or {}

    for cue_position, cue in enumerate(cues):
        text = cue.text
        context = window_text(cues, cue_position)
        for term in terms:
            canonical = term["canonical"]
            keywords = [value.casefold() for value in term.get("context_keywords", []) if value]
            for alias in term.get("aliases", []):
                value = alias.get("value", "")
                mode = alias.get("mode", "contextual")
                if not value:
                    continue
                pattern = alias_pattern(value)
                matches = list(pattern.finditer(text))
                if not matches:
                    continue
                context_hit = bool(keywords) and any(keyword in context for keyword in keywords)
                auto_applied = mode == "safe" or (mode == "contextual" and context_hit)
                auto_reason = "safe_alias" if mode == "safe" else (
                    "context_keyword" if context_hit else "requires_review"
                )
                spans_to_replace: list[tuple[int, int, str]] = []
                for occurrence, match in enumerate(matches):
                    row_id = f"T{correction_number:04d}"
                    key = resolution_key(cue.index, occurrence, match.group(0), canonical)
                    manual = resolution_map.get(key) or resolution_map.get(row_id)
                    resolved = False
                    resolution_decision: str | None = None
                    replacement_text: str | None = None
                    if isinstance(manual, dict) and manual.get("decision") in {"keep", "apply", "replace"}:
                        resolved = True
                        resolution_decision = str(manual["decision"])
                        if resolution_decision == "keep":
                            applied = False
                            reason = "resolved_keep"
                        elif resolution_decision == "replace":
                            applied = True
                            replacement_text = str(manual.get("value") or canonical)
                            reason = "resolved_replace"
                        else:
                            applied = True
                            replacement_text = canonical
                            reason = "resolved_apply"
                    else:
                        applied = auto_applied
                        reason = auto_reason
                        replacement_text = canonical if applied else None

                    row: dict[str, Any] = {
                        "id": row_id,
                        "cue_index": cue.index,
                        "occurrence": occurrence,
                        "start": cue.start,
                        "end": cue.end,
                        "observed": match.group(0),
                        "canonical": canonical,
                        "mode": mode,
                        "applied": applied,
                        "resolved": resolved,
                        "reason": reason,
                        "context_excerpt": context[:500],
                    }
                    if resolved and isinstance(manual, dict):
                        row["resolution"] = resolution_decision
                        if replacement_text is not None:
                            row["replacement"] = replacement_text
                        if manual.get("resolved_by"):
                            row["resolved_by"] = manual["resolved_by"]
                        if manual.get("resolved_at"):
                            row["resolved_at"] = manual["resolved_at"]
                        if manual.get("note"):
                            row["resolution_note"] = manual["note"]
                    corrections.append(row)
                    correction_number += 1
                    if applied and replacement_text is not None:
                        spans_to_replace.append((match.start(), match.end(), replacement_text))

                for start_pos, end_pos, replacement_text in reversed(spans_to_replace):
                    text = text[:start_pos] + replacement_text + text[end_pos:]
        normalized.append(Cue(cue.index, cue.start, cue.end, text))
    return normalized, corrections


def render_ambiguities(rows: list[dict[str, Any]]) -> str:
    pending = [row for row in rows if not row.get("applied") and not row.get("resolved")]
    resolved_rows = [row for row in rows if row.get("resolved")]
    lines = ["# Terminology ambiguities", ""]
    if not pending:
        lines.append("No unresolved terminology candidates.")
    else:
        lines.append("Review these candidates before composing the final note.")
        lines.append("")
        for row in pending:
            timestamp = format_timestamp(row.get("start"), separator=".")
            lines.extend(
                [
                    f"## {row['id']} at {timestamp}",
                    "",
                    f"- Observed: `{row['observed']}`",
                    f"- Candidate: `{row['canonical']}`",
                    f"- Reason: {row['reason']}",
                    f"- Context: {row['context_excerpt']}",
                    "",
                ]
            )
    if resolved_rows:
        lines.extend(["", "## Resolved decisions", ""])
        for row in resolved_rows:
            timestamp = format_timestamp(row.get("start"), separator=".")
            decision = row.get("resolution") or row.get("reason")
            extra = f" -> `{row['replacement']}`" if row.get("replacement") else ""
            note = f" ({row['resolution_note']})" if row.get("resolution_note") else ""
            lines.append(
                f"- {row['id']} at {timestamp}: `{row['observed']}` [{decision}{extra}]"
                f" by {row.get('resolved_by') or 'user'}{note}"
            )
    return "\n".join(lines).rstrip() + "\n"


def normalize_transcript_file(job_dir: Path, input_path: Path, kind: str) -> Path:
    glossary = read_json(job_dir / "terms" / "glossary.json")
    access = read_json(job_dir / "metadata" / "access.json")
    if access.get("status") not in AUTHORIZED:
        raise ValueError("Browser access must be verified before transcript processing")
    if not glossary.get("confirmed"):
        raise ValueError("The glossary must be explicitly confirmed before transcript processing")
    if glossary.get("confirmed_hash") != sha256_json(glossary.get("terms", [])):
        raise ValueError("The glossary changed after confirmation; confirm it again")

    source_text = input_path.read_text(encoding="utf-8-sig")
    cues, is_timed, detected_format = parse_subtitles(source_text, input_path.suffix)
    if not cues:
        raise ValueError(f"No transcript cues were found in {input_path}")
    resolutions = load_term_resolutions(job_dir)
    normalized, corrections = normalize_cues(cues, glossary.get("terms", []), resolutions)

    raw_suffix = {
        "json3": ".json3",
        "vtt": ".vtt",
        "srt": ".srt",
        "text": ".txt",
    }[detected_format]
    normalized_suffix = ".srt" if is_timed else ".txt"
    raw_path = job_dir / "transcript" / f"{kind}_raw{raw_suffix}"
    normalized_path = job_dir / "transcript" / f"{kind}_normalized{normalized_suffix}"
    if input_path.resolve() != raw_path.resolve():
        raw_path.write_text(source_text, encoding="utf-8")
    if is_timed:
        normalized_path.write_text(render_srt(normalized), encoding="utf-8")
    else:
        normalized_path.write_text(
            "\n".join(cue.text for cue in normalized) + "\n", encoding="utf-8"
        )
    write_jsonl(job_dir / "transcript" / "term_corrections.jsonl", corrections)
    (job_dir / "review" / "term_ambiguities.md").write_text(
        render_ambiguities(corrections), encoding="utf-8"
    )
    unresolved = sum(1 for row in corrections if not row.get("applied") and not row.get("resolved"))
    update_pipeline_state(
        job_dir,
        "transcript",
        "needs_review" if unresolved else "complete",
        f"{len(cues)} cues; {unresolved} unresolved term candidates",
    )
    return normalized_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job", type=Path)
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--kind", choices=("subtitle", "asr"), default="asr")
    args = parser.parse_args()

    job_dir = args.job.expanduser().resolve()
    input_path = args.input.expanduser().resolve()
    try:
        normalized_path = normalize_transcript_file(job_dir, input_path, args.kind)
    except (FileNotFoundError, ValueError) as exc:
        parser.error(str(exc))
    print(normalized_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
