#!/usr/bin/env python3
"""Run Qwen3-ASR locally with VAD/silence chunking and optional forced alignment."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import tempfile
from pathlib import Path
from typing import Any


DEFAULT_MODEL = "Qwen/Qwen3-ASR-0.6B"
DEFAULT_FORCED_ALIGNER = "Qwen/Qwen3-ForcedAligner-0.6B"
MAX_FORCE_ALIGN_SECONDS = 180.0
VAD_FRAME_MS = 30.0
MIN_SPLIT_PAUSE_SECONDS = 0.25
SPEECH_PAD_SECONDS = 0.2
DEFAULT_SILENCE_THRESHOLD_DB = -40.0
DEFAULT_MIN_SILENCE_SECONDS = 1.5
DEFAULT_MAX_CUE_SECONDS = 10.0
DEFAULT_PAUSE_SPLIT_SECONDS = 0.8
DEFAULT_MAX_CUE_CHARS = 80

NON_FAILURE_CHUNK_STATUSES = frozenset({"complete", "silence", "no_speech"})
SILENCE_CHUNK_STATUSES = frozenset({"silence", "no_speech"})

STRONG_SENTENCE_ENDINGS = frozenset("。！？!?；;")
SOFT_CLAUSE_PUNCTUATION = frozenset("，、：:,")
OPENING_PUNCTUATION = frozenset("([（【《“‘\"'「『")
COMMON_ABBREVIATIONS = frozenset(
    {
        "mr",
        "mrs",
        "ms",
        "dr",
        "prof",
        "sr",
        "jr",
        "st",
        "vs",
        "etc",
        "eg",
        "ie",
        "e.g",
        "i.e",
        "fig",
        "no",
        "vol",
        "al",
    }
)


def value_from(value: Any, key: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(key, default)
    return getattr(value, key, default)


def resolve_device_map(torch: Any, requested: str) -> str:
    if requested != "auto":
        return requested
    if torch.cuda.is_available():
        return "cuda:0"
    mps = getattr(getattr(torch, "backends", None), "mps", None)
    if mps is not None and mps.is_available():
        return "mps"
    return "cpu"


def resolve_dtype(torch: Any, requested: str, device_map: str) -> Any:
    if requested == "auto":
        if device_map.startswith("cuda"):
            return torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
        return torch.float32
    mapping = {
        "bfloat16": torch.bfloat16,
        "bf16": torch.bfloat16,
        "float16": torch.float16,
        "fp16": torch.float16,
        "float32": torch.float32,
        "fp32": torch.float32,
    }
    if requested not in mapping:
        raise ValueError(f"Unsupported dtype: {requested}")
    return mapping[requested]


def normalize_language(value: str) -> str | None:
    key = (value or "").strip().lower()
    if key in {"", "auto", "automatic", "detect"}:
        return None
    if key in {"zh", "zh-cn", "zh_cn", "cn", "chinese", "mandarin"}:
        return "Chinese"
    if key in {"en", "english"}:
        return "English"
    return value


def normalize_forced_aligner(value: str | None) -> str | None:
    raw = (value or "").strip()
    if raw.lower() in {"", "none", "off", "false", "disabled"}:
        return None
    return raw


def _extract_time_stamps(raw: Any) -> list[dict[str, Any]]:
    """Convert Qwen3 ForcedAlignResult or list of dicts into plain token dicts."""
    if raw is None:
        return []
    items = getattr(raw, "items", raw)
    if not isinstance(items, (list, tuple)):
        try:
            items = list(items)
        except TypeError:
            return []
    tokens: list[dict[str, Any]] = []
    for entry in items:
        text = str(value_from(entry, "text", "") or "").strip()
        if not text:
            continue
        start = value_from(entry, "start_time", None)
        if start is None:
            start = value_from(entry, "start", 0.0)
        end = value_from(entry, "end_time", None)
        if end is None:
            end = value_from(entry, "end", start)
        try:
            start_f = float(start)
            end_f = float(end)
        except (TypeError, ValueError):
            continue
        if end_f < start_f:
            end_f = start_f
        tokens.append({"text": text, "start_time": start_f, "end_time": end_f})
    return tokens


def transcribe_one(
    model: Any,
    audio: Path,
    language: str | None,
    context: str,
    *,
    return_time_stamps: bool = False,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "audio": str(audio),
        "language": language,
        "context": context,
    }
    alignment_status = "disabled"
    if return_time_stamps:
        kwargs["return_time_stamps"] = True
        try:
            result = model.transcribe(**kwargs)
            alignment_status = "aligned"
        except (TypeError, ValueError, ImportError, RuntimeError):
            # Fall back to transcription without forced alignment if the model
            # wrapper or detected language does not support forced alignment.
            kwargs.pop("return_time_stamps", None)
            result = model.transcribe(**kwargs)
            alignment_status = "fallback"
    else:
        result = model.transcribe(**kwargs)

    first = result[0] if isinstance(result, list) and result else result
    raw_stamps = value_from(first, "time_stamps", None)
    time_stamps = _extract_time_stamps(raw_stamps)
    if return_time_stamps and alignment_status == "aligned" and not time_stamps:
        alignment_status = "none"
    return {
        "language": value_from(first, "language", language or ""),
        "text": str(value_from(first, "text", "") or "").strip(),
        "time_stamps": time_stamps,
        "alignment_status": alignment_status,
    }


def trim_boundary_overlap(previous: str, current: str, maximum: int = 80) -> str:
    """Remove a repeated suffix/prefix caused by overlapping ASR chunks."""
    left = " ".join(previous.split())
    right = " ".join(current.split())
    limit = min(len(left), len(right), maximum)
    for size in range(limit, 1, -1):
        if left[-size:] == right[:size]:
            return right[size:].lstrip()
    return right


def _percentile(sorted_values: list[float], fraction: float) -> float:
    if not sorted_values:
        return 0.0
    pos = max(0, min(len(sorted_values) - 1, int(round((len(sorted_values) - 1) * fraction))))
    return sorted_values[pos]


def frame_rms_envelope(
    data: Any, sample_rate: int, frame_ms: float = VAD_FRAME_MS
) -> tuple[list[float], int, int]:
    """Compute per-frame RMS energy without requiring numpy at import time."""
    frame_samples = max(1, int(round(sample_rate * frame_ms / 1000.0)))
    if hasattr(data, "ndim") and hasattr(data, "shape"):
        import numpy as np

        arr = np.asarray(data, dtype=np.float32)
        if arr.ndim > 1:
            arr = np.mean(arr, axis=-1, dtype=np.float32)
        total_samples = int(arr.shape[0])
        if total_samples == 0:
            return [], frame_samples, 0
        remainder = total_samples % frame_samples
        if remainder:
            pad = frame_samples - remainder
            padded = np.pad(arr, (0, pad), mode="constant", constant_values=0.0)
        else:
            padded = arr
        frames = padded.reshape(-1, frame_samples)
        rms = np.sqrt(np.mean(frames * frames, axis=1))
        return [float(value) for value in rms.tolist()], frame_samples, total_samples

    total_samples = len(data)
    if total_samples == 0:
        return [], frame_samples, 0
    rms_values: list[float] = []
    for offset in range(0, total_samples, frame_samples):
        chunk = data[offset : offset + frame_samples]
        total_sq = 0.0
        for sample in chunk:
            if isinstance(sample, (list, tuple)):
                val = sum(float(v) for v in sample) / max(1, len(sample))
            else:
                val = float(sample)
            total_sq += val * val
        rms_values.append(math.sqrt(total_sq / max(1, len(chunk))))
    return rms_values, frame_samples, total_samples


def compute_effective_silence_threshold(
    rms_values: list[float], silence_threshold_db: float = DEFAULT_SILENCE_THRESHOLD_DB
) -> float:
    """Adapt the RMS silence threshold conservatively to recording level/noise floor."""
    base = 10.0 ** (silence_threshold_db / 20.0)
    if not rms_values:
        return base
    ordered = sorted(rms_values)
    p10 = _percentile(ordered, 0.10)
    p90 = _percentile(ordered, 0.90)
    p95 = _percentile(ordered, 0.95)
    if p95 < 1e-4:
        return max(base, 1e-4)
    threshold = base
    if p90 > 0.0 and threshold > p90 * 0.4:
        threshold = max(1e-4, p90 * 0.2)
    if p10 > threshold and p90 > p10 * 3.0:
        threshold = min(p10 * 1.8, p90 * 0.25)
    return threshold


def _silent_frame_runs(is_silent: list[bool]) -> list[tuple[int, int]]:
    runs: list[tuple[int, int]] = []
    start: int | None = None
    for idx, silent in enumerate(is_silent):
        if silent and start is None:
            start = idx
        elif not silent and start is not None:
            runs.append((start, idx))
            start = None
    if start is not None:
        runs.append((start, len(is_silent)))
    return runs


def _find_speech_split_sample(
    rms_values: list[float],
    is_silent: list[bool],
    frame_samples: int,
    sample_rate: int,
    cursor_sample: int,
    region_end_sample: int,
    max_samples: int,
    split_pause_seconds: float,
) -> tuple[int, bool]:
    """Choose a chunk boundary inside a long active speech region.

    Prefers the midpoint of a detected silence pause; falls back to the
    lowest-energy 150ms trough near ``max_samples`` when speech/BGM is nonstop.
    """
    num_frames = len(rms_values)
    frame_sec = frame_samples / float(sample_rate)
    min_chunk_samples = max(frame_samples, int(sample_rate * 1.0), int(max_samples * 0.4))
    min_split_sample = min(region_end_sample, cursor_sample + min_chunk_samples)
    max_split_sample = min(region_end_sample, cursor_sample + max_samples)
    min_frame = max(0, min(num_frames, min_split_sample // frame_samples))
    max_frame = max(min_frame + 1, min(num_frames, max_split_sample // frame_samples))

    # 1. Prefer an actual silence pause >= split_pause_seconds inside the window.
    min_pause_frames = max(1, int(round(split_pause_seconds / frame_sec)))
    best_pause_frame: int | None = None
    best_pause_score = -1.0
    span_frames = max(1, max_frame - min_frame)
    for run_start, run_end in _silent_frame_runs(is_silent[min_frame:max_frame]):
        length = run_end - run_start
        if length < min_pause_frames:
            continue
        abs_start = min_frame + run_start
        abs_end = min_frame + run_end
        mid = (abs_start + abs_end) // 2
        position_ratio = (mid - min_frame) / float(span_frames)
        score = (length * frame_sec) * (0.5 + 0.5 * position_ratio)
        if score > best_pause_score:
            best_pause_score = score
            best_pause_frame = mid

    if best_pause_frame is not None:
        split_sample = max(cursor_sample + frame_samples, min(region_end_sample, best_pause_frame * frame_samples))
        return split_sample, True

    # 2. Fallback: pick the lowest-energy sliding window (~150ms) near max_frame.
    search_back_frames = max(1, int(round(5.0 / frame_sec)))
    energy_start = max(min_frame, max_frame - search_back_frames)
    window = max(1, min(5, max_frame - energy_start))
    best_frame = max_frame
    best_energy = float("inf")
    for idx in range(energy_start, max_frame - window + 1):
        energy = sum(rms_values[idx : idx + window]) / float(window)
        if energy < best_energy:
            best_energy = energy
            best_frame = idx + window // 2
    split_sample = max(cursor_sample + frame_samples, min(region_end_sample, best_frame * frame_samples))
    return split_sample, False


def plan_audio_chunks(
    data: Any,
    sample_rate: int,
    *,
    max_chunk_seconds: float = 30.0,
    silence_threshold_db: float = DEFAULT_SILENCE_THRESHOLD_DB,
    min_silence_seconds: float = DEFAULT_MIN_SILENCE_SECONDS,
    split_pause_seconds: float = MIN_SPLIT_PAUSE_SECONDS,
    pad_seconds: float = SPEECH_PAD_SECONDS,
    use_vad: bool = True,
) -> list[dict[str, Any]]:
    """Partition audio into contiguous speech and silence spans covering [0, duration]."""
    rms_values, frame_samples, total_samples = frame_rms_envelope(data, sample_rate)
    if total_samples <= 0 or sample_rate <= 0:
        return []

    def make_entry(
        kind: str,
        start_sample: int,
        end_sample: int,
        *,
        cut_left_at_silence: bool,
        cut_right_at_silence: bool,
    ) -> dict[str, Any]:
        return {
            "kind": kind,
            "start_sample": int(start_sample),
            "end_sample": int(end_sample),
            "start": round(start_sample / float(sample_rate), 3),
            "end": round(end_sample / float(sample_rate), 3),
            "cut_left_at_silence": cut_left_at_silence,
            "cut_right_at_silence": cut_right_at_silence,
        }

    if not use_vad:
        if max_chunk_seconds <= 0 or total_samples <= int(round(max_chunk_seconds * sample_rate * 1.2)):
            return [
                make_entry(
                    "speech",
                    0,
                    total_samples,
                    cut_left_at_silence=True,
                    cut_right_at_silence=True,
                )
            ]
        chunk_size = max(1, int(round(sample_rate * max_chunk_seconds)))
        entries: list[dict[str, Any]] = []
        for start in range(0, total_samples, chunk_size):
            end = min(start + chunk_size, total_samples)
            entries.append(
                make_entry(
                    "speech",
                    start,
                    end,
                    cut_left_at_silence=(start == 0),
                    cut_right_at_silence=(end == total_samples),
                )
            )
        return entries

    threshold = compute_effective_silence_threshold(rms_values, silence_threshold_db)
    is_silent = [value < threshold for value in rms_values]
    if all(is_silent):
        return [
            make_entry(
                "silence",
                0,
                total_samples,
                cut_left_at_silence=True,
                cut_right_at_silence=True,
            )
        ]

    num_frames = len(rms_values)
    frame_sec = frame_samples / float(sample_rate)
    min_silence_frames = max(1, int(round(min_silence_seconds / frame_sec)))
    pad_frames = max(0, int(round(pad_seconds / frame_sec)))
    min_kept_silence_frames = max(1, int(round(max(0.5, min_silence_seconds - 2.0 * pad_seconds) / frame_sec)))

    kept_silences: list[tuple[int, int]] = []
    for run_start, run_end in _silent_frame_runs(is_silent):
        if run_end - run_start < min_silence_frames:
            continue
        adj_start = run_start + pad_frames if run_start > 0 else 0
        adj_end = run_end - pad_frames if run_end < num_frames else num_frames
        if adj_end - adj_start < min_kept_silence_frames:
            continue
        start_sample = max(0, min(total_samples, adj_start * frame_samples))
        end_sample = total_samples if adj_end >= num_frames else min(total_samples, adj_end * frame_samples)
        if end_sample > start_sample:
            kept_silences.append((start_sample, end_sample))

    # Build alternating [0, total_samples] regions of silence and active speech.
    coarse_regions: list[tuple[str, int, int]] = []
    pos = 0
    for sil_start, sil_end in kept_silences:
        if sil_start > pos:
            coarse_regions.append(("speech", pos, sil_start))
        coarse_regions.append(("silence", sil_start, sil_end))
        pos = sil_end
    if pos < total_samples:
        coarse_regions.append(("speech", pos, total_samples))

    # Split long speech regions at silence pauses or lowest-energy troughs.
    max_samples = int(round(max_chunk_seconds * sample_rate)) if max_chunk_seconds > 0 else 0
    min_tail_samples = int(round(0.75 * sample_rate))
    plan: list[dict[str, Any]] = []
    for kind, reg_start, reg_end in coarse_regions:
        if kind == "silence" or max_samples <= 0 or (reg_end - reg_start) <= max_samples:
            plan.append(
                make_entry(
                    kind,
                    reg_start,
                    reg_end,
                    cut_left_at_silence=True,
                    cut_right_at_silence=True,
                )
            )
            continue

        cursor = reg_start
        left_silent = True
        while (reg_end - cursor) > max_samples:
            if (reg_end - cursor) <= int(max_samples * 1.15) and (reg_end - (cursor + max_samples)) < min_tail_samples:
                break
            split_sample, right_silent = _find_speech_split_sample(
                rms_values,
                is_silent,
                frame_samples,
                sample_rate,
                cursor,
                reg_end,
                max_samples,
                split_pause_seconds,
            )
            if (reg_end - split_sample) < min_tail_samples:
                if (reg_end - cursor) <= int(max_samples * 1.15):
                    break
                split_sample = max(cursor + frame_samples, reg_end - min_tail_samples)
                right_silent = False
            plan.append(
                make_entry(
                    "speech",
                    cursor,
                    split_sample,
                    cut_left_at_silence=left_silent,
                    cut_right_at_silence=right_silent,
                )
            )
            cursor = split_sample
            left_silent = right_silent

        if cursor < reg_end:
            plan.append(
                make_entry(
                    "speech",
                    cursor,
                    reg_end,
                    cut_left_at_silence=left_silent,
                    cut_right_at_silence=True,
                )
            )
    return plan


def _is_cjk_char(ch: str) -> bool:
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0x3040 <= code <= 0x30FF
        or 0xAC00 <= code <= 0xD7AF
    )


def _join_tokens_fallback(tokens: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for tok in tokens:
        piece = str(tok.get("text") or "").strip()
        if not piece:
            continue
        if not parts:
            parts.append(piece)
            continue
        prev_last = parts[-1][-1]
        cur_first = piece[0]
        if _is_cjk_char(prev_last) and _is_cjk_char(cur_first):
            parts.append(piece)
        else:
            parts.append(" " + piece)
    return "".join(parts).strip()


def _is_sentence_boundary(
    token_text: str, trailing_text: str, at_text_end: bool, next_starts_with_space: bool
) -> bool:
    stripped_trail = trailing_text.rstrip()
    if not stripped_trail:
        return False
    # Inspect the last punctuation character ignoring closing quotes/brackets.
    core = stripped_trail.rstrip("\"'”’）)]】》」』")
    if not core:
        return False
    last_char = core[-1]
    if last_char in STRONG_SENTENCE_ENDINGS:
        return True
    if last_char == ".":
        # Avoid splitting on decimals (3.14), version numbers (v3.0), or abbreviations (Dr.).
        if not (at_text_end or next_starts_with_space):
            return False
        token_lower = token_text.strip().lower().rstrip(".")
        if token_lower in COMMON_ABBREVIATIONS:
            return False
        if len(token_lower) == 1 and token_lower.isalpha():
            return False
        return True
    return False


def _has_soft_punctuation(trailing_text: str) -> bool:
    core = trailing_text.rstrip().rstrip("\"'”’）)]】》」』")
    return bool(core) and core[-1] in SOFT_CLAUSE_PUNCTUATION


def _match_tokens_to_text(
    text: str, tokens: list[dict[str, Any]]
) -> list[dict[str, Any]] | None:
    """Locate each aligned token inside the punctuated ASR text."""
    if not text or not tokens:
        return None
    lower_text = text.lower()
    cursor = 0
    spans: list[tuple[int, int] | None] = []
    matched_count = 0

    for tok in tokens:
        raw_tok = str(tok["text"]).strip()
        if not raw_tok:
            spans.append(None)
            continue
        window = max(64, len(raw_tok) * 6)
        found = text.find(raw_tok, cursor, cursor + window)
        if found == -1:
            found = lower_text.find(raw_tok.lower(), cursor, cursor + window)
        if found != -1:
            end_pos = found + len(raw_tok)
            spans.append((found, end_pos))
            cursor = end_pos
            matched_count += 1
        else:
            spans.append(None)

    if matched_count / float(len(tokens)) < 0.8:
        return None

    matched_indices = [idx for idx, span in enumerate(spans) if span is not None]
    if not matched_indices:
        return None

    # Compute exact verbatim slice bounds [slice_start, slice_end) for each matched token.
    enriched: list[dict[str, Any]] = []
    prev_cut = 0
    for pos_in_matched, tok_idx in enumerate(matched_indices):
        span = spans[tok_idx]
        assert span is not None
        _, match_end = span
        if pos_in_matched + 1 < len(matched_indices):
            next_span = spans[matched_indices[pos_in_matched + 1]]
            assert next_span is not None
            next_start = next_span[0]
            cut = match_end
            while cut < next_start and not text[cut].isspace() and text[cut] not in OPENING_PUNCTUATION:
                cut += 1
            at_end = False
            next_ws = cut < next_start and text[cut].isspace()
        else:
            cut = len(text)
            at_end = True
            next_ws = True

        trailing = text[match_end:cut]
        tok = dict(tokens[tok_idx])
        tok["slice_start"] = prev_cut
        tok["slice_end"] = cut
        tok["trailing"] = trailing
        tok["sentence_end"] = _is_sentence_boundary(tok["text"], trailing, at_end, next_ws)
        tok["soft_break"] = _has_soft_punctuation(trailing)
        enriched.append(tok)
        prev_cut = cut

    return enriched


def align_tokens_to_segments(
    text: str,
    time_stamps: list[dict[str, Any]],
    *,
    language: str,
    chunk_index: int,
    input_start: float,
    core_start: float,
    core_end: float,
    trim_left: bool = False,
    trim_right: bool = False,
    max_cue_seconds: float = DEFAULT_MAX_CUE_SECONDS,
    pause_split_seconds: float = DEFAULT_PAUSE_SPLIT_SECONDS,
    max_cue_chars: int = DEFAULT_MAX_CUE_CHARS,
) -> list[dict[str, Any]]:
    """Group forced-aligned tokens into punctuated sentence/clause timestamped cues."""
    if not time_stamps:
        return []

    abs_tokens: list[dict[str, Any]] = []
    for item in time_stamps:
        start = round(input_start + float(item["start_time"]), 3)
        end = round(input_start + float(item["end_time"]), 3)
        if end < start:
            end = start
        abs_tokens.append({"text": str(item["text"]), "start": start, "end": end})

    matched = _match_tokens_to_text(text, abs_tokens)
    use_text_slices = matched is not None
    working = matched if matched is not None else abs_tokens

    # Filter tokens to the chunk's non-overlapping core window when input overlapped.
    if trim_left or trim_right:
        filtered: list[dict[str, Any]] = []
        for tok in working:
            mid = (tok["start"] + tok["end"]) / 2.0
            if trim_left and mid < core_start:
                continue
            if trim_right and mid >= core_end:
                continue
            filtered.append(tok)
        working = filtered

    if not working:
        return []

    # Group tokens into natural sentence/clause cues.
    groups: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for idx, tok in enumerate(working):
        current.append(tok)
        next_tok = working[idx + 1] if idx + 1 < len(working) else None
        if next_tok is None:
            groups.append(current)
            current = []
            continue

        cue_duration = tok["end"] - current[0]["start"]
        if use_text_slices:
            cue_chars = tok["slice_end"] - current[0]["slice_start"]
        else:
            cue_chars = sum(len(item["text"]) for item in current)

        gap = next_tok["start"] - tok["end"]
        should_split = (
            bool(tok.get("sentence_end"))
            or gap >= pause_split_seconds
            or cue_duration >= max_cue_seconds
            or cue_chars >= max_cue_chars
            or (
                bool(tok.get("soft_break"))
                and (cue_duration >= max_cue_seconds * 0.5 or cue_chars >= max_cue_chars * 0.5)
            )
        )
        if should_split:
            groups.append(current)
            current = []

    if current:
        groups.append(current)

    segments: list[dict[str, Any]] = []
    prev_end = core_start
    for group in groups:
        if use_text_slices:
            cue_text = text[group[0]["slice_start"] : group[-1]["slice_end"]].strip()
        else:
            cue_text = _join_tokens_fallback(group)
        if not cue_text:
            continue

        seg_start = max(core_start, float(group[0]["start"]))
        seg_end = min(core_end, float(group[-1]["end"]))
        if segments and seg_start < prev_end:
            seg_start = min(prev_end, max(core_start, core_end - 0.05))
        if seg_end <= seg_start:
            seg_end = min(core_end, seg_start + 0.1)
        if seg_end <= seg_start:
            seg_start = max(core_start, seg_end - 0.05)
        if seg_end <= seg_start:
            continue

        words = [
            {
                "text": str(tok["text"]),
                "start": round(max(core_start, float(tok["start"])), 3),
                "end": round(min(core_end, max(float(tok["start"]), float(tok["end"]))), 3),
            }
            for tok in group
        ]
        segments.append(
            {
                "language": language,
                "text": cue_text,
                "start": round(seg_start, 3),
                "end": round(seg_end, 3),
                "chunk_index": chunk_index,
                "timestamp_source": "forced_aligner",
                "words": words,
            }
        )
        prev_end = round(seg_end, 3)
    return segments


def _read_audio_file(soundfile: Any, audio_path: Path) -> tuple[Any, int]:
    try:
        return soundfile.read(str(audio_path), dtype="float32", always_2d=False)
    except TypeError:
        return soundfile.read(str(audio_path), always_2d=False)


def transcribe_chunks(
    model: Any,
    audio_path: Path,
    language: str | None,
    context: str,
    chunk_seconds: float,
    overlap_seconds: float,
    soundfile: Any,
    torch: Any,
    *,
    return_time_stamps: bool = False,
    silence_threshold_db: float = DEFAULT_SILENCE_THRESHOLD_DB,
    min_silence_seconds: float = DEFAULT_MIN_SILENCE_SECONDS,
    max_cue_seconds: float = DEFAULT_MAX_CUE_SECONDS,
    use_vad: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    data, sample_rate = _read_audio_file(soundfile, audio_path)
    total_samples = len(data)
    if total_samples <= 0 or sample_rate <= 0:
        return [], []

    effective_max_chunk = chunk_seconds
    if return_time_stamps and (effective_max_chunk <= 0 or effective_max_chunk > MAX_FORCE_ALIGN_SECONDS):
        effective_max_chunk = MAX_FORCE_ALIGN_SECONDS

    plan = plan_audio_chunks(
        data,
        sample_rate,
        max_chunk_seconds=effective_max_chunk,
        silence_threshold_db=silence_threshold_db,
        min_silence_seconds=min_silence_seconds,
        use_vad=use_vad,
    )
    overlap = max(0.0, min(overlap_seconds, (effective_max_chunk / 2.0) if effective_max_chunk > 0 else overlap_seconds))
    overlap_samples = int(round(sample_rate * overlap))

    segments: list[dict[str, Any]] = []
    chunk_results: list[dict[str, Any]] = []
    previous_text = ""

    with tempfile.TemporaryDirectory(prefix="bili_note_v2_qwen_") as directory:
        temp_dir = Path(directory)
        for chunk_index, item_plan in enumerate(plan, start=1):
            start_sample = item_plan["start_sample"]
            end_sample = item_plan["end_sample"]
            core_start = item_plan["start"]
            core_end = item_plan["end"]

            if item_plan["kind"] == "silence":
                chunk_results.append(
                    {
                        "chunk_index": chunk_index,
                        "start": core_start,
                        "end": core_end,
                        "status": "silence",
                        "reason": "vad_silence",
                    }
                )
                previous_text = ""
                continue

            pad_left = 0 if item_plan["cut_left_at_silence"] else overlap_samples
            pad_right = 0 if item_plan["cut_right_at_silence"] else overlap_samples
            input_start_sample = max(0, start_sample - pad_left)
            input_end_sample = min(total_samples, end_sample + pad_right)
            if input_end_sample <= input_start_sample:
                continue

            input_start = round(input_start_sample / float(sample_rate), 3)
            input_end = round(input_end_sample / float(sample_rate), 3)
            chunk_path = temp_dir / f"chunk_{chunk_index:04d}.wav"
            soundfile.write(str(chunk_path), data[input_start_sample:input_end_sample], sample_rate)

            result: dict[str, Any] = {
                "chunk_index": chunk_index,
                "start": core_start,
                "end": core_end,
                "input_start": input_start,
                "input_end": input_end,
                "cut_left_at_silence": item_plan["cut_left_at_silence"],
                "cut_right_at_silence": item_plan["cut_right_at_silence"],
                "status": "complete",
            }
            try:
                transcription = transcribe_one(
                    model,
                    chunk_path,
                    language,
                    context,
                    return_time_stamps=return_time_stamps,
                )
            except Exception as exc:  # keep a structured failure record for the caller
                result["status"] = "failed"
                result["error"] = str(exc)
                chunk_results.append(result)
                previous_text = ""
                continue

            result["alignment_status"] = transcription.get("alignment_status", "disabled")
            raw_text = transcription["text"]
            if not raw_text:
                # ASR completed cleanly without error and detected no speech
                # (e.g., background music or ambient sound).
                result["status"] = "no_speech"
                result["reason"] = "asr_no_speech"
                chunk_results.append(result)
                previous_text = ""
                continue

            aligned_segments: list[dict[str, Any]] = []
            if return_time_stamps and transcription.get("time_stamps"):
                aligned_segments = align_tokens_to_segments(
                    raw_text,
                    transcription["time_stamps"],
                    language=transcription["language"],
                    chunk_index=chunk_index,
                    input_start=input_start,
                    core_start=core_start,
                    core_end=core_end,
                    trim_left=(input_start_sample < start_sample),
                    trim_right=(input_end_sample > end_sample),
                    max_cue_seconds=max_cue_seconds,
                )

            if aligned_segments:
                segments.extend(aligned_segments)
                result["segment_count"] = len(aligned_segments)
                result["timestamp_source"] = "forced_aligner"
                previous_text = aligned_segments[-1]["text"]
            else:
                text = (
                    trim_boundary_overlap(previous_text, raw_text)
                    if input_start_sample < start_sample and previous_text
                    else raw_text
                )
                if text:
                    segments.append(
                        {
                            "language": transcription["language"],
                            "text": text,
                            "start": core_start,
                            "end": core_end,
                            "chunk_index": chunk_index,
                            "timestamp_source": "vad_chunk" if use_vad else "fixed_chunk",
                        }
                    )
                    result["segment_count"] = 1
                    result["timestamp_source"] = "vad_chunk" if use_vad else "fixed_chunk"
                    previous_text = text
                else:
                    result["status"] = "no_speech"
                    result["reason"] = "overlap_deduplicated"
                    previous_text = ""

            chunk_results.append(result)
            if torch is not None and getattr(getattr(torch, "cuda", None), "is_available", lambda: False)():
                torch.cuda.empty_cache()

    return segments, chunk_results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audio", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--context-file", required=True, type=Path)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument(
        "--forced-aligner",
        default=DEFAULT_FORCED_ALIGNER,
        help="Qwen3 ForcedAligner model id for word-level timestamps, or 'none' to disable",
    )
    parser.add_argument(
        "--require-forced-aligner",
        action="store_true",
        help="Fail instead of falling back to VAD chunk timestamps if the forced aligner cannot load",
    )
    parser.add_argument("--language", default="auto")
    parser.add_argument("--device-map", default="auto")
    parser.add_argument("--dtype", default="auto")
    parser.add_argument("--max-new-tokens", type=int, default=8192)
    parser.add_argument("--chunk-seconds", type=float, default=30.0)
    parser.add_argument("--chunk-overlap-seconds", type=float, default=1.5)
    parser.add_argument("--silence-threshold-db", type=float, default=DEFAULT_SILENCE_THRESHOLD_DB)
    parser.add_argument("--min-silence-seconds", type=float, default=DEFAULT_MIN_SILENCE_SECONDS)
    parser.add_argument("--max-cue-seconds", type=float, default=DEFAULT_MAX_CUE_SECONDS)
    parser.add_argument(
        "--fixed-chunking",
        action="store_true",
        help="Disable VAD/silence chunking and use legacy fixed-interval chunks",
    )
    args = parser.parse_args()

    try:
        import soundfile
        import torch
        from qwen_asr import Qwen3ASRModel
    except Exception as exc:
        print(f"Qwen3-ASR runtime is unavailable: {exc}", file=sys.stderr)
        return 3

    context = args.context_file.read_text(encoding="utf-8").strip()
    device_map = resolve_device_map(torch, args.device_map)
    dtype = resolve_dtype(torch, args.dtype, device_map)
    requested_aligner = normalize_forced_aligner(args.forced_aligner)
    forced_aligner_active = False
    forced_aligner_error: str | None = None

    load_kwargs: dict[str, Any] = {
        "dtype": dtype,
        "device_map": device_map,
        "max_new_tokens": args.max_new_tokens,
        "max_inference_batch_size": 1,
    }
    if requested_aligner:
        try:
            model = Qwen3ASRModel.from_pretrained(
                args.model,
                forced_aligner=requested_aligner,
                forced_aligner_kwargs={"dtype": dtype, "device_map": device_map},
                **load_kwargs,
            )
            forced_aligner_active = True
        except Exception as exc:
            if args.require_forced_aligner:
                print(
                    f"Failed to load required forced aligner {requested_aligner!r}: {exc}",
                    file=sys.stderr,
                )
                return 3
            forced_aligner_error = str(exc)
            print(
                f"Warning: could not load forced aligner {requested_aligner!r} ({exc}); "
                "falling back to VAD/silence-bounded chunk timestamps.",
                file=sys.stderr,
            )
            model = Qwen3ASRModel.from_pretrained(args.model, **load_kwargs)
    else:
        model = Qwen3ASRModel.from_pretrained(args.model, **load_kwargs)

    segments, chunk_results = transcribe_chunks(
        model,
        args.audio,
        normalize_language(args.language),
        context,
        args.chunk_seconds,
        args.chunk_overlap_seconds,
        soundfile,
        torch,
        return_time_stamps=forced_aligner_active,
        silence_threshold_db=args.silence_threshold_db,
        min_silence_seconds=args.min_silence_seconds,
        max_cue_seconds=args.max_cue_seconds,
        use_vad=not args.fixed_chunking,
    )
    text = "\n".join(item["text"] for item in segments).strip()
    if not text:
        print("Qwen3-ASR returned no transcript text", file=sys.stderr)
        return 4
    payload = {
        "backend": "qwen3-asr",
        "model": args.model,
        "forced_aligner": requested_aligner,
        "forced_aligner_active": forced_aligner_active,
        "forced_aligner_error": forced_aligner_error,
        "chunking": "fixed" if args.fixed_chunking else "vad_silence",
        "language": segments[0].get("language", args.language),
        "device_map": device_map,
        "dtype": str(dtype).replace("torch.", ""),
        "chunk_seconds": args.chunk_seconds,
        "chunk_overlap_seconds": args.chunk_overlap_seconds,
        "silence_threshold_db": args.silence_threshold_db,
        "min_silence_seconds": args.min_silence_seconds,
        "max_cue_seconds": args.max_cue_seconds,
        "context_sha256": hashlib.sha256(context.encode("utf-8")).hexdigest(),
        "chunk_results": chunk_results,
        "silence_chunk_count": sum(
            1 for item in chunk_results if item.get("status") in SILENCE_CHUNK_STATUSES
        ),
        "failed_chunk_count": sum(
            1 for item in chunk_results if item.get("status") not in NON_FAILURE_CHUNK_STATUSES
        ),
        "segments": segments,
        "text": text,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
