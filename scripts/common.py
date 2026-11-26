#!/usr/bin/env python3
"""Shared helpers for the Bili Note V3 command-line tools."""

from __future__ import annotations

import hashlib
import html
import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator
from urllib.parse import parse_qs, urlparse


BVID_RE = re.compile(r"(?i)\b(BV[0-9A-Za-z]{10})\b")
AVID_RE = re.compile(r"(?i)\b(av\d+)\b")
BILIBILI_PART_ID_RE = re.compile(r"^(?P<base>BV[0-9A-Za-z]{10}|av\d+)(?:_p(?P<part>\d+))?$", re.IGNORECASE)
YOUTUBE_ID_RE = re.compile(r"^[0-9A-Za-z_-]{11}$")
SRT_TIME_RE = re.compile(
    r"(?P<start>(?:\d{1,2}:)?\d{2}:\d{2}[,.]\d{3})\s*-->\s*"
    r"(?P<end>(?:\d{1,2}:)?\d{2}:\d{2}[,.]\d{3})"
)
VTT_TIMING_TAG_RE = re.compile(r"<\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3}>")
SUBTITLE_TAG_RE = re.compile(
    r"</?(?:c(?:\.[^>]*)?|v(?:\s+[^>]*)?|i|b|u|s|ruby|rt|lang(?:\s+[^>]*)?|font(?:\s+[^>]*)?)>",
    re.IGNORECASE,
)
ASS_OVERRIDE_RE = re.compile(r"\{\\[^}]+\}")
EVIDENCE_MODE_FULL = "full"
EVIDENCE_MODE_AUDIO_ONLY = "audio_only"
EVIDENCE_MODE_SUBTITLE_ONLY = "subtitle_only"
EVIDENCE_MODES = frozenset(
    {EVIDENCE_MODE_FULL, EVIDENCE_MODE_AUDIO_ONLY, EVIDENCE_MODE_SUBTITLE_ONLY}
)
AUDIO_ONLY_DISCLOSURE = "音频优先整理，未核验画面内容"
SUBTITLE_ONLY_DISCLOSURE = "字幕快速整理，未下载媒体且未核验画面内容"

# Access, source completeness, and browser handoff are deliberately separate
# dimensions.  The legacy ``status`` field remains in job packages for
# compatibility, but new code should use these canonical process states.
ACCESS_STATES = frozenset(
    {
        "unknown",
        "public_verified",
        "auth_required",
        "authenticated",
        "member_authorized",
        "denied",
        "drm_blocked",
    }
)
ACCESS_STATE_ALIASES = {
    "public": "public_verified",
    "public_verified": "public_verified",
    "authenticated": "authenticated",
    "member_authorized": "member_authorized",
    "auth_required": "auth_required",
    "denied": "denied",
    "drm_blocked": "drm_blocked",
    "unknown": "unknown",
}
AUTHORIZED_ACCESS_STATES = frozenset(
    {"public_verified", "authenticated", "member_authorized"}
)
SOURCE_STATES = frozenset(
    {"not_acquired", "complete", "preview_limited", "partial", "unverified", "failed"}
)
HANDOFF_STATES = frozenset(
    {"not_required", "pending", "ready", "unavailable", "failed"}
)
SOURCE_COVERAGE_THRESHOLD = 0.98
SOURCE_COVERAGE_TOLERANCE_SECONDS = 5.0


@dataclass
class Cue:
    index: int
    start: float | None
    end: float | None
    text: str


def evidence_mode(job: dict[str, Any]) -> str:
    """Return the evidence mode, treating schema 2.1 jobs as full-video jobs."""
    mode = str(job.get("policies", {}).get("evidence_mode") or EVIDENCE_MODE_FULL)
    if mode not in EVIDENCE_MODES:
        raise ValueError(f"Unsupported evidence mode: {mode}")
    return mode


def is_audio_only_job(job: dict[str, Any]) -> bool:
    return evidence_mode(job) == EVIDENCE_MODE_AUDIO_ONLY


def is_subtitle_only_job(job: dict[str, Any]) -> bool:
    return evidence_mode(job) == EVIDENCE_MODE_SUBTITLE_ONLY


def is_text_only_job(job: dict[str, Any]) -> bool:
    return evidence_mode(job) in {EVIDENCE_MODE_AUDIO_ONLY, EVIDENCE_MODE_SUBTITLE_ONLY}


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def read_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object: {path}")
    return value


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def canonical_access_state(access: dict[str, Any]) -> str:
    """Return the process-state value, accepting pre-V2 access records."""
    raw = access.get("access_state")
    if raw is None:
        raw = access.get("status")
    return ACCESS_STATE_ALIASES.get(str(raw or "unknown"), "unknown")


def legacy_access_status(access_state: str) -> str:
    """Map a canonical state to the legacy status field used by old scripts."""
    if access_state == "public_verified":
        return "public"
    return access_state


def source_coverage_report(
    declared_duration: float | int | None,
    acquired_duration: float | int | None,
    *,
    threshold: float = SOURCE_COVERAGE_THRESHOLD,
    tolerance_seconds: float = SOURCE_COVERAGE_TOLERANCE_SECONDS,
) -> dict[str, Any]:
    """Compare platform-declared duration with local media duration.

    A subtitle or ASR run over a preview file must never be allowed to masquerade
    as complete source evidence.  The small absolute tolerance handles normal
    container/encoder tail differences while the ratio protects short files.
    """
    try:
        declared = float(declared_duration or 0.0)
    except (TypeError, ValueError):
        declared = 0.0
    try:
        acquired = float(acquired_duration or 0.0)
    except (TypeError, ValueError):
        acquired = 0.0

    declared = max(0.0, declared)
    acquired = max(0.0, acquired)
    if declared <= 0.0 or acquired <= 0.0:
        return {
            "schema_version": "1.0",
            "declared_duration_seconds": round(declared, 3),
            "acquired_duration_seconds": round(acquired, 3),
            "missing_duration_seconds": None,
            "coverage_ratio": None,
            "threshold": threshold,
            "tolerance_seconds": tolerance_seconds,
            "complete": False,
            "state": "unverified",
            "reason": "declared_or_acquired_duration_missing",
        }

    missing = max(0.0, declared - acquired)
    ratio = min(1.0, acquired / declared)
    complete = missing <= tolerance_seconds or ratio >= threshold
    return {
        "schema_version": "1.0",
        "declared_duration_seconds": round(declared, 3),
        "acquired_duration_seconds": round(acquired, 3),
        "missing_duration_seconds": round(missing, 3),
        "coverage_ratio": round(ratio, 4),
        "threshold": threshold,
        "tolerance_seconds": tolerance_seconds,
        "complete": complete,
        "state": "complete" if complete else "preview_limited",
        "reason": "within_tolerance" if complete else "acquired_media_shorter_than_source",
    }


def update_access_record(
    job_dir: Path,
    *,
    access_state: str | None = None,
    source_state: str | None = None,
    handoff_state: str | None = None,
    browser_backend: str | None = None,
    verification: dict[str, Any] | None = None,
    source_coverage: dict[str, Any] | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Update non-secret access dimensions without accepting browser secrets."""
    path = job_dir / "metadata" / "access.json"
    access = read_json(path) if path.exists() else {}
    if access_state is not None:
        if access_state not in ACCESS_STATES:
            raise ValueError(f"Unsupported access state: {access_state}")
        access["access_state"] = access_state
        access["status"] = legacy_access_status(access_state)
        access["entitlement"] = (
            "authorized" if access_state in AUTHORIZED_ACCESS_STATES else "not_authorized"
        )
    if source_state is not None:
        if source_state not in SOURCE_STATES:
            raise ValueError(f"Unsupported source state: {source_state}")
        access["source_state"] = source_state
    if handoff_state is not None:
        if handoff_state not in HANDOFF_STATES:
            raise ValueError(f"Unsupported handoff state: {handoff_state}")
        access["handoff_state"] = handoff_state
    if browser_backend is not None:
        access["browser_backend"] = browser_backend
    if verification is not None:
        access["verification"] = verification
    if source_coverage is not None:
        access["source_coverage"] = source_coverage
    if note is not None:
        access["notes"] = note
    access.setdefault("secrets_stored", False)
    access["updated_at"] = utc_now()
    write_json(path, access)
    return access


def write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def read_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError(f"Expected object at {path}:{line_number}")
            yield value


def sha256_json(value: Any) -> str:
    payload = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def register_managed_file(
    job_dir: Path,
    path: Path,
    *,
    kind: str,
    origin: str,
    cleanup_after_publish: bool = True,
) -> None:
    """Record a job-owned transient file that may be removed after publication."""
    job_dir = job_dir.resolve()
    raw_path = path.expanduser()
    if raw_path.is_symlink():
        raise ValueError(f"Managed media must not be a symlink: {raw_path}")
    path = raw_path.resolve()
    if not path.is_file():
        raise ValueError(f"Managed media must be a regular file: {path}")
    try:
        relative = path.relative_to(job_dir)
    except ValueError as exc:
        raise ValueError(f"Managed media must be inside the job directory: {path}") from exc

    manifest_path = job_dir / "metadata" / "media_manifest.json"
    manifest = (
        read_json(manifest_path)
        if manifest_path.exists()
        else {"schema_version": "1.0", "files": []}
    )
    files = manifest.setdefault("files", [])
    relative_text = relative.as_posix()
    row = next((item for item in files if item.get("path") == relative_text), None)
    value = {
        "path": relative_text,
        "kind": kind,
        "origin": origin,
        "managed": True,
        "cleanup_after_publish": cleanup_after_publish,
        "status": "present",
        "size": path.stat().st_size,
        "registered_at": utc_now(),
    }
    if row is None:
        files.append(value)
    else:
        row.update(value)
    manifest["updated_at"] = utc_now()
    write_json(manifest_path, manifest)


def extract_bvid(value: str) -> str:
    match = BVID_RE.search(value)
    if not match:
        raise ValueError("A Bilibili BV id was not found in the supplied URL or id")
    return match.group(1)


def extract_avid(value: str) -> str:
    match = AVID_RE.search(value)
    if not match:
        raise ValueError("A Bilibili av id was not found in the supplied URL or id")
    return match.group(1).lower()


def extract_bilibili_part(value: str) -> int | None:
    parsed = urlparse(value)
    part_values = parse_qs(parsed.query).get("p") or []
    for raw in part_values:
        if raw.isdigit() and int(raw) > 0:
            return int(raw)
    return None


def is_bilibili_short_url(value: str) -> bool:
    parsed = urlparse(value.strip())
    host = (parsed.hostname or "").lower()
    if host not in {"b23.tv", "www.b23.tv"}:
        return False
    return BVID_RE.search(value) is None and AVID_RE.search(value) is None


def resolve_bilibili_short_url(url: str) -> str:
    """Resolve a b23.tv short link to its canonical Bilibili video URL via yt-dlp."""
    yt_dlp_bin = shutil.which("yt-dlp")
    if not yt_dlp_bin:
        raise RuntimeError("yt-dlp is required to resolve Bilibili b23.tv short URLs")
    completed = subprocess.run(
        [
            yt_dlp_bin,
            "--ignore-config",
            "--no-cookies",
            "--no-cookies-from-browser",
            "--no-playlist",
            "--skip-download",
            "--no-warnings",
            "--print",
            "webpage_url",
            url,
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "yt-dlp failed").strip()[-1200:]
        raise RuntimeError(f"Failed to resolve short URL with yt-dlp: {detail}")
    lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError("yt-dlp did not return a resolved webpage_url for the short link")
    return lines[0]


def validate_bilibili_source(value: str) -> tuple[str, str]:
    raw = value.strip()
    bv_match = BVID_RE.search(raw)
    av_match = AVID_RE.search(raw) if bv_match is None else None
    if bv_match is not None:
        source_id = bv_match.group(1)
        if raw.lower().startswith("bv"):
            return source_id, f"https://www.bilibili.com/video/{source_id}/"
    elif av_match is not None:
        source_id = av_match.group(1).lower()
        if raw.lower().startswith("av"):
            return source_id, f"https://www.bilibili.com/video/{source_id}/"
    else:
        if is_bilibili_short_url(raw):
            raise ValueError(
                "Bilibili short URL (b23.tv) contains no BV/av id; resolve it via resolve_video_source first"
            )
        raise ValueError("A Bilibili BV or av id was not found in the supplied URL or id")

    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if host not in {"bilibili.com", "www.bilibili.com", "b23.tv", "www.b23.tv"} and not host.endswith(
        ".bilibili.com"
    ):
        raise ValueError(f"Unsupported source host: {host or '(missing)'}")
    return source_id, raw


def bilibili_source_id_matches(
    expected_id: str,
    actual_id: str,
    *,
    source_url: str = "",
    payload_aid: Any = None,
) -> bool:
    """Match Bilibili yt-dlp ids including multi-part `_pN` suffixes and av->BV."""
    expected = expected_id.strip()
    actual = actual_id.strip()
    if not expected or not actual:
        return False
    if actual == expected:
        return True

    match = BILIBILI_PART_ID_RE.fullmatch(actual)
    if not match:
        return False
    actual_base = match.group("base")
    actual_part = int(match.group("part")) if match.group("part") else None
    expected_part = extract_bilibili_part(source_url) if source_url else None
    if expected_part is not None and actual_part is not None and actual_part != expected_part:
        return False

    if actual_base.casefold() == expected.casefold():
        return True

    # When initialized from an av number, yt-dlp returns the canonical BV id
    # (and optionally `_pN` for multi-part videos).
    if expected.lower().startswith("av") and BVID_RE.fullmatch(actual_base):
        if payload_aid is not None:
            return f"av{payload_aid}" == expected.lower()
        return True
    return False


def extract_youtube_id(value: str) -> str:
    raw = value.strip()
    if YOUTUBE_ID_RE.fullmatch(raw):
        return raw

    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if host in {"youtu.be", "www.youtu.be"}:
        candidate = parsed.path.strip("/").split("/", 1)[0]
    elif host in {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}:
        parts = [part for part in parsed.path.split("/") if part]
        if parsed.path.rstrip("/") == "/watch":
            candidate = (parse_qs(parsed.query).get("v") or [""])[0]
        elif len(parts) == 2 and parts[0] in {"shorts", "live", "embed"}:
            candidate = parts[1]
        else:
            candidate = ""
    else:
        raise ValueError(f"Unsupported source host: {host or '(missing)'}")

    if not YOUTUBE_ID_RE.fullmatch(candidate):
        raise ValueError("A valid YouTube video id was not found in the supplied URL or id")
    return candidate


def validate_youtube_source(value: str) -> tuple[str, str]:
    video_id = extract_youtube_id(value)
    return video_id, f"https://www.youtube.com/watch?v={video_id}"


def validate_video_source(value: str) -> tuple[str, str, str]:
    """Return platform, stable source id, and a canonical single-video URL."""
    raw = value.strip()
    if BVID_RE.fullmatch(raw) or AVID_RE.fullmatch(raw):
        source_id, url = validate_bilibili_source(raw)
        return "bilibili", source_id, url
    if YOUTUBE_ID_RE.fullmatch(raw):
        source_id, url = validate_youtube_source(raw)
        return "youtube", source_id, url

    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if host in {"bilibili.com", "www.bilibili.com", "b23.tv", "www.b23.tv"} or host.endswith(
        ".bilibili.com"
    ):
        source_id, url = validate_bilibili_source(raw)
        return "bilibili", source_id, url
    if host in {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "www.youtu.be",
    }:
        source_id, url = validate_youtube_source(raw)
        return "youtube", source_id, url
    raise ValueError(f"Unsupported source host: {host or '(missing)'}")


def resolve_video_source(value: str) -> tuple[str, str, str]:
    """Validate a source URL/id, resolving b23.tv short links via yt-dlp when needed."""
    raw = value.strip()
    if is_bilibili_short_url(raw):
        resolved = resolve_bilibili_short_url(raw)
        return validate_video_source(resolved)
    return validate_video_source(raw)


def job_source_identity(
    job: dict[str, Any], metadata: dict[str, Any] | None = None
) -> tuple[str, str]:
    source = job.get("source", {})
    platform_name = str(source.get("platform") or "bilibili").strip().lower()
    source_id = str(
        source.get("id")
        or source.get("bvid")
        or (metadata or {}).get("id")
        or ""
    ).strip()
    if platform_name not in {"bilibili", "youtube"}:
        raise ValueError(f"Unsupported source platform: {platform_name or '(missing)'}")
    if not source_id:
        raise ValueError("Job source is missing a stable source id")
    return platform_name, source_id


def parse_timestamp(value: str) -> float:
    parts = value.replace(",", ".").split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    raise ValueError(f"Invalid subtitle timestamp: {value!r}")


def format_timestamp(seconds: float | None, separator: str = ",") -> str:
    if seconds is None:
        return "00:00:00,000"
    milliseconds = max(0, round(seconds * 1000))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    whole_seconds, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{whole_seconds:02d}{separator}{millis:03d}"


def clean_subtitle_line(line: str) -> str:
    """Strip WebVTT/SRT inline timing and styling tags and decode HTML entities."""
    cleaned = line.replace("\ufeff", "").replace("\u200b", "")
    cleaned = VTT_TIMING_TAG_RE.sub("", cleaned)
    cleaned = SUBTITLE_TAG_RE.sub("", cleaned)
    cleaned = ASS_OVERRIDE_RE.sub("", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = cleaned.replace("\u00a0", " ")
    return re.sub(r"[ \t]+", " ", cleaned).strip()


def _is_vtt_non_cue_block_header(line: str) -> bool:
    stripped = line.strip()
    return (
        stripped == "WEBVTT"
        or stripped.startswith("WEBVTT ")
        or stripped.startswith("WEBVTT\t")
        or stripped == "NOTE"
        or stripped.startswith("NOTE ")
        or stripped.startswith("NOTE\t")
        or stripped == "STYLE"
        or stripped == "REGION"
    )


def deduplicate_subtitle_cues(
    raw_cues: list[tuple[int, float, float, list[str]]],
    *,
    contiguous_gap_seconds: float = 0.5,
) -> list[Cue]:
    """Remove YouTube-style roll-up duplicate lines across adjacent cues."""
    emitted: list[Cue] = []
    prev_raw_lines: list[str] = []
    prev_raw_end: float | None = None
    deduplicated_any = False

    for raw_index, start, end, lines in raw_cues:
        if not lines:
            continue
        contiguous = prev_raw_end is not None and start <= prev_raw_end + contiguous_gap_seconds
        new_lines = lines
        if contiguous and prev_raw_lines:
            max_overlap = min(len(prev_raw_lines), len(lines))
            overlap = 0
            for size in range(max_overlap, 0, -1):
                if prev_raw_lines[-size:] == lines[:size]:
                    overlap = size
                    break
            if overlap:
                new_lines = lines[overlap:]
                deduplicated_any = True

        prev_raw_lines = lines
        prev_raw_end = end

        if not new_lines:
            deduplicated_any = True
            continue

        text = "\n".join(new_lines)
        # Collapse progressive single-line roll-up expansions (e.g. "so" -> "so today")
        # when timestamps overlap or are tightly adjacent after a brief partial cue.
        if (
            emitted
            and len(new_lines) == 1
            and emitted[-1].start is not None
            and emitted[-1].end is not None
            and start <= emitted[-1].end + 0.05
            and text.startswith(emitted[-1].text)
            and text != emitted[-1].text
            and (start < emitted[-1].end or (emitted[-1].end - emitted[-1].start) <= 0.5)
        ):
            emitted[-1] = Cue(
                index=emitted[-1].index,
                start=emitted[-1].start,
                end=max(emitted[-1].end, end),
                text=text,
            )
            deduplicated_any = True
            continue

        cue_index = len(emitted) + 1 if deduplicated_any else raw_index
        emitted.append(Cue(index=cue_index, start=start, end=end, text=text))

    if deduplicated_any:
        for idx, cue in enumerate(emitted, start=1):
            cue.index = idx
    return emitted


def parse_srt(text: str, *, deduplicate: bool = True) -> list[Cue]:
    """Parse SRT or WebVTT cues, stripping inline tags and roll-up duplicates."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    if not normalized.strip():
        return []

    lines = normalized.splitlines()
    raw_cues: list[tuple[int, float, float, list[str]]] = []
    index = 0
    total = len(lines)
    current_index: int | None = None
    current_start: float | None = None
    current_end: float | None = None
    current_lines: list[str] = []
    seen_blank_since_text = True
    in_ignored_block = False

    def flush_current() -> None:
        nonlocal current_index, current_start, current_end, current_lines
        if current_start is not None and current_end is not None:
            cleaned_lines = [
                cleaned
                for cleaned in (clean_subtitle_line(item) for item in current_lines)
                if cleaned
            ]
            if cleaned_lines:
                raw_cues.append(
                    (
                        current_index if current_index is not None else len(raw_cues) + 1,
                        current_start,
                        current_end,
                        cleaned_lines,
                    )
                )
        current_index = None
        current_start = None
        current_end = None
        current_lines = []

    while index < total:
        raw_line = lines[index].strip("\ufeff")
        stripped = raw_line.strip()
        if not stripped:
            # YouTube VTT often inserts a space-only line INSIDE a cue between
            # the timestamp and caption text; only truly empty lines reset blocks.
            if raw_line == "":
                seen_blank_since_text = True
                in_ignored_block = False
            index += 1
            continue

        time_match = SRT_TIME_RE.search(stripped)
        if time_match:
            flush_current()
            in_ignored_block = False
            current_index = len(raw_cues) + 1
            current_start = parse_timestamp(time_match.group("start"))
            current_end = parse_timestamp(time_match.group("end"))
            current_lines = []
            seen_blank_since_text = False
            index += 1
            continue

        next_is_time = index + 1 < total and bool(SRT_TIME_RE.search(lines[index + 1]))
        if next_is_time and (stripped.isdigit() or seen_blank_since_text or current_start is None):
            flush_current()
            in_ignored_block = False
            next_match = SRT_TIME_RE.search(lines[index + 1])
            assert next_match is not None
            try:
                current_index = int(stripped)
            except ValueError:
                current_index = len(raw_cues) + 1
            current_start = parse_timestamp(next_match.group("start"))
            current_end = parse_timestamp(next_match.group("end"))
            current_lines = []
            seen_blank_since_text = False
            index += 2
            continue

        if (seen_blank_since_text or current_start is None) and _is_vtt_non_cue_block_header(
            stripped
        ):
            flush_current()
            in_ignored_block = True
            seen_blank_since_text = False
            index += 1
            continue

        if in_ignored_block or current_start is None:
            index += 1
            continue

        current_lines.append(raw_line)
        seen_blank_since_text = False
        index += 1

    flush_current()
    if deduplicate:
        return deduplicate_subtitle_cues(raw_cues)
    return [
        Cue(index=cue_idx, start=start, end=end, text="\n".join(cue_lines))
        for cue_idx, start, end, cue_lines in raw_cues
    ]


def parse_json3(text: str, *, deduplicate: bool = True) -> list[Cue]:
    """Parse YouTube json3 timed-text subtitles into clean sequential cues."""
    payload = json.loads(text.lstrip("\ufeff"))
    if not isinstance(payload, dict) or not isinstance(payload.get("events"), list):
        raise ValueError("Input is not a valid YouTube json3 subtitle document")

    parsed_events: list[tuple[float, float | None, list[str]]] = []
    for event in payload["events"]:
        if not isinstance(event, dict):
            continue
        segs = event.get("segs")
        if not isinstance(segs, list) or not segs:
            continue
        t_start_ms = event.get("tStartMs")
        if t_start_ms is None:
            continue
        try:
            base_start_ms = float(t_start_ms)
        except (TypeError, ValueError):
            continue

        raw_parts: list[str] = []
        first_offset_ms: float | None = None
        last_offset_ms: float | None = None
        for seg in segs:
            if not isinstance(seg, dict):
                continue
            piece = str(seg.get("utf8") or "")
            raw_parts.append(piece)
            if piece.strip():
                offset = seg.get("tOffsetMs")
                try:
                    offset_val = float(offset) if offset is not None else 0.0
                except (TypeError, ValueError):
                    offset_val = 0.0
                if first_offset_ms is None:
                    first_offset_ms = offset_val
                last_offset_ms = offset_val

        joined = "".join(raw_parts)
        cue_lines = [
            cleaned
            for cleaned in (clean_subtitle_line(line) for line in joined.splitlines())
            if cleaned
        ]
        if not cue_lines:
            continue

        start_ms = base_start_ms + (first_offset_ms or 0.0)
        d_duration = event.get("dDurationMs")
        end_ms: float | None = None
        if d_duration is not None:
            try:
                dur_val = float(d_duration)
                if dur_val > 0:
                    end_ms = base_start_ms + dur_val
            except (TypeError, ValueError):
                end_ms = None
        if end_ms is None and last_offset_ms is not None and last_offset_ms > (first_offset_ms or 0.0):
            end_ms = base_start_ms + last_offset_ms + 300.0
        parsed_events.append(
            (start_ms / 1000.0, end_ms / 1000.0 if end_ms is not None else None, cue_lines)
        )

    raw_cues: list[tuple[int, float, float, list[str]]] = []
    for idx, (start, end, cue_lines) in enumerate(parsed_events):
        next_start = parsed_events[idx + 1][0] if idx + 1 < len(parsed_events) else None
        if end is None:
            end = next_start if (next_start is not None and next_start > start) else start + 2.0
        elif next_start is not None and next_start > start and end > next_start:
            # YouTube json3 dDurationMs is visual display persistence and often
            # overlaps the next caption event by several seconds.
            end = next_start
        if end <= start:
            end = start + 0.05
        raw_cues.append((idx + 1, round(start, 3), round(end, 3), cue_lines))

    if deduplicate:
        return deduplicate_subtitle_cues(raw_cues)
    return [
        Cue(index=cue_idx, start=start, end=end, text="\n".join(cue_lines))
        for cue_idx, start, end, cue_lines in raw_cues
    ]


def parse_subtitles(text: str, suffix: str = "") -> tuple[list[Cue], bool, str]:
    """Parse json3, WebVTT, SRT, or plain text transcript input.

    Returns ``(cues, is_timed, detected_format)`` where ``detected_format`` is
    one of ``"json3"``, ``"vtt"``, ``"srt"``, or ``"text"``.
    """
    ext = (suffix or "").lower()
    stripped = text.lstrip("\ufeff").lstrip()
    if ext in {".json3", ".json"} or stripped.startswith("{"):
        try:
            cues = parse_json3(text)
            return cues, True, "json3"
        except (ValueError, json.JSONDecodeError):
            if ext == ".json3":
                raise
    if ext == ".vtt" or stripped.startswith("WEBVTT"):
        return parse_srt(text), True, "vtt"
    if ext == ".srt" or "-->" in text:
        return parse_srt(text), True, "srt"
    return parse_text_lines(text), False, "text"


def parse_text_lines(text: str) -> list[Cue]:
    return [
        Cue(index=index, start=None, end=None, text=line.strip())
        for index, line in enumerate(text.splitlines(), start=1)
        if line.strip()
    ]


def render_srt(cues: Iterable[Cue]) -> str:
    blocks: list[str] = []
    for index, cue in enumerate(cues, start=1):
        blocks.append(
            f"{index}\n{format_timestamp(cue.start)} --> {format_timestamp(cue.end)}\n{cue.text}"
        )
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def update_pipeline_state(job_dir: Path, phase: str, status: str, detail: str = "") -> None:
    path = job_dir / "metadata" / "pipeline_state.json"
    state = read_json(path)
    phases = state.setdefault("phases", {})
    phases[phase] = {"status": status, "detail": detail, "updated_at": utc_now()}
    state["updated_at"] = utc_now()
    write_json(path, state)
