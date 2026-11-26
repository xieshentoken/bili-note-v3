# Bili Note V3

English | [简体中文](README.md)

Turn a single Bilibili or YouTube video into auditable, publishable Markdown or Obsidian learning notes.

Bili Note V3 is a Codex Skill that keeps the `$bili-note-v2` invocation name for compatibility — it is not a standalone one-click desktop app. The Skill orchestrates the model-driven steps (terminology confirmation, visual analysis, note writing), while the tools in `scripts/` handle the deterministic steps: downloading, transcription, evidence assembly, audits, publishing, and controlled cleanup.

## Features

- Supports a single Bilibili or YouTube video: prefers a human subtitle, falls back only to an original-language platform auto-caption (rejecting machine-translated tracks, preferring YouTube `json3`, and cleaning VTT/SRT inline tags and roll-up duplicates), and finally falls back to local Qwen3-ASR (with VAD/silence-based chunking, default `Qwen3-ForcedAligner` word/sentence timestamps, and explicit silence vs failure accounting).
- Confirms domain terminology before ASR to reduce misrecognition of abbreviations, project names, and mixed Chinese/English terms.
- Full rich-media mode: dynamic keyframes, cloud visual analysis, tightly cropped charts/tables/diagrams.
- Three visual-scan profiles — `quick`, `balanced`, `deep` — plus focused time windows and transcript-prompted targeted frame additions.
- Supports appending focused scans to existing jobs; the keyframe manifest preserves scan ranges, sources, pinned frames, and maximum temporal gaps.
- Uses `frames/frame_manifest.json` as the single source of timestamps; rejects zero timestamps, frame mismatches, and unverified `manual-analysis` visual results.
- Illustrations must bind to their evidence segments, frames, and timestamps; post-publication cleanup is blocked until the visual semantic audit passes.
- Audio-only mode: downloads audio only — no frames, no visual model, no embedded images.
- Supports plain Markdown and Obsidian, with independently configurable note and asset directories.
- Stage audits based on timestamped evidence, coverage, and terminology ambiguity.
- Validates declared platform duration against local media duration before ASR/keyframes, rejecting member-only preview clips masquerading as full videos.
- Cookie-free browser handoff protocol supporting Edge, Chrome, and generic browser connectors.
- Deterministic job gating for re-delivery: a previous job is reusable only when the final audit and full source coverage both pass; preview or stale jobs fall back to the access stage.
- After the publication audit passes, registered temporary video/audio can be safely deleted.
- Never extracts danmaku, comments, or YouTube Live Chat; interactive content is not treated as video evidence.

## Three Modes

| Mode | Best for | Local download | Cloud processing | Note output |
| --- | --- | --- | --- | --- |
| `full` (default) | Courses, demos, slides, screen recordings, data-heavy videos | Video/audio (capped at 1080p by default via `-S res:1080`), subtitles or ASR | Selected keyframes only | Rich notes; only tightly cropped valid visual evidence is embedded |
| `audio-only` | Interviews, podcasts, chats, or videos where visuals are irrelevant | Strictly audio only, subtitles or ASR | No frames uploaded | Plain-text note declaring "audio-first transcript, visuals not verified" |
| `subtitle-only` | Fast text-only notes when usable platform subtitles exist | Metadata and subtitles only; skips media download | No frames uploaded | Plain-text note declaring "subtitle-only fast summary, media not downloaded and visuals not verified" |

## Requirements

- Python 3.9 or later.
- `yt-dlp`.
- YouTube requires Deno or a supported Node.js runtime for JavaScript challenges.
- `ffmpeg` and `ffprobe`.
- Qwen3-ASR environment when no subtitles are available.
- A cloud-capable image model callable by Codex for full rich-media mode.
- Login/member videos require a working Browser/Chrome/Edge integration and the user's legitimate viewing access. Edge and Chrome are equally supported handoff backends; V3 never reads browser profiles or cookies.

The ASR environment defaults to `~/.cache/bili-note-v2/qwen3-asr-venv`. You can point `BILI_NOTE_QWEN_CACHE` or `BILI_NOTE_QWEN_PYTHON` to an existing local environment; these variables hold local paths only and must never contain API keys, cookies, or other credentials.

On macOS, install the base tools:

```bash
brew install ffmpeg yt-dlp
```

Check current capabilities:

```bash
python3 scripts/check_environment.py
```

Check whether an existing job is reusable:

```bash
python3 scripts/job_gate.py "${BILI_NOTE_JOB_DIR}" --json
```

Preview clips, partial coverage, stale schemas, missing source coverage, or a failed final audit must not reuse the old note.
Authentication handoff can explicitly choose Edge or Chrome:

```bash
python3 scripts/access_preflight.py "${BILI_NOTE_JOB_DIR}" --backend edge --json
python3 scripts/access_preflight.py "${BILI_NOTE_JOB_DIR}" --backend chrome --json
```

Only when the check reports the ASR path for subtitle-less videos is not ready, install the shared ASR environment:

```bash
python3 scripts/setup_asr.py
```

## Install as a Codex Skill

Clone the repository into Codex's personal skills directory:

```bash
CODEX_SKILLS_DIR="${CODEX_SKILLS_DIR:-$HOME/.codex/skills}"
git clone https://github.com/xieshentoken/bili-note-v3.git \
  "${CODEX_SKILLS_DIR}/bili-note-v2"
```

Then start a new Codex task and invoke `$bili-note-v2`. Restart Codex if the skill list has not refreshed.

## Quick Usage

Full rich-media note:

```text
Please use $bili-note-v2 to turn https://www.bilibili.com/video/BV... into a full
rich-media note and publish it to my Obsidian vault. Terminology hints: H2 is the
chemical formula for hydrogen gas; Superconducting Tokamak.
```

YouTube single video:

```text
Please use $bili-note-v2 to turn https://www.youtube.com/watch?v=XXXXXXXXXXX into a
full rich-media note and publish it to my Obsidian vault.
```

Focused frame addition or incremental scan:

```bash
python3 scripts/select_keyframes.py "${BILI_NOTE_JOB_DIR}" \
  --video "${BILI_NOTE_MEDIA}" \
  --profile balanced \
  --start 00:12:00 --end 00:15:00 \
  --timestamps 00:12:18,00:13:42 \
  --append
```

`--profile quick` uses fast I-frame reconnaissance with fallback to interval frames when candidates are insufficient; `balanced` keeps interval plus scene-change frames; `deep` uses denser intervals and a higher budget. `--append` preserves existing `F####` frames and never overwrites completed visual analysis.

Audio-only note:

```text
Please use $bili-note-v2 in audio-only mode for https://www.bilibili.com/video/BV...,
skip visual analysis, publish as a plain-text Obsidian note, and clean up temporary
media after successful publication.
```

The Skill presents the glossary for confirmation before ASR. Even with no domain terms, the empty glossary must be explicitly confirmed before proceeding.

## Output Configuration

After initializing a job, one-sentence natural-language requirements are resolved into explicit paths. Path variables must be set by the user; repository location and directory layout do not ship with the Skill:

```bash
BILI_NOTE_JOB_DIR="./jobs/example"
: "${BILI_NOTE_NOTE_DIR:?set note directory}"
: "${BILI_NOTE_ASSET_DIR:?set attachment directory}"
```

Obsidian:

```bash
python3 scripts/configure_output.py "${BILI_NOTE_JOB_DIR}" \
  --format obsidian \
  --note-dir "${BILI_NOTE_NOTE_DIR}" \
  --asset-dir "${BILI_NOTE_ASSET_DIR}" \
  --profile-name portable \
  --cleanup-media
```

Plain Markdown:

```bash
python3 scripts/configure_output.py "${BILI_NOTE_JOB_DIR}" \
  --format markdown \
  --note-dir "${BILI_NOTE_NOTE_DIR}" \
  --asset-dir "${BILI_NOTE_ASSET_DIR}" \
  --cleanup-media
```

The publisher copies only cropped images actually referenced by the note and rewrites links per the target format. Any publication or target-file audit failure preserves the temporary media.

Visual results in full rich-media mode must come from actual image capability (cloud vision, a local VLM, or explicit human review); without image capability, wait for an available runtime or choose `audio-only` — never fake visual coverage with a text model, a thumbnail montage, or a default `0`-second timestamp.

## Workflow

```mermaid
flowchart LR
    A[Initialize job] --> B[Verify access]
    B --> C[Acquire subtitles or media]
    C --> D[Confirm glossary]
    D --> E[Subtitle normalization or ASR]
    E --> F{Evidence mode}
    F -->|full| G[Keyframe analysis and illustration cropping]
    G --> L[Frame timestamp / semantic binding audit]
    L --> I
    F -->|audio-only| H[Audio evidence segmentation]
    I[Evidence timeline and audits]
    H --> I
    I --> J[Generate and publish note]
    J --> K[Target audit and controlled cleanup]
```

For the full operating contract, recovery rules, and per-stage commands, see [SKILL.md](SKILL.md). Evidence formats and publication rules are in [references/](references/).

## Project Structure

```text
bili-note-v2/
├── SKILL.md                  # Primary skill instructions for Codex
├── README.md                 # GitHub project entry (Chinese)
├── README.en.md              # English readme
├── agents/openai.yaml        # Codex display and default-prompt metadata
├── assets/                   # Rich-media and audio-only note templates
├── references/               # Auth, evidence, visual-analysis, publishing specs
├── scripts/                  # Deterministic pipeline tools
└── tests/test_pipeline.py    # End-to-end unit tests
```

Local test jobs and downloaded media belong in `test-runs/`; that directory is Git-ignored.

## Security & Privacy Boundaries

- Never requests, reads, copies, decrypts, or stores cookies, passwords, authorization headers, or browser profiles.
- Login state is used only through the Browser/Chrome integration; the user completes login themselves.
- Processes only content the current user is entitled to view; stops at denied access or DRM and never bypasses access controls.
- Only selected keyframes may be sent to cloud models; full video, audio, and authentication data stay local.
- Cleanup deletes only media registered as job-owned inside the job directory; user-provided external source files are never touched.

## Current Limitations

- V3 handles a single Bilibili or YouTube video; it does not batch playlists or channels.
- YouTube live, upcoming, or still-processing post-live content is out of scope for this version; it becomes eligible once finalized into a normal VOD.
- Frame semantic analysis and final note writing in full rich-media mode are orchestrated by Codex/the model — this is not a standalone pure-CLI converter.
- Whether local media can be obtained for login/member content depends on the current Browser/Chrome integration performing a safe handoff.
- Edge/Chrome handoff accepts only local media copies and verifiable playback facts submitted by the browser connector; browser profiles and cookies are never read.
- Member/preview/login-restricted jobs stop at `waiting_user_action` rather than producing a falsely "completed" partial note.
- No cookie/OAuth/PO Token import, DRM bypass, screen-recording substitutes for download, danmaku, comments, or Live Chat extraction.

## Development & Verification

Run the full test suite:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
```

Validate skill structure on a machine with Codex installed:

```bash
SKILL_CREATOR_DIR="${SKILL_CREATOR_DIR:-$HOME/.codex/skills/.system/skill-creator}"
python3 "${SKILL_CREATOR_DIR}/scripts/quick_validate.py" .
```

Before committing, confirm the repository contains no `test-runs/`, downloaded media, browser state, account information, or local absolute paths.

## License

Apache License 2.0 — see [LICENSE](LICENSE).
