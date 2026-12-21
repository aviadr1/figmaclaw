"""figmaclaw claude-run — launch Claude Code for file enrichment in CI.

Thin orchestrator: discovers files, filters by enrichment status, then
invokes ``claude -p`` for each file with a prompt template.

Modes:
  - **Whole-page** (default): one claude -p per file with the batch-enrich prompt.
  - **Section-mode** (``--section-mode``): for large pages (>SECTION_THRESHOLD frames),
    enriches one section at a time. Each section gets its own Claude invocation and
    commit. After all sections are done, a finalization step writes the page summary,
    Screen flows mermaid, and calls mark-enriched.

Prompt template placeholders:
  {file_path}       single-file path
  {file_content}    single-file content
  {filename}        bare filename
  {file_list}       newline-separated list of paths  (directory mode)
  {target_dir}      directory being processed         (directory mode)
  {section_node_id} section node ID (section-mode only)
  {section_name}    section name (section-mode only)
"""

from __future__ import annotations

import csv
import fcntl
import hashlib
import importlib.resources
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import click
import pydantic

from figmaclaw.budget import BudgetDecision, decide_next_batch, load_per_frame_history
from figmaclaw.commands.observability import (
    StructuredObs,
    env_interval_seconds,
    sync_heartbeat,
)
from figmaclaw.figma_md_parse import frame_row_count, section_line_ranges
from figmaclaw.figma_parse import parse_frontmatter, split_frontmatter
from figmaclaw.figma_render import rebuild_frontmatter_from_parsed
from figmaclaw.figma_schema import unresolved_row_node_id
from figmaclaw.figma_sync_state import FigmaSyncState
from figmaclaw.normalize import normalize_page_file
from figmaclaw.schema_status import enrichment_schema_status
from figmaclaw.staleness import active_tombstoned_node_ids
from figmaclaw.verdict import (
    EXIT_RED,
    RunVerdict,
    compute_verdict,
    count_commits_since,
    format_step_summary,
    head_sha,
    write_step_summary,
)

DEFAULT_MODEL = "claude-sonnet-5-6"
DEFAULT_MODEL_EFFORT = "high"
SECTION_THRESHOLD = 80  # pages/sections above this use incremental mode
ENRICHMENT_LOG = ".figma-sync/enrichment-log.csv"
ENRICHMENT_LOG_ERROR = ".figma-sync/enrichment-log.error"
ENRICHMENT_LOG_EVENT_INDEX = ".figma-sync/enrichment-log.event_ids"
STREAM_JSON_LOG = ".figma-sync/claude-stream.jsonl"  # raw stream-json, appended per batch
ENRICHMENT_LOG_SCHEMA_VERSION = 1
NON_ENRICHABLE_MARKDOWN_BASENAMES = frozenset({"_census.md"})

ENRICHMENT_LOG_FIELDS: tuple[str, ...] = (
    "schema_version",
    "event_id",
    "run_id",
    "timestamp",
    "file",
    "mode",
    "frames",
    "duration_s",
    "success",
    "section",
    "turns",
    "cost_usd",
    "claude_duration_ms",
    "stop_reason",
)
LEGACY_ENRICHMENT_LOG_FIELDS: tuple[str, ...] = (
    "timestamp",
    "file",
    "mode",
    "frames",
    "duration_s",
    "success",
    "section",
    "turns",
    "cost_usd",
    "claude_duration_ms",
    "stop_reason",
)
MINIMAL_LEGACY_ENRICHMENT_LOG_FIELDS: tuple[str, ...] = (
    "timestamp",
    "file",
    "mode",
    "frames",
    "duration_s",
    "success",
    "section",
)

_EVENT_ID_CACHE: dict[Path, set[str]] = {}


def _warn_enrichment_log(repo_dir: Path, message: str) -> None:
    line = f"[claude-run] WARN enrichment-log: {message}"
    sys.stderr.write(line + "\n")
    err_path = repo_dir / ENRICHMENT_LOG_ERROR
    err_path.parent.mkdir(parents=True, exist_ok=True)
    with err_path.open("a", encoding="utf-8") as f:
        f.write(f"{datetime.now(UTC).isoformat()} {line}\n")


def _csv_cell_str(value: object) -> str:
    """Normalize arbitrary CSV cell value into a safe text cell."""
    if value is None:
        return ""
    return str(value).replace("\x00", "")


def _canon_csv_key(key: str) -> str:
    return key.lstrip("\ufeff").strip()


def _enrichment_rel_path(repo_dir: Path, file_path: Path) -> str:
    return (
        str(file_path.relative_to(repo_dir))
        if file_path.is_relative_to(repo_dir)
        else str(file_path)
    )


def _enrichment_event_id(
    *,
    run_id: str,
    rel: str,
    mode: str,
    frames: int,
    duration_s_rounded: int,
    success: bool,
    section_name: str,
    turns: str,
    cost: str,
    claude_duration_ms: str,
    stop_reason: str,
) -> str:
    payload = "|".join(
        [
            run_id,
            rel,
            mode,
            str(frames),
            str(duration_s_rounded),
            str(success),
            section_name,
            turns,
            cost,
            claude_duration_ms,
            stop_reason,
        ]
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:20]


def _read_csv_header(log_path: Path) -> list[str]:
    with log_path.open(newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        first = next(reader, [])
    return [_canon_csv_key(_csv_cell_str(x)) for x in first]


def _read_csv_rows(log_path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with log_path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fieldnames = [_canon_csv_key(_csv_cell_str(n)) for n in (reader.fieldnames or [])]
        rows: list[dict[str, str]] = []
        for raw in reader:
            norm: dict[str, str] = {}
            for key, value in raw.items():
                if key is None:
                    continue
                norm[_canon_csv_key(_csv_cell_str(key))] = _csv_cell_str(value)
            rows.append(norm)
    return fieldnames, rows


def _rewrite_csv_rows(log_path: Path, rows: list[dict[str, str]]) -> None:
    with log_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(ENRICHMENT_LOG_FIELDS))
        writer.writeheader()
        writer.writerows(rows)


def _event_index_path(repo_dir: Path) -> Path:
    return repo_dir / ENRICHMENT_LOG_EVENT_INDEX


def _invalidate_event_id_cache(repo_dir: Path) -> None:
    _EVENT_ID_CACHE.pop(_event_index_path(repo_dir), None)


def _rebuild_event_id_index(repo_dir: Path, rows: list[dict[str, str]]) -> None:
    event_ids = [row.get("event_id", "") for row in rows if row.get("event_id", "")]
    idx_path = _event_index_path(repo_dir)
    idx_path.parent.mkdir(parents=True, exist_ok=True)
    with idx_path.open("w", encoding="utf-8") as f:
        for event_id in event_ids:
            f.write(event_id + "\n")
    _EVENT_ID_CACHE[idx_path] = set(event_ids)


def _load_event_id_cache(repo_dir: Path, log_path: Path) -> set[str]:
    idx_path = _event_index_path(repo_dir)
    cached = _EVENT_ID_CACHE.get(idx_path)
    if cached is not None:
        return cached

    event_ids: set[str] = set()
    if idx_path.exists():
        try:
            for line in idx_path.read_text(encoding="utf-8").splitlines():
                if line:
                    event_ids.add(line)
        except OSError:
            event_ids = set()
    else:
        try:
            fieldnames, rows = _read_csv_rows(log_path)
            if "event_id" in fieldnames:
                event_ids = {row.get("event_id", "") for row in rows if row.get("event_id", "")}
            _rebuild_event_id_index(repo_dir, rows)
            _EVENT_ID_CACHE[idx_path] = event_ids
            return event_ids
        except (OSError, csv.Error, UnicodeError):
            event_ids = set()

    _EVENT_ID_CACHE[idx_path] = event_ids
    return event_ids


def _row_to_current(row: dict[str, str]) -> dict[str, str]:
    run_id = _csv_cell_str(row.get("run_id", ""))
    rel = _csv_cell_str(row.get("file", ""))
    mode = _csv_cell_str(row.get("mode", ""))
    section_name = _csv_cell_str(row.get("section", ""))
    turns = _csv_cell_str(row.get("turns", ""))
    cost = _csv_cell_str(row.get("cost_usd", ""))
    claude_duration_ms = _csv_cell_str(row.get("claude_duration_ms", ""))
    stop_reason = _csv_cell_str(row.get("stop_reason", ""))

    try:
        frames = int(_csv_cell_str(row.get("frames", "0")) or 0)
    except ValueError:
        frames = 0
    try:
        duration_s_rounded = int(float(_csv_cell_str(row.get("duration_s", "0")) or 0))
    except ValueError:
        duration_s_rounded = 0

    success = _csv_cell_str(row.get("success", "False")) == "True"

    schema_version_raw = _csv_cell_str(row.get("schema_version", "0"))
    try:
        schema_version = int(schema_version_raw or 0)
    except ValueError:
        schema_version = 0

    event_id = _csv_cell_str(row.get("event_id", ""))
    if not event_id:
        event_id = _enrichment_event_id(
            run_id=run_id,
            rel=rel,
            mode=mode,
            frames=frames,
            duration_s_rounded=duration_s_rounded,
            success=success,
            section_name=section_name,
            turns=turns,
            cost=cost,
            claude_duration_ms=claude_duration_ms,
            stop_reason=stop_reason,
        )

    return {
        "schema_version": str(schema_version),
        "event_id": event_id,
        "run_id": run_id,
        "timestamp": _csv_cell_str(row.get("timestamp", "")),
        "file": rel,
        "mode": mode,
        "frames": str(frames),
        "duration_s": str(duration_s_rounded),
        "success": "True" if success else "False",
        "section": section_name,
        "turns": turns,
        "cost_usd": cost,
        "claude_duration_ms": claude_duration_ms,
        "stop_reason": stop_reason,
    }


def _ensure_enrichment_log_schema(repo_dir: Path, log_path: Path) -> bool:
    """Ensure enrichment-log.csv is schema-versioned and parseable."""
    if not log_path.exists():
        log_path.parent.mkdir(parents=True, exist_ok=True)
        _rewrite_csv_rows(log_path, [])
        _rebuild_event_id_index(repo_dir, [])
        return True

    try:
        header = _read_csv_header(log_path)
    except (OSError, csv.Error, UnicodeError) as exc:
        _warn_enrichment_log(repo_dir, f"failed reading header ({exc}); append skipped")
        return False

    if tuple(header) == ENRICHMENT_LOG_FIELDS:
        return True

    try:
        fieldnames, rows = _read_csv_rows(log_path)
    except (OSError, csv.Error, UnicodeError, TypeError, ValueError) as exc:
        _warn_enrichment_log(repo_dir, f"failed reading rows ({exc}); append skipped")
        return False

    if not fieldnames:
        _rewrite_csv_rows(log_path, [])
        _rebuild_event_id_index(repo_dir, [])
        return True

    if tuple(fieldnames) == ENRICHMENT_LOG_FIELDS:
        return True

    if tuple(fieldnames) == LEGACY_ENRICHMENT_LOG_FIELDS:
        migrated = [_row_to_current(row) for row in rows]
        _rewrite_csv_rows(log_path, migrated)
        _rebuild_event_id_index(repo_dir, migrated)
        return True

    if set(ENRICHMENT_LOG_FIELDS).issubset(set(fieldnames)):
        normalized = [_row_to_current(row) for row in rows]
        _rewrite_csv_rows(log_path, normalized)
        _rebuild_event_id_index(repo_dir, normalized)
        _warn_enrichment_log(
            repo_dir, "normalized non-canonical enrichment log header to schema-v1"
        )
        return True

    if set(LEGACY_ENRICHMENT_LOG_FIELDS).issubset(set(fieldnames)):
        normalized = [_row_to_current(row) for row in rows]
        _rewrite_csv_rows(log_path, normalized)
        _rebuild_event_id_index(repo_dir, normalized)
        _warn_enrichment_log(repo_dir, "normalized legacy enrichment log header to schema-v1")
        return True

    if set(MINIMAL_LEGACY_ENRICHMENT_LOG_FIELDS).issubset(set(fieldnames)):
        normalized = [_row_to_current(row) for row in rows]
        _rewrite_csv_rows(log_path, normalized)
        _rebuild_event_id_index(repo_dir, normalized)
        _warn_enrichment_log(repo_dir, "migrated minimal enrichment log header to schema-v1")
        return True

    # Unrecognized schema — no known migration path applies. Rather than
    # silently skipping appends forever (the figmaclaw#121 incident shape,
    # where this WARN recurred hourly and the file was never "fixed"),
    # archive the current log with a UTC timestamp and start fresh. The
    # caller's row is then appended to the new empty log; prior history
    # is preserved in the .bak file and recoverable by hand if needed.
    archived = log_path.with_name(
        f"{log_path.stem}.bak.{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}{log_path.suffix}"
    )
    log_path.rename(archived)
    _rewrite_csv_rows(log_path, [])
    _rebuild_event_id_index(repo_dir, [])
    _warn_enrichment_log(
        repo_dir,
        f"unrecognized enrichment log schema (fieldnames={list(fieldnames)}); "
        f"archived prior log to {archived.name} and started a fresh schema-v1 log",
    )
    return True


def _log_enrichment(
    repo_dir: Path,
    file_path: Path,
    mode: str,
    frames: int,
    duration_s: float,
    success: bool,
    section_name: str = "",
    claude: ClaudeResult | None = None,
    run_id: str = "",
) -> None:
    """Append one row to the enrichment log for empirical analysis.

    Invariants:
    - schema-versioned CSV header
    - CSV-safe escaping for free-text columns
    - idempotent append by deterministic event_id
    """
    log_path = repo_dir / ENRICHMENT_LOG
    log_path.parent.mkdir(parents=True, exist_ok=True)

    rel = _enrichment_rel_path(repo_dir, file_path)
    turns = str(claude.turns) if claude else ""
    cost = f"{claude.cost_usd:.4f}" if claude else ""
    claude_dur = str(claude.duration_ms) if claude else ""
    stop = claude.stop_reason if claude else ""
    duration_s_rounded = int(round(duration_s))

    event_id = _enrichment_event_id(
        run_id=run_id,
        rel=rel,
        mode=mode,
        frames=frames,
        duration_s_rounded=duration_s_rounded,
        success=success,
        section_name=section_name,
        turns=turns,
        cost=cost,
        claude_duration_ms=claude_dur,
        stop_reason=stop,
    )

    row = {
        "schema_version": str(ENRICHMENT_LOG_SCHEMA_VERSION),
        "event_id": event_id,
        "run_id": run_id,
        "timestamp": datetime.now(UTC).isoformat(),
        "file": rel,
        "mode": mode,
        "frames": str(frames),
        "duration_s": str(duration_s_rounded),
        "success": "True" if success else "False",
        "section": section_name,
        "turns": turns,
        "cost_usd": cost,
        "claude_duration_ms": claude_dur,
        "stop_reason": stop,
    }

    with log_path.open("a+", newline="", encoding="utf-8") as lock_f:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        lock_f.flush()

        if not _ensure_enrichment_log_schema(repo_dir, log_path):
            return

        event_ids = _load_event_id_cache(repo_dir, log_path)
        if event_id in event_ids:
            return

        with log_path.open("a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(ENRICHMENT_LOG_FIELDS))
            writer.writerow(row)
            f.flush()

        idx_path = _event_index_path(repo_dir)
        with idx_path.open("a", encoding="utf-8") as idx:
            idx.write(event_id + "\n")
            idx.flush()
        event_ids.add(event_id)


# ---------------------------------------------------------------------------
# File discovery helpers (no Figma API calls — pure file reads)
# ---------------------------------------------------------------------------


def _changed_files(base: Path, glob_pattern: str) -> list[Path]:
    """Git-modified + untracked files under *base* matching *glob_pattern*."""
    changed: set[str] = set()
    for cmd in [
        ["git", "diff", "--name-only", "HEAD"],
        ["git", "diff", "--cached", "--name-only"],
        ["git", "ls-files", "--others", "--exclude-standard"],
    ]:
        r = subprocess.run(cmd, capture_output=True, text=True)
        changed.update(r.stdout.splitlines())

    result = []
    for rel in changed:
        p = Path(rel)
        try:
            p.relative_to(base)
        except ValueError:
            continue
        if p.exists() and p.match(glob_pattern):
            result.append(p)
    return sorted(result)


def _is_non_enrichable_markdown(path: Path) -> bool:
    """Return True when a markdown artifact should never be enriched."""
    return path.name in NON_ENRICHABLE_MARKDOWN_BASENAMES


def _exclude_non_enrichable_markdown(files: list[Path]) -> tuple[list[Path], int]:
    """Drop known non-enrichable markdown artifacts from discovered files."""
    filtered = [f for f in files if not _is_non_enrichable_markdown(f)]
    return filtered, len(files) - len(filtered)


# Note: the former ``_migrate_missing_enrichment_schema_version`` helper
# was subsumed by :func:`figmaclaw.normalize.normalize_page_file`, which
# applies the same schema-version backfill plus every other structural
# invariant (frame-keyed dict key-set, body orphan row prune). See
# figmaclaw#123. Callers that used to invoke the migration directly
# should call ``normalize_page_file`` instead — it's the single canonical
# "heal on encounter" entry point.


def enrichment_info(md_path: Path, repo_dir: Path | None = None) -> tuple[bool, int]:
    """Fast selector for enrichment candidacy and frame-size estimate.

    Returns ``(needs_it, frame_count)``.

    Contract: selector must match ``inspect`` for ENRICH MUST decisions and
    must migrate legacy files lacking explicit schema version.

    When *repo_dir* is provided, body rows whose node_id is actively
    tombstoned (``unresolvable_frames[nid]`` matches current manifest
    hash) are NOT counted as unresolved — otherwise the selector would
    keep picking files whose only remaining "pending" rows are ones the
    LLM has already confirmed unresolvable. See figmaclaw#121.
    """
    # Inventory artifacts are never page-enrichment targets.
    if _is_non_enrichable_markdown(md_path):
        return False, 0

    # Heal on encounter (figmaclaw#123): canonical entry point applies
    # every structural invariant — schema-version backfill, frame-keyed
    # dict key-set, body orphan row prune — before any selector logic
    # runs. Idempotent; a normalized file passes through unchanged.
    normalize_page_file(md_path)

    try:
        text = md_path.read_text()
    except OSError:
        return False, 0

    # Must have figmaclaw-like frontmatter to be enrichable.
    if "file_key:" not in text:
        return False, 0

    # Frame-size estimate from canonical body parser (frame sections only).
    frame_count = frame_row_count(text)
    try:
        fm_for_tombstones = parse_frontmatter(text)
    except Exception:
        fm_for_tombstones = None
    tombstoned = active_tombstoned_node_ids(fm_for_tombstones, repo_dir)
    has_unresolved = any(
        (nid := unresolved_row_node_id(line)) is not None and nid not in tombstoned
        for line in text.splitlines()
    )
    has_llm_marker = "<!-- LLM:" in text

    if has_unresolved or has_llm_marker:
        return True, frame_count

    parts = split_frontmatter(text)
    fm_block = parts[0] if parts is not None else ""

    # Selector/inspect parity for ENRICH MUST schema upgrades, including legacy
    # pages where missing field has just been migrated to explicit 0.
    try:
        fm = parse_frontmatter(text)
    except Exception:
        fm = None
    if fm is not None and enrichment_schema_status(fm.enriched_schema_version).must_update:
        return True, frame_count

    if "enriched_hash:" in fm_block:
        return False, 0

    return True, frame_count


def collect_files(
    target: Path,
    glob_pattern: str,
    changed_only: bool,
    needs_enrichment: bool = False,
    min_frames: int = 0,
    max_frames: int = 0,
    repo_dir: Path | None = None,
) -> list[Path]:
    """Discover files to process, optionally filtering by enrichment status.

    When *needs_enrichment* is True, files are filtered by ``enriched_hash``
    and optionally by frame count (*min_frames* / *max_frames*).  This enables
    two-pass CI enrichment:

    * **Bulk pass** (``--max-frames 80``): many small pages per run.
    * **Large-page pass** (``--min-frames 81 --max-files 1``): one large page
      gets the full CI timeout.
    """
    if target.is_file():
        return [] if _is_non_enrichable_markdown(target) else [target]
    if changed_only:
        files = _changed_files(target, glob_pattern)
    else:
        files = sorted(target.glob(glob_pattern))

    files, dropped_non_enrichable = _exclude_non_enrichable_markdown(files)
    if needs_enrichment:
        before = len(files)
        enrichable: list[tuple[Path, int]] = []
        skipped_small = 0
        skipped_big = 0
        for f in files:
            needs_it, frame_count = enrichment_info(f, repo_dir=repo_dir)
            if not needs_it:
                continue
            if min_frames > 0 and frame_count < min_frames:
                skipped_small += 1
                continue
            if max_frames > 0 and frame_count > max_frames:
                skipped_big += 1
                continue
            enrichable.append((f, frame_count))
        # Sort smallest first — enrich many small files before hitting big ones
        enrichable.sort(key=lambda x: x[1])
        files = [f for f, _ in enrichable]
        msg = f"[claude-run] {len(files)}/{before} files need enrichment"
        parts = []
        if skipped_small:
            parts.append(f"{skipped_small} below {min_frames} frames")
        if skipped_big:
            parts.append(f"{skipped_big} above {max_frames} frames")
        if parts:
            msg += f" ({', '.join(parts)})"
        click.echo(msg, err=True)
    else:
        msg = f"[claude-run] {len(files)} files to process"
        if dropped_non_enrichable:
            msg += f" (excluded {dropped_non_enrichable} non-enrichable artifacts)"
        click.echo(msg, err=True)
    return files


# ---------------------------------------------------------------------------
# Section-level enrichment helpers
# ---------------------------------------------------------------------------


def _pending_sections_with_frame_ids(text: str) -> list[dict[str, str | list[str]]]:
    """Parse unresolved rows per section from the canonical body table ranges."""
    lines = text.splitlines()
    parsed: list[dict[str, str | list[str]]] = []
    for section, start, end in section_line_ranges(text):
        if not section.node_id:
            continue  # prose sections (Screen Flow) have no node_id
        pending_frame_ids = [
            node_id
            for line in lines[start:end]
            if (node_id := unresolved_row_node_id(line)) is not None
        ]
        if pending_frame_ids:
            parsed.append(
                {
                    "node_id": section.node_id,
                    "name": section.name,
                    "pending_frame_ids": pending_frame_ids,
                }
            )
    return parsed


def _tombstoned_ids_for_path(md_path: Path, repo_dir: Path | None) -> set[str]:
    """Read the file's frontmatter and return its active tombstones.

    Thin wrapper around :func:`figmaclaw.staleness.active_tombstoned_node_ids`
    that takes a path (for callers that already only have the path).
    Returns empty set when no manifest is available or tombstones are
    empty — safe to subtract from a pending set unconditionally.
    """
    if repo_dir is None:
        return set()
    try:
        text = md_path.read_text()
    except OSError:
        return set()
    try:
        fm = parse_frontmatter(text)
    except Exception:
        return set()
    return active_tombstoned_node_ids(fm, repo_dir)


def pending_sections(md_path: Path, repo_dir: Path | None = None) -> list[dict[str, str | int]]:
    """Return sections that need enrichment (have pending unresolved rows).

    Returns ``[{"node_id": ..., "name": ..., "pending_frames": N}]`` for
    sections with unresolved description markers.

    When *repo_dir* is provided, frames with an ACTIVE tombstone (recorded
    ``unresolvable_frames[nid]`` equals the current manifest hash) are
    excluded from the pending count — a terminal state means "not
    pending" until Figma content changes. See figmaclaw#121.
    """
    try:
        text = md_path.read_text()
    except OSError:
        return []

    parsed = _pending_sections_with_frame_ids(text)
    tombstoned = _tombstoned_ids_for_path(md_path, repo_dir)
    result: list[dict[str, str | int]] = []
    for item in parsed:
        pending = [nid for nid in item["pending_frame_ids"] if nid not in tombstoned]
        if not pending:
            continue
        result.append(
            {
                "node_id": str(item["node_id"]),
                "name": str(item["name"]),
                "pending_frames": len(pending),
            }
        )
    return result


def pending_frame_node_ids(md_path: Path, repo_dir: Path | None = None) -> set[str]:
    """Return unresolved frame node IDs pending enrichment for one page.

    When *repo_dir* is provided, tombstones whose recorded hash equals
    the current manifest hash are excluded (terminal state honored).
    """
    try:
        text = md_path.read_text()
    except OSError:
        return set()

    parsed = _pending_sections_with_frame_ids(text)
    pending = {
        node_id
        for item in parsed
        for node_id in item["pending_frame_ids"]
        if isinstance(node_id, str)
    }
    return pending - _tombstoned_ids_for_path(md_path, repo_dir)


def _record_tombstones(md_path: Path, repo_dir: Path, node_ids: set[str]) -> int:
    """Record unresolvable-frame tombstones for *node_ids* in *md_path*'s frontmatter.

    The tombstone value is the current manifest frame_hash for each
    node_id. When the manifest has no entry for a node_id (orphan frame,
    or never-pulled page), the node is skipped — there's nothing to key
    the tombstone against, so retry next run is the safe default.

    Returns the number of tombstones actually written. Zero means either
    no manifest context was available or none of the node_ids had a
    current hash to anchor to.

    Uses the public :func:`figma_render.rebuild_frontmatter_from_parsed`
    helper — same ``_build_frontmatter`` chokepoint as
    ``build_page_frontmatter`` and ``build_component_frontmatter`` — so
    the key-set invariant from figmaclaw#121 applies: tombstones for
    node_ids not in ``frames`` are pruned before serialization.
    """
    try:
        text = md_path.read_text()
    except OSError:
        return 0
    fm = parse_frontmatter(text)
    if fm is None or not fm.file_key or not fm.page_node_id:
        return 0

    try:
        state = FigmaSyncState(repo_dir)
        state.load()
    except Exception:
        return 0
    file_entry = state.manifest.files.get(fm.file_key)
    if file_entry is None:
        return 0
    page_entry = file_entry.pages.get(fm.page_node_id)
    if page_entry is None:
        return 0
    current = page_entry.frame_hashes

    existing = dict(fm.unresolvable_frames or {})
    before = len(existing)
    for nid in node_ids:
        h = current.get(nid)
        if h is None:
            continue
        existing[nid] = h
    added = len(existing) - before
    if added == 0:
        return 0

    new_fm = rebuild_frontmatter_from_parsed(fm, unresolvable_frames=existing)
    parts = split_frontmatter(text)
    if parts is None:
        return 0
    _, body = parts
    md_path.write_text(f"{new_fm}\n{body}")
    return added


def _is_schema_upgrade_only_candidate(md_path: Path, repo_dir: Path | None = None) -> bool:
    """True when file only needs schema bump (no pending rows, no finalization work).

    *repo_dir* is threaded to ``pending_sections`` and ``needs_finalization``
    so tombstoned frames are not counted as pending. Without this, a file
    whose only remaining unresolved rows are fully tombstoned would
    wrongly return False here (selector/dispatcher disagreement).
    """
    try:
        fm = parse_frontmatter(md_path.read_text())
    except Exception:
        return False

    if fm is None:
        return False
    if not enrichment_schema_status(fm.enriched_schema_version).must_update:
        return False
    if pending_sections(md_path, repo_dir=repo_dir):
        return False
    return not needs_finalization(md_path, repo_dir=repo_dir)


def _is_llm_marker_only_candidate(md_path: Path, repo_dir: Path | None = None) -> bool:
    """True when only unresolved signal is an LLM marker comment.

    *repo_dir* is threaded so tombstoned rows don't prevent recognition
    of the marker-only candidate state.
    """
    try:
        text = md_path.read_text()
    except OSError:
        return False

    if "<!-- LLM:" not in text:
        return False
    if pending_sections(md_path, repo_dir=repo_dir):
        return False
    return not needs_finalization(md_path, repo_dir=repo_dir)


def _classify_no_work_candidate(md_path: Path, repo_dir: Path | None = None) -> str:
    """Classify no-work section candidates from a single file snapshot.

    *repo_dir* is currently unused here but accepted for signature parity
    with the other candidate checks — lets callers thread it uniformly.
    """
    _ = repo_dir  # reserved for future tombstone-aware classification
    try:
        text = md_path.read_text()
    except OSError:
        return "unreadable"

    has_llm_marker = "<!-- LLM:" in text

    try:
        fm = parse_frontmatter(text)
    except Exception:
        return "malformed-frontmatter"

    if fm is not None and enrichment_schema_status(fm.enriched_schema_version).must_update:
        return "schema-only"
    if has_llm_marker:
        return "llm-marker-only"
    return "phantom"


def needs_finalization(md_path: Path, repo_dir: Path | None = None) -> bool:
    """True when all sections are described but the page isn't marked enriched yet.

    This means section-by-section enrichment is complete and the finalization
    step (page summary + mermaid + mark-enriched) should run.

    *repo_dir* is threaded so that tombstoned rows are NOT counted as
    pending — otherwise a file with all unresolved rows tombstoned would
    never be allowed to finalize.
    """
    try:
        text = md_path.read_text()
    except OSError:
        return False

    # If there are still pending unresolved rows anywhere (excluding
    # tombstoned ones), not ready.
    try:
        fm = parse_frontmatter(text)
    except Exception:
        fm = None
    tombstoned = active_tombstoned_node_ids(fm, repo_dir)
    if any(
        (nid := unresolved_row_node_id(line)) is not None and nid not in tombstoned
        for line in text.splitlines()
    ):
        return False

    # If already marked as enriched, no need to finalize
    fm_block = text.split("\n---")[0] if "\n---" in text else ""
    return "enriched_hash:" not in fm_block


# ---------------------------------------------------------------------------
# Prompt helpers
# ---------------------------------------------------------------------------


def build_prompt(
    template: str,
    target: Path,
    files: list[Path],
    section_node_id: str = "",
    section_name: str = "",
    section_list: str = "",
) -> str:
    """Fill template placeholders for a single file, section, or batch."""
    file_path = files[0] if files else target
    content = file_path.read_text() if file_path.exists() else ""
    file_list = "\n".join(f"- {f}" for f in files)
    return (
        template.replace("{file_path}", str(file_path))
        .replace("{file_content}", content)
        .replace("{filename}", file_path.name)
        .replace("{file_list}", file_list)
        .replace("{target_dir}", str(target))
        .replace("{section_node_id}", section_node_id)
        .replace("{section_name}", section_name)
        .replace("{section_list}", section_list)
    )


def _prompt_path(name: str) -> Path:
    """Return path to a bundled prompt template."""
    return Path(str(importlib.resources.files("figmaclaw.prompts").joinpath(name)))


def default_prompt_path() -> Path:
    """Return the path to the bundled ``figma-batch-enrich.md`` prompt."""
    return _prompt_path("figma-batch-enrich.md")


def finalize_prompt_path() -> Path:
    """Return the path to the bundled ``figma-section-finalize.md`` prompt."""
    return _prompt_path("figma-section-finalize.md")


# ---------------------------------------------------------------------------
# Claude invocation
# ---------------------------------------------------------------------------


class ClaudeResult(pydantic.BaseModel):
    """Metrics extracted from a ``claude -p`` stream-json run."""

    exit_code: int = 0
    turns: int = 0
    cost_usd: float = 0.0
    duration_ms: int = 0
    is_error: bool = False
    stop_reason: str = ""


def effort_flags(model: str, effort: str | None) -> list[str]:
    """Return the ``--effort`` flags for one Claude invocation.

    Our default model gets an explicit level. Another model gets one only when
    the caller asks, because some models do not support effort.
    """
    if effort is None and model == DEFAULT_MODEL:
        effort = DEFAULT_MODEL_EFFORT
    return ["--effort", effort] if effort else []


def _run_claude(
    prompt: str,
    model: str,
    max_turns: int,
    skip_permissions: bool,
    extra_flags: list[str],
    stream_log_path: Path | None = None,
) -> ClaudeResult:
    """Invoke ``claude -p`` and stream output to stdout/stderr.

    Returns a :class:`ClaudeResult` with metrics parsed from stream-json.
    """
    import json as _json

    cmd = [
        "claude",
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--model",
        model,
        "--max-turns",
        str(max_turns),
        *extra_flags,
    ]
    if skip_permissions:
        cmd.append("--dangerously-skip-permissions")

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin and proc.stdout and proc.stderr

    proc.stdin.write(prompt.encode())
    proc.stdin.close()

    def _relay_stderr() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            sys.stderr.buffer.write(line)
            sys.stderr.buffer.flush()

    t = threading.Thread(target=_relay_stderr, daemon=True)
    t.start()

    import contextlib

    result = ClaudeResult()
    if stream_log_path is not None:
        stream_log_path.parent.mkdir(parents=True, exist_ok=True)
    log_ctx = (
        stream_log_path.open("ab") if stream_log_path is not None else contextlib.nullcontext(None)
    )

    with log_ctx as log_fp:
        for line in proc.stdout:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
            # Persistent stream-json log — flush after each line so it survives
            # CI timeout/cancellation. Independent of shell pipe behavior.
            if log_fp is not None:
                log_fp.write(line)
                log_fp.flush()
            # Parse result event for metrics
            try:
                msg = _json.loads(line)
                if msg.get("type") == "result":
                    result.turns = msg.get("num_turns", 0)
                    result.cost_usd = msg.get("total_cost_usd", 0.0)
                    result.duration_ms = msg.get("duration_ms", 0)
                    result.is_error = msg.get("is_error", False)
                    result.stop_reason = msg.get("stop_reason", "")
            except (ValueError, KeyError):
                pass

    t.join()
    result.exit_code = proc.wait()
    return result


def _claude_heartbeat_seconds() -> int:
    return env_interval_seconds("FIGMACLAW_CLAUDE_RUN_HEARTBEAT_SECONDS", 30)


def _invoke_claude_observed(
    *,
    obs: StructuredObs,
    prompt: str,
    model: str,
    max_turns: int,
    skip_permissions: bool,
    stream_log_path: Path,
    file_path: Path,
    repo_dir: Path,
    mode: str,
    frames: int,
    invocation: str,
    heartbeat_interval_s: int,
    effort: str | None,
) -> tuple[ClaudeResult, float]:
    rel = _enrichment_rel_path(repo_dir, file_path)
    start = time.monotonic()
    fields: dict[str, object] = {
        "file": rel,
        "mode": mode,
        "frames": frames,
        "invocation": invocation,
        "model": model,
        "max_turns": max_turns,
    }
    obs.emit("claude_start", **fields)
    with sync_heartbeat(
        obs,
        event="claude_heartbeat",
        start=start,
        interval_s=heartbeat_interval_s,
        fields=fields,
    ):
        rc = _run_claude(
            prompt=prompt,
            model=model,
            max_turns=max_turns,
            skip_permissions=skip_permissions,
            extra_flags=effort_flags(model, effort),
            stream_log_path=stream_log_path,
        )
    dur = time.monotonic() - start
    obs.emit(
        "claude_end",
        **fields,
        duration_s=round(dur, 3),
        exit_code=rc.exit_code,
        turns=rc.turns,
        cost_usd=f"{rc.cost_usd:.4f}",
        claude_duration_ms=rc.duration_ms,
        stop_reason=rc.stop_reason or "none",
        is_error=rc.is_error,
    )
    return rc, dur


# ---------------------------------------------------------------------------
# Click command
# ---------------------------------------------------------------------------


@click.command("claude-run")
@click.argument("target", type=click.Path(exists=True, path_type=Path))
@click.option(
    "--prompt-file",
    type=click.Path(exists=True, path_type=Path),
    default=None,
    help="Prompt template file. Defaults to bundled figma-batch-enrich.md.",
)
@click.option(
    "--prompt",
    "prompt_text",
    default=None,
    help="Inline prompt template (overrides --prompt-file).",
)
@click.option(
    "--model",
    default=DEFAULT_MODEL,
    help="Claude model.",
)
@click.option(
    "--effort",
    type=click.Choice(["low", "medium", "high", "xhigh", "max"]),
    default=None,
    help=f"Claude effort level. Defaults to {DEFAULT_MODEL_EFFORT} for the default model; "
    "other models keep their own default.",
)
@click.option(
    "--max-turns",
    type=int,
    default=50,
    help="Max turns (needs headroom for tool use + subagent round-trips).",
)
@click.option(
    "--glob",
    "glob_pattern",
    default="**/*.md",
    help="Glob for directory mode.",
)
@click.option("--changed-only", is_flag=True, help="Only process git-changed files.")
@click.option(
    "--needs-enrichment",
    is_flag=True,
    help="Filter to files needing enrichment (missing enriched_hash).",
)
@click.option(
    "--min-frames",
    type=int,
    default=0,
    help="Only process files with at least N frames (use with --needs-enrichment).",
)
@click.option(
    "--max-frames",
    type=int,
    default=0,
    help="Only process files with at most N frames (use with --needs-enrichment). 0 = no limit.",
)
@click.option(
    "--max-files",
    type=int,
    default=0,
    help="Limit to N files (0 = unlimited).",
)
@click.option(
    "--section-mode",
    is_flag=True,
    help="For large pages (>80 frames), enrich one section at a time.",
)
@click.option("--dry-run", is_flag=True, help="Print file list without calling claude.")
@click.option(
    "--skip-permissions/--no-skip-permissions",
    default=True,
    help="Pass --dangerously-skip-permissions to claude (default: on for CI).",
)
@click.pass_context
def claude_run_cmd(
    ctx: click.Context,
    target: Path,
    prompt_file: Path | None,
    prompt_text: str | None,
    model: str,
    effort: str | None,
    max_turns: int,
    glob_pattern: str,
    changed_only: bool,
    needs_enrichment: bool,
    min_frames: int,
    max_frames: int,
    max_files: int,
    section_mode: bool,
    dry_run: bool,
    skip_permissions: bool,
) -> None:
    """Launch claude -p for single-file or batch enrichment.

    TARGET is a file or directory to process. Each file is enriched
    individually with commit+push after each success.

    With --section-mode, large pages (>80 frames) are enriched one section at
    a time. Each section gets its own Claude invocation and commit. After all
    sections are done, a finalization step writes the page summary + mermaid
    and calls mark-enriched.

    Outputs stream-json to stdout — pipe through ``figmaclaw stream-format``
    for human-readable CI logs.
    """
    repo_dir = Path(ctx.obj["repo_dir"])
    if not target.is_absolute():
        target = repo_dir / target

    # Stream-json log: persistent, flushed per line, resilient to timeout
    stream_log = repo_dir / STREAM_JSON_LOG
    obs = StructuredObs("SYNC_OBS_CLAUDE_RUN", err=True)
    heartbeat_interval_s = _claude_heartbeat_seconds()

    # Resolve prompt template
    if prompt_text:
        template = prompt_text
    elif prompt_file:
        template = prompt_file.read_text()
    else:
        template = default_prompt_path().read_text()

    collect_start = time.monotonic()
    obs.emit(
        "collect_start",
        target=_enrichment_rel_path(repo_dir, target),
        changed_only=changed_only,
        needs_enrichment=needs_enrichment,
        min_frames=min_frames,
        max_frames=max_frames,
    )
    files = collect_files(
        target,
        glob_pattern,
        changed_only,
        needs_enrichment,
        min_frames=min_frames,
        max_frames=max_frames,
        repo_dir=repo_dir,
    )
    obs.emit(
        "collect_end",
        duration_s=round(time.monotonic() - collect_start, 3),
        files_found=len(files),
    )
    if max_files > 0 and len(files) > max_files:
        click.echo(f"[claude-run] limiting to {max_files}/{len(files)} files", err=True)
        files = files[:max_files]

    if not files:
        click.echo("[claude-run] No files found.", err=True)
        sys.exit(0)

    if dry_run:
        click.echo("[claude-run] DRY RUN — files that would be passed to claude:")
        for f in files:
            _, fc = enrichment_info(f, repo_dir=repo_dir)
            if section_mode and fc > SECTION_THRESHOLD:
                sections = pending_sections(f, repo_dir=repo_dir)
                fin = needs_finalization(f, repo_dir=repo_dir)
                click.echo(
                    f"  {f} ({fc} frames, section-mode: {len(sections)} pending sections, finalize={fin})"
                )
                for s in sections:
                    click.echo(
                        f"    section {s['node_id']} ({s['name']}): {s['pending_frames']} pending"
                    )
            else:
                click.echo(f"  {f} ({fc} frames)")
        sys.exit(0)

    # ---- figmaclaw#26+#27: adaptive budget + explicit verdict counters ----
    #
    # Counters are observable end-of-run state. Every exit path computes the
    # verdict from these and only these — no hidden state, no inference from
    # logs. See figmaclaw.verdict for the full decision table.
    total = len(files)
    files_selected = total
    work_attempted = 0
    errors = 0
    skipped_no_work = 0
    stuck = 0
    budget_exhausted = False
    budget_stop_reason: str | None = None
    phantom_files: list[str] = []
    stuck_files: list[str] = []
    dispatch_crashed = False

    # Sha snapshot before any work — used to count commits that actually
    # landed, which is the only honest signal that useful work was done.
    start_sha = head_sha(repo_dir)
    run_start = time.monotonic()
    run_id = datetime.now(UTC).isoformat()
    obs.emit(
        "run_start",
        files_selected=len(files),
        target=_enrichment_rel_path(repo_dir, target),
        section_mode=section_mode,
        model=model,
        max_turns=max_turns,
        heartbeat_interval_s=heartbeat_interval_s,
    )

    # Load per-mode rolling histories from the enrichment log. These are
    # "prior knowledge" from past runs; within this run we append to them
    # after each successful batch so the next decision uses the freshest
    # per-frame time.
    enrich_log_path = repo_dir / ENRICHMENT_LOG
    history_batch = load_per_frame_history(enrich_log_path, "batch")
    history_whole = load_per_frame_history(enrich_log_path, "whole-page")
    history_finalize = load_per_frame_history(enrich_log_path, "finalize")

    def _budget_check(planned_frames: int, mode: str) -> BudgetDecision:
        """Call the pure budget function with the right history for *mode*."""
        if mode == "batch":
            hist = history_batch
        elif mode == "whole-page":
            hist = history_whole
        else:
            hist = history_finalize
        return decide_next_batch(
            elapsed_seconds=time.monotonic() - run_start,
            planned_frames=max(planned_frames, 1),
            per_frame_history=hist,
        )

    def _record_success(mode: str, frames: int, dur_s: float) -> None:
        """Append this batch's per-frame time to the in-run rolling history."""
        nonlocal work_attempted
        work_attempted += 1
        if frames <= 0 or dur_s <= 0:
            return
        per_frame = dur_s / frames
        if mode == "batch":
            history_batch.append(per_frame)
        elif mode == "whole-page":
            history_whole.append(per_frame)
        else:
            history_finalize.append(per_frame)

    def _pull_latest(phase: str, file_path: Path) -> None:
        pull_start = time.monotonic()
        obs.emit(
            "git_pull_start",
            phase=phase,
            file=_enrichment_rel_path(repo_dir, file_path),
        )
        result = subprocess.run(["git", "pull", "--no-rebase"], capture_output=True)
        obs.emit(
            "git_pull_end",
            phase=phase,
            file=_enrichment_rel_path(repo_dir, file_path),
            duration_s=round(time.monotonic() - pull_start, 3),
            returncode=result.returncode,
        )

    try:
        for i, file_path in enumerate(files, 1):
            if budget_exhausted:
                break

            # Pull latest to avoid re-enriching files another run already handled.
            # Each Claude invocation pushes after commit, so concurrent/sequential
            # runs may have enriched files since our initial checkout.
            _pull_latest("before_file_selection", file_path)

            # Re-check after pull — file may now have enriched_hash
            selector_start = time.monotonic()
            obs.emit(
                "selector_start",
                index=i,
                total=total,
                file=_enrichment_rel_path(repo_dir, file_path),
            )
            needs_it, frame_count = enrichment_info(file_path, repo_dir=repo_dir)
            obs.emit(
                "selector_end",
                index=i,
                total=total,
                file=_enrichment_rel_path(repo_dir, file_path),
                needs_enrichment=needs_it,
                frame_count=frame_count,
                duration_s=round(time.monotonic() - selector_start, 3),
            )
            if not needs_it:
                click.echo(
                    f"[claude-run] [{i}/{total}] skip (already enriched): {file_path}",
                    err=True,
                )
                continue

            if section_mode and frame_count > SECTION_THRESHOLD:
                # Batch mode: describe up to 80 pending frames per Claude invocation
                # using write-descriptions (cross-section, mechanical row updates).
                batch_template = _prompt_path("figma-sections-batch.md").read_text()
                scan_start = time.monotonic()
                obs.emit(
                    "section_scan_start",
                    file=_enrichment_rel_path(repo_dir, file_path),
                    phase="initial",
                )
                sections = pending_sections(file_path, repo_dir=repo_dir)
                fin_needed = needs_finalization(file_path, repo_dir=repo_dir)
                obs.emit(
                    "section_scan_end",
                    file=_enrichment_rel_path(repo_dir, file_path),
                    phase="initial",
                    pending_sections=len(sections),
                    finalization_needed=fin_needed,
                    duration_s=round(time.monotonic() - scan_start, 3),
                )

                if not sections and not fin_needed:
                    candidate = _classify_no_work_candidate(file_path, repo_dir=repo_dir)
                    if candidate == "schema-only":
                        click.echo(
                            f"[claude-run] [{i}/{total}] skip (schema-only candidate): {file_path}",
                            err=True,
                        )
                        continue
                    if candidate == "llm-marker-only":
                        click.echo(
                            f"[claude-run] [{i}/{total}] skip (LLM-marker-only candidate): {file_path}",
                            err=True,
                        )
                        continue
                    if candidate == "malformed-frontmatter":
                        click.echo(
                            f"[claude-run] [{i}/{total}] MALFORMED FRONTMATTER: {file_path} — "
                            f"cannot classify no-work candidate safely; failing closed (row 5).",
                            err=True,
                        )
                        skipped_no_work += 1
                        phantom_files.append(str(file_path))
                        break
                    if candidate == "unreadable":
                        click.echo(
                            f"[claude-run] [{i}/{total}] UNREADABLE FILE: {file_path} — "
                            f"cannot classify no-work candidate safely; failing closed (row 5).",
                            err=True,
                        )
                        skipped_no_work += 1
                        phantom_files.append(str(file_path))
                        break

                    # figmaclaw#27 row 5: selector said this file needs enrichment,
                    # but the dispatcher has no work for it. This remains a hard RED
                    # for true selector/dispatcher disagreement.
                    click.echo(
                        f"[claude-run] [{i}/{total}] PHANTOM SELECTION: "
                        f"{file_path} — enrichment_info says needs_enrichment=True "
                        f"(frame_count={frame_count}) but pending_sections is empty "
                        f"AND finalization not needed. Selector/dispatcher "
                        f"disagreement — see figmaclaw#27 row 5.",
                        err=True,
                    )
                    skipped_no_work += 1
                    phantom_files.append(str(file_path))
                    break

                total_pending = sum(int(s["pending_frames"]) for s in sections)
                click.echo(
                    f"[claude-run] [{i}/{total}] batch-mode: {file_path} "
                    f"({total_pending} pending frames across {len(sections)} sections)",
                    err=True,
                )

                chunk_num = 0
                while sections:
                    chunk_num += 1
                    total_pending = sum(int(s["pending_frames"]) for s in sections)
                    before_pending_ids = pending_frame_node_ids(file_path, repo_dir=repo_dir)

                    # figmaclaw#26: adaptive budget check BEFORE the expensive call
                    decision = _budget_check(total_pending, mode="batch")
                    click.echo(decision.reason, err=True)
                    if not decision.should_start:
                        budget_exhausted = True
                        budget_stop_reason = decision.reason
                        click.echo(
                            f"[claude-run] [{i}/{total}] budget exhausted — "
                            f"stopping cleanly before hard cap",
                            err=True,
                        )
                        break

                    section_names = ", ".join(str(s["name"]) for s in sections[:5]) + (
                        f" +{len(sections) - 5} more" if len(sections) > 5 else ""
                    )

                    click.echo(
                        f"[claude-run] [{i}/{total}] batch {chunk_num} "
                        f"({total_pending} pending): {section_names}",
                        err=True,
                    )
                    prompt = build_prompt(
                        batch_template,
                        file_path,
                        [file_path],
                        section_list=section_names,
                    )
                    rc, dur = _invoke_claude_observed(
                        obs=obs,
                        prompt=prompt,
                        model=model,
                        max_turns=max_turns,
                        skip_permissions=skip_permissions,
                        stream_log_path=stream_log,
                        file_path=file_path,
                        repo_dir=repo_dir,
                        mode="batch",
                        frames=total_pending,
                        invocation=f"batch-{chunk_num}",
                        heartbeat_interval_s=heartbeat_interval_s,
                        effort=effort,
                    )
                    ok = rc.exit_code == 0
                    _log_enrichment(
                        repo_dir,
                        file_path,
                        "batch",
                        total_pending,
                        dur,
                        ok,
                        claude=rc,
                        run_id=run_id,
                    )
                    if not ok:
                        click.echo(
                            f"[claude-run] [{i}/{total}] batch FAILED "
                            f"(exit {rc.exit_code}, {dur:.0f}s): {file_path}",
                            err=True,
                        )
                        work_attempted += 1
                        errors += 1
                        break
                    click.echo(
                        f"[claude-run] [{i}/{total}] batch OK ({dur:.0f}s): {file_path}",
                        err=True,
                    )
                    _record_success("batch", total_pending, dur)

                    # Re-check pending after commit.
                    # If unresolved frame IDs didn't change, this run made no
                    # progress on this file; stop immediately to avoid loops.
                    _pull_latest("after_batch", file_path)
                    scan_start = time.monotonic()
                    obs.emit(
                        "section_scan_start",
                        file=_enrichment_rel_path(repo_dir, file_path),
                        phase="after_batch",
                    )
                    sections = pending_sections(file_path, repo_dir=repo_dir)
                    after_pending_ids = pending_frame_node_ids(file_path, repo_dir=repo_dir)
                    obs.emit(
                        "section_scan_end",
                        file=_enrichment_rel_path(repo_dir, file_path),
                        phase="after_batch",
                        pending_sections=len(sections),
                        pending_frames=len(after_pending_ids),
                        duration_s=round(time.monotonic() - scan_start, 3),
                    )
                    if after_pending_ids and after_pending_ids == before_pending_ids:
                        click.echo(
                            f"[claude-run] [{i}/{total}] NO-PROGRESS: unresolved frame set "
                            f"did not change after batch {chunk_num} "
                            f"({len(after_pending_ids)} frames). "
                            f"Stopping file to prevent same-run retry loops.",
                            err=True,
                        )
                        _log_enrichment(
                            repo_dir,
                            file_path,
                            "stuck",
                            len(after_pending_ids),
                            0,
                            False,
                            run_id=run_id,
                        )
                        tombstoned = _record_tombstones(file_path, repo_dir, after_pending_ids)
                        if tombstoned:
                            click.echo(
                                f"[claude-run] [{i}/{total}] recorded {tombstoned} tombstone(s) "
                                f"in unresolvable_frames — these frames will be skipped on "
                                f"future runs until their Figma content hash changes.",
                                err=True,
                            )
                        stuck += 1
                        stuck_files.append(str(file_path))
                        break

                if budget_exhausted:
                    break  # out of outer for

                # All frames described → finalize (page summary + intros + mermaid)
                if needs_finalization(file_path, repo_dir=repo_dir):
                    decision = _budget_check(frame_count, mode="finalize")
                    click.echo(decision.reason, err=True)
                    if not decision.should_start:
                        budget_exhausted = True
                        budget_stop_reason = decision.reason
                        click.echo(
                            f"[claude-run] [{i}/{total}] budget exhausted "
                            f"before finalize — stopping cleanly",
                            err=True,
                        )
                        break

                    click.echo(
                        f"[claude-run] [{i}/{total}] finalizing: {file_path}",
                        err=True,
                    )
                    fin_template = finalize_prompt_path().read_text()
                    prompt = build_prompt(fin_template, file_path, [file_path])
                    rc, dur = _invoke_claude_observed(
                        obs=obs,
                        prompt=prompt,
                        model=model,
                        max_turns=max_turns,
                        skip_permissions=skip_permissions,
                        stream_log_path=stream_log,
                        file_path=file_path,
                        repo_dir=repo_dir,
                        mode="finalize",
                        frames=frame_count,
                        invocation="finalize",
                        heartbeat_interval_s=heartbeat_interval_s,
                        effort=effort,
                    )
                    ok = rc.exit_code == 0
                    _log_enrichment(
                        repo_dir,
                        file_path,
                        "finalize",
                        frame_count,
                        dur,
                        ok,
                        claude=rc,
                        run_id=run_id,
                    )
                    if not ok:
                        click.echo(
                            f"[claude-run] [{i}/{total}] finalize FAILED "
                            f"(exit {rc.exit_code}, {dur:.0f}s): {file_path}",
                            err=True,
                        )
                        work_attempted += 1
                        errors += 1
                    else:
                        click.echo(
                            f"[claude-run] [{i}/{total}] finalize OK ({dur:.0f}s): {file_path}",
                            err=True,
                        )
                        _record_success("finalize", frame_count, dur)
            else:
                # Standard whole-page enrichment
                decision = _budget_check(frame_count, mode="whole-page")
                click.echo(decision.reason, err=True)
                if not decision.should_start:
                    budget_exhausted = True
                    budget_stop_reason = decision.reason
                    click.echo(
                        f"[claude-run] [{i}/{total}] budget exhausted — "
                        f"stopping cleanly before hard cap",
                        err=True,
                    )
                    break

                click.echo(
                    f"[claude-run] [{i}/{total}] enriching: {file_path} ({frame_count} frames)",
                    err=True,
                )
                prompt = build_prompt(template, file_path, [file_path])
                rc, dur = _invoke_claude_observed(
                    obs=obs,
                    prompt=prompt,
                    model=model,
                    max_turns=max_turns,
                    skip_permissions=skip_permissions,
                    stream_log_path=stream_log,
                    file_path=file_path,
                    repo_dir=repo_dir,
                    mode="whole-page",
                    frames=frame_count,
                    invocation="whole-page",
                    heartbeat_interval_s=heartbeat_interval_s,
                    effort=effort,
                )
                ok = rc.exit_code == 0
                _log_enrichment(
                    repo_dir,
                    file_path,
                    "whole-page",
                    frame_count,
                    dur,
                    ok,
                    claude=rc,
                    run_id=run_id,
                )
                if not ok:
                    click.echo(
                        f"[claude-run] [{i}/{total}] FAILED "
                        f"(exit {rc.exit_code}, {dur:.0f}s): {file_path}",
                        err=True,
                    )
                    work_attempted += 1
                    errors += 1
                else:
                    click.echo(
                        f"[claude-run] [{i}/{total}] OK "
                        f"({dur:.0f}s, {frame_count} frames): {file_path}",
                        err=True,
                    )
                    _record_success("whole-page", frame_count, dur)
    except Exception as exc:
        # figmaclaw#27 row 8: unhandled exception escapes the dispatch loop.
        # Surface as RED but still compute + write the verdict so the step
        # summary has as much context as possible.
        import traceback

        click.echo(
            f"[claude-run] CRASH in dispatch loop: {type(exc).__name__}: {exc}",
            err=True,
        )
        traceback.print_exc(file=sys.stderr)
        dispatch_crashed = True
        errors += 1

    # ---- Compute verdict and exit ----
    commits_made = count_commits_since(start_sha, repo_dir)
    verdict = compute_verdict(
        files_selected=files_selected,
        work_attempted=work_attempted,
        commits_made=commits_made,
        errors=errors,
        budget_exhausted=budget_exhausted,
        skipped_no_work=skipped_no_work,
        stuck=stuck,
    )
    if dispatch_crashed:
        verdict = RunVerdict(
            label="RED (dispatch crash)",
            exit_code=EXIT_RED,
            row="row 8",
        )

    click.echo(
        f"[claude-run] Done: files_selected={files_selected} "
        f"work_attempted={work_attempted} commits_made={commits_made} "
        f"errors={errors} budget_exhausted={str(budget_exhausted).lower()} "
        f"skipped_no_work={skipped_no_work} stuck={stuck}",
        err=True,
    )
    click.echo(f"[claude-run] Verdict ({verdict.row}): {verdict.label}", err=True)
    obs.emit(
        "run_end",
        duration_s=round(time.monotonic() - run_start, 3),
        files_selected=files_selected,
        work_attempted=work_attempted,
        commits_made=commits_made,
        errors=errors,
        budget_exhausted=budget_exhausted,
        skipped_no_work=skipped_no_work,
        stuck=stuck,
        verdict=verdict.label,
        verdict_row=verdict.row,
    )

    summary = format_step_summary(
        verdict=verdict,
        files_selected=files_selected,
        work_attempted=work_attempted,
        commits_made=commits_made,
        errors=errors,
        budget_exhausted=budget_exhausted,
        skipped_no_work=skipped_no_work,
        stuck=stuck,
        phantom_files=phantom_files or None,
        stuck_files=stuck_files or None,
        budget_stop_reason=budget_stop_reason,
    )
    write_step_summary(summary)

    sys.exit(verdict.exit_code)
