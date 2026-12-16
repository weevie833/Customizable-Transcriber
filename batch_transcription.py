"""Off-Peak Mode: submits a whole Transcribe run to the provider's async
Batch API (Gemini's `client.batches`, Anthropic's `client.messages.batches`)
instead of calling the model once per image in real time the way
`core.py`'s `run_batch()` does. In exchange for giving up live per-image
delivery, both providers bill roughly half the standard per-token rate.

Deliberately its own top-level module, not folded into core.py/run_support.py
-- this is the entire new-capability surface for Off-Peak Mode. A reviewer
can read this one file top to bottom without re-reviewing the already-
reviewed real-time run path those two modules own.

Concurrency model: reuses app_state.state/lock/stop_event exactly as a
real-time run does -- see handlers/transcribe_offpeak.py's run_off_peak()
for the reservation, which mirrors handlers/transcribe_run.py's
run_transcription() line for line. There is no second lock and no second
"is something running" concept here; v1 supports exactly one active
operation (Now or Off-Peak) at a time, so occupying state["running"] for
the whole life of the batch job is correct, not a simplification that
will need undoing later.

Per-item identifiers sent to the provider (Gemini's InlinedRequest.metadata,
Anthropic's Request.custom_id) are plain positional indices ("0", "1", "2",
...), never a filename -- this sidesteps any question of sanitizing a
user-controlled filename into a provider-facing identifier field, since a
positional index has no user-controlled content in it at all. A local list
(built once, in the same source_files() order run_batch() itself would use)
maps index -> filename for matching results back up once the batch
completes.

Everything here lives in app_state.state for exactly as long as the process
does -- see that module's own comment on the off_peak/batch_provider/
batch_job_id/batch_counts fields -- EXCEPT the small amount of non-secret
job metadata (provider, model, job id, submission time, status) mirrored to
app_state.OFF_PEAK_JOB_FILE at each stage of a job's lifecycle. That was a
deliberate v1 scope decision to write nothing at all (see reviews/CODEX_REVIEW.md
finding H-1 / reviews/HUMAN_DECISIONS.md HD-1 for why it was revisited): a batch job
can run for hours, and a Stop request that the provider never actually
confirmed -- or an app restart/crash mid-batch -- used to leave no trace
anywhere that a real, possibly still-running (and still billing) provider
job existed. The API key itself is never written to this file, or anywhere
else this app persists to disk.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

import anthropic
import httpx
from google import genai
from google.genai import types as genai_types

from app_state import (
    add_test_log,
    clear_off_peak_job_state,
    clear_test_off_peak_job_state,
    lock,
    state,
    stop_event,
    test_lock,
    test_state,
    test_stop_event,
    write_off_peak_job_state,
    write_test_off_peak_job_state,
)
from customizable_transcriber import page_zoom, stop_reasons, usage_ledger
from customizable_transcriber.core import (
    _TRUNCATION_NOTICE,
    BATCH_REQUEST_TIMEOUT_SECONDS,
    DEFAULT_MODEL,
    FILE_TYPE_MIME,
    USER_INSTRUCTION,
    ImageResult,
    _is_transient_provider_error,
    api_key,
    claude_api_key,
    count_failures,
    display_name,
    ensure_key_matches_model,
    gemini_sampling_kwargs,
    humanize_provider_error,
    image_problem,
    image_problem_log_line,
    incomplete_summary_suffix,
    keeps_line_structure,
    physical_neighbors,
    provider_for_model,
    render_entry,
    sniff_file_type,
    source_files,
    validate_batch_source_file,
)
from customizable_transcriber.page_check import apply_page_check
from customizable_transcriber.year_check import apply_year_check
from profiles_store import PROJECT_DIR
from run_support import (
    approved_profile,
    build_system_prompt,
    extensions_for_file_type,
    file_type_display,
    preflight_source_file_type,
    resolved_source_folder,
    selected_file_type,
    write_docx,
)

# Empirically measured this session against a real archival page scan, at
# Gemini's HIGH media-resolution tier (today's implicit default for a
# real-time call) -- confirmed FLAT regardless of the source image's own
# pixel dimensions, since Gemini normalizes an image's token cost
# server-side before billing (see the plan this feature was built from).
# Applied to every Gemini model, not just the one actually measured
# (gemini-3.1-pro-preview) -- this is a directional/blunt estimate by
# explicit design choice, not a precise per-model figure.
GEMINI_IMAGE_TOKENS_ESTIMATE = 1074

# Anthropic's own documented pricing formula is tokens ≈ (width_px *
# height_px) / 750, with an image above ~1568px on its long edge resized
# down to that before billing. Not measured directly in this app -- no
# Anthropic key was available to verify against when this was built (see
# the plan). Computed here from a typical 4:3 archival photo capped at that
# long-edge limit, aspect ratio preserved (1568 x 1176).
CLAUDE_IMAGE_TOKENS_ESTIMATE = round(1568 * 1176 / 750)

OFF_PEAK_DISCOUNT_DESCRIPTION = "roughly half the standard per-token rate for both input and output"


def estimate_off_peak_savings(image_count: int, page_layout: str, model: str) -> str:
    """A deliberately blunt, directional cost-savings estimate -- no
    maintained per-model $/token pricing table, since that would need to be
    kept in sync with provider pricing pages indefinitely (see the plan).
    Varies with volume (image_count) and page layout (from the profile's
    own pb_answers.fields.pageLayout, read server-side by the caller) and
    names the model implicitly via which of the two token-per-image
    constants above applies."""
    if image_count <= 0:
        return "Select a source folder to see an off-peak cost estimate."
    per_image = (
        CLAUDE_IMAGE_TOKENS_ESTIMATE if provider_for_model(model) == "claude" else GEMINI_IMAGE_TOKENS_ESTIMATE
    )
    total_tokens = image_count * per_image
    if page_layout == "one_page":
        page_note = "each image ≈1 register page, per this profile"
    elif page_layout == "two_facing":
        page_note = "each image ≈2 facing pages, per this profile"
    else:
        page_note = "page layout not specified in this profile"
    return (
        f"≈{image_count:,} image(s) found ({page_note}) → roughly {total_tokens:,} image tokens at "
        f"your selected model's standard detail level. Off-peak batch processing is typically billed "
        f"at {OFF_PEAK_DISCOUNT_DESCRIPTION}."
    )

# How often the background thread polls the provider for status while a
# batch is in flight. Aggregate-only progress (succeeded/failed/incomplete
# counts), not per-image -- neither provider's batch status API exposes
# which specific item just finished, only running totals (see the plan's
# own note on this). Short enough that Stop -- which this loop notices
# cooperatively, the same way run_batch() checks cancel_requested() between
# images -- takes effect promptly; long enough not to hammer either
# provider's status endpoint over what could be a multi-hour job.
POLL_INTERVAL_SECONDS = 30

# A poll only *checks* the job's status -- it doesn't touch the job itself,
# so a transient failure here (a 503 while Google/Anthropic's status
# endpoint is momentarily overloaded, a network blip) says nothing about
# whether the actual batch job is healthy. Confirmed the hard way: an
# overnight run's job reached JOB_STATE_SUCCEEDED hours after this loop had
# already aborted on a single failed poll and reported the whole run as a
# fatal error. The job id is now persisted (see app_state.OFF_PEAK_JOB_FILE)
# so it survives that failure for manual provider-console recovery, but this
# app still has no way to *reconnect and keep watching* it automatically --
# see the module docstring. Tolerating a bounded run of consecutive
# transient poll failures before giving up avoids throwing away an
# otherwise-healthy multi-hour job over one bad status check, while still
# surfacing a real, sustained outage rather than polling silently forever.
# 20 x POLL_INTERVAL_SECONDS(30s) = 10 minutes of continuous transient
# failures tolerated -- generous relative to the blips this is meant to
# absorb, short relative to a run that can span many hours. Deliberately the
# same duration as CANCELLATION_CONFIRMATION_TIMEOUT_SECONDS below -- both
# are "how long is it reasonable to keep trying before telling the user we
# genuinely don't know" bounds, just triggered by different conditions (a
# run of failures here; simply never reaching a terminal state there).
MAX_CONSECUTIVE_POLL_FAILURES = 20

# How long to keep polling after Stop is pressed before giving up on
# confirmation and reporting the cancellation as unconfirmed rather than
# claiming success -- see reviews/CODEX_REVIEW.md finding H-1 / reviews/HUMAN_DECISIONS.md
# HD-1. Before this, the poll loop broke out the instant `cancelled` was
# set, regardless of whether the very next status check (or even a FAILED
# status check) actually confirmed the provider had stopped the job -- a
# false "cancelled" could be reported while the job kept running, and
# possibly billing, on the provider's own servers.
CANCELLATION_CONFIRMATION_TIMEOUT_SECONDS = 600

# Explicit, bounded timeouts for every provider call this module makes --
# see reviews/CODEX_REVIEW.md finding M-3 / reviews/HUMAN_DECISIONS.md. Before this, both
# SDK clients were constructed with no timeout at all, so a network stall
# during submission, polling, cancellation, or result retrieval could hang
# indefinitely (the SDK's own default, if any, was never a deliberate choice
# this app made). Two tiers, not one uniform value:
#
# - Submission (uploads every image's full bytes in one request) and result
#   collection (downloads every response) are genuinely heavy transfers --
#   they get the same generous bound run_batch()'s own real-time per-image
#   calls already use (BATCH_REQUEST_TIMEOUT_SECONDS).
# - Status polling and cancellation are small, fixed-size requests. A much
#   shorter bound catches a hung connection quickly instead of waiting up to
#   10 minutes for what should be a sub-second round trip, and keeps Stop
#   (which this loop only checks between polls) responsive. Comfortably
#   above POLL_INTERVAL_SECONDS so a normal poll is never mistaken for a
#   timeout.
BATCH_SUBMIT_TIMEOUT_SECONDS = BATCH_REQUEST_TIMEOUT_SECONDS
BATCH_STATUS_TIMEOUT_SECONDS = 60


def _gemini_client(key: str, timeout_seconds: float) -> genai.Client:
    return genai.Client(
        api_key=key, http_options=genai_types.HttpOptions(timeout=int(timeout_seconds * 1000))
    )


def _claude_client(key: str, timeout_seconds: float) -> anthropic.Anthropic:
    return anthropic.Anthropic(api_key=key, timeout=timeout_seconds)


def _is_transient_poll_error(exc: Exception) -> bool:
    """_is_transient_provider_error() plus a network-level timeout. Gemini's
    SDK lets httpx.TimeoutException propagate raw rather than wrapping it in
    its own error type (confirmed: xls_conversion/ai_parser.py and
    handlers/profiles.py already catch httpx.TimeoutException directly for
    the same reason), so relying on _is_transient_provider_error() alone
    here would treat a single Gemini status-check timeout as fatal while an
    equivalent Claude timeout -- wrapped in anthropic.APITimeoutError, a
    subclass of APIConnectionError -- already gets this loop's normal
    bounded retry-and-backoff treatment. A timed-out status *check* says
    nothing about the batch job itself, same reasoning as every other
    transient error this loop already tolerates."""
    return _is_transient_provider_error(exc) or isinstance(exc, httpx.TimeoutException)


def _log_timestamp() -> str:
    """A run_batch()-style per-image log line is self-explanatory on its
    own ("[3/10] Processing x.jpg") because the next line follows within
    seconds. An off-peak job's log lines can be hours apart with nothing in
    between, so unlike core.py's real-time log() calls, these are worth a
    wall-clock timestamp -- otherwise "batch submitted" and "batch
    completed" read as if they happened back to back."""
    return datetime.now().strftime("%H:%M:%S")


class SubmissionStopped(Exception):
    """Stop was pressed before the batch was sent: nothing reached the
    provider, so there is nothing to cancel (CODEX_REVIEW_2.md M-4)."""


def _check_stop(should_stop) -> None:
    if should_stop is not None and should_stop():
        raise SubmissionStopped()


def _send_if_not_stopped(before_send) -> None:
    """The last check before the billable create call. before_send takes the
    same lock the Stop handler takes and marks the run as submitting, so a
    Stop either lands before this (nothing sent) or is known to have arrived
    during sending (cancelled through the normal poll path once the job id
    is back)."""
    if before_send is not None and not before_send():
        raise SubmissionStopped()


class BatchSubmissionError(RuntimeError):
    """Raised when building/validating/submitting the batch itself fails --
    before any per-image outcome exists, so this always aborts the whole
    job (same as run_batch()'s very first image failing) rather than being
    recorded as one failed image among many, unlike a single image's own
    transcription failing inside an otherwise-successful batch, which is
    recorded in the per-image results instead."""


# Aggregate batch-capacity caps -- see reviews/CODEX_REVIEW.md finding M-2 /
# reviews/HUMAN_DECISIONS.md HD-2. MAX_BATCH_IMAGE_BYTES (core.py) already bounds
# any *one* source file, but nothing bounded the batch as a whole: Gemini's
# submit_gemini_batch() keeps every image's raw bytes in one in-memory
# request list, and Claude's submit_claude_batch() additionally base64-
# encodes each one (~1.33x expansion) and keeps that expanded string too --
# a folder of many individually-valid files could still exhaust host memory
# before a single byte ever reaches the provider. Both caps are enforced by
# validated_images() below, before any file's contents are read (a
# Path.stat() call reads only metadata) -- a batch that exceeds either is
# rejected outright with a clear count/size, same as a single oversized file
# already is.
#
# These are directional defaults, not measured against this app's own real
# workloads -- reasonable starting points for a local single-user tool with
# a typical consumer-machine memory budget (a few GB free), not a precise
# capacity plan. Worth revisiting with real numbers (largest legitimate
# batch size, minimum target host memory) if they turn out to be too tight
# or too loose in practice.
MAX_BATCH_IMAGE_COUNT = 1000
# Expressed as a raw-bytes ceiling on the SUM of every source file's own
# size -- Claude's base64 expansion (~1.33x) on top of this is accepted as
# the cost of using that provider, not built into the number itself, so
# both providers are held to the same real "how many original-file bytes
# can this batch contain" limit.
# Lowered from 2 GB to 500 MB (reviews/CODEX_REVIEW.md M-2 / HD-4): Claude's base64 expansion
# (~1.33x) plus request-serialization copies made 2 GB a real memory-exhaustion risk
# on an ordinary 8 GB machine, and the old number was never measured. Larger folders
# are rejected up front with a message to split them; revisit with measured peak
# memory per provider if this proves too tight.
MAX_BATCH_AGGREGATE_BYTES = 500_000_000  # 500 MB of combined raw source-file bytes


# Anthropic's documented ceiling for one Message Batches create request is
# 256 MB. Images go inline as base64 (4/3 expansion) and every request repeats
# the system prompt, so the raw-byte cap above does not keep a Claude batch
# under it (reviews/CODEX_REVIEW_8.md M-5). Checked before any file is read.
# A small margin is kept for JSON framing.
CLAUDE_BATCH_MAX_REQUEST_BYTES = 250_000_000
_PER_REQUEST_FRAMING_BYTES = 1_024


def estimated_claude_batch_bytes(images: list[Path], system_prompt: str) -> int:
    prompt_bytes = len(json.dumps(system_prompt)) + len(json.dumps(USER_INSTRUCTION))
    total = 0
    for path in images:
        size = path.stat().st_size
        total += 4 * ((size + 2) // 3) + prompt_bytes + _PER_REQUEST_FRAMING_BYTES
    return total


def check_claude_batch_envelope(images: list[Path], system_prompt: str) -> None:
    estimate = estimated_claude_batch_bytes(images, system_prompt)
    if estimate > CLAUDE_BATCH_MAX_REQUEST_BYTES:
        raise BatchSubmissionError(
            f"This batch would be about {estimate / 1_000_000:,.0f} MB once encoded for Claude, over "
            f"Anthropic's {CLAUDE_BATCH_MAX_REQUEST_BYTES // 1_000_000} MB limit for one batch request. "
            "Split the folder into smaller batches (e.g. by sub-folder or date range) and run each one."
        )


def _aggregate_limit_message(total_bytes: int, limit: int, zoom_pages: bool) -> str:
    total_mb = f"{total_bytes / 1_000_000:,.0f}"
    limit_mb = f"{limit / 1_000_000:,.0f}"
    split = "split the folder into smaller batches (e.g. by sub-folder or date range) and run each one separately"
    if not zoom_pages:
        return (
            f"This folder's source images total about {total_mb} MB, over the {limit_mb} MB limit "
            f"for a single off-peak batch. To run it off-peak, {split}."
        )
    # Rende Morti (2026-12-15): a 460 MB folder was refused at 250 MB and the
    # message never said Page zoom had halved the limit, so the user could not
    # see that turning it off would have let the whole folder through.
    full_mb = f"{MAX_BATCH_AGGREGATE_BYTES / 1_000_000:,.0f}"
    reason = (
        f"This folder's source images total about {total_mb} MB, over the {limit_mb} MB limit for a "
        f"single off-peak batch with Page zoom on. Page zoom sends each photo with two enlarged page "
        f"crops, so its limit is half the usual {full_mb} MB."
    )
    if total_bytes <= MAX_BATCH_AGGREGATE_BYTES:
        return f"{reason} To run it off-peak, either turn Page zoom off for this run or {split}."
    return f"{reason} Turning Page zoom off would not be enough for this folder: {split}."


def validated_images(
    image_folder: Path,
    extensions,
    reverse_order: bool = False,
    aggregate_limit: int | None = None,
    zoom_pages: bool = False,
) -> list[Path]:
    """Same discovery + per-file validation run_batch() already applies to
    every image before sending it anywhere -- reused here rather than
    duplicated, so a batch job gets identical symlink/size/type protection
    to a real-time run, not a parallel and potentially weaker check.
    reverse_order threads through to source_files() the same "newest first"
    switch the real-time /run path already honors -- see reviews/CODEX_REVIEW.md
    finding M-1 / run_off_peak_job()'s own reverse_order parameter.

    Also enforces MAX_BATCH_IMAGE_COUNT/MAX_BATCH_AGGREGATE_BYTES (M-2,
    above) -- item count is checked first, cheaply, before touching the
    filesystem at all; the aggregate-byte running total is accumulated
    alongside the existing per-file validate_batch_source_file() calls
    (which already stat() every file) rather than statting each file twice."""
    if aggregate_limit is None:
        aggregate_limit = MAX_BATCH_AGGREGATE_BYTES // 2 if zoom_pages else MAX_BATCH_AGGREGATE_BYTES
    files = source_files(image_folder, extensions, reverse_order=reverse_order)
    if len(files) > MAX_BATCH_IMAGE_COUNT:
        raise BatchSubmissionError(
            f"This folder has {len(files):,} source image(s), over the {MAX_BATCH_IMAGE_COUNT:,}-image "
            "limit for a single off-peak batch. Split it into smaller batches (e.g. by sub-folder or "
            "date range) and run each one separately."
        )
    total_bytes = 0
    for path in files:
        validate_batch_source_file(path, image_folder)
        total_bytes += path.stat().st_size
        if total_bytes > aggregate_limit:
            folder_bytes = sum(other.stat().st_size for other in files)
            raise BatchSubmissionError(_aggregate_limit_message(folder_bytes, aggregate_limit, zoom_pages))
    return files


# ---------------------------------------------------------------------------
# Gemini
# ---------------------------------------------------------------------------

def submit_gemini_batch(
    client: genai.Client, model: str, system_prompt: str, images: list[Path], zoom_pages: bool = False,
    *, should_stop=None, before_send=None,
) -> str:
    requests = []
    for index, path in enumerate(images):
        _check_stop(should_stop)
        data = path.read_bytes()
        detected = sniff_file_type(data)
        if detected is None:
            raise BatchSubmissionError(
                f"{path.name} does not look like a JPEG or PNG file (checked its content, "
                "not just its extension) -- aborting before submission."
            )
        contents: list[object] = [genai_types.Part.from_bytes(data=data, mime_type=FILE_TYPE_MIME[detected])]
        crops = page_zoom.page_crops(data) if zoom_pages else None
        if crops:
            contents += [genai_types.Part.from_bytes(data=crop, mime_type="image/jpeg") for crop in crops]
            contents.append(USER_INSTRUCTION + page_zoom.PAGE_ZOOM_INSTRUCTION)
        else:
            contents.append(USER_INSTRUCTION)
        requests.append(
            genai_types.InlinedRequest(
                model=model,
                contents=contents,
                config=genai_types.GenerateContentConfig(
                    system_instruction=system_prompt, **gemini_sampling_kwargs(model)
                ),
                metadata={"index": str(index)},
            )
        )
    _send_if_not_stopped(before_send)
    job = client.batches.create(
        model=model,
        src=requests,
        # Unique per submission (H-1): if the response is lost, the job can still be
        # found in the provider's own console by this name.
        config=genai_types.CreateBatchJobConfig(
            display_name=f"customizable-transcriber-offpeak-{uuid.uuid4().hex[:12]}"
        ),
    )
    return job.name


_GEMINI_TERMINAL_STATES = frozenset(
    {
        genai_types.JobState.JOB_STATE_SUCCEEDED,
        genai_types.JobState.JOB_STATE_FAILED,
        genai_types.JobState.JOB_STATE_CANCELLED,
        genai_types.JobState.JOB_STATE_PARTIALLY_SUCCEEDED,
        genai_types.JobState.JOB_STATE_EXPIRED,
    }
)


def poll_gemini_batch(client: genai.Client, job_name: str):
    """Returns the raw BatchJob -- callers read .state/.completion_stats/.dest
    themselves; kept as one raw object rather than a bespoke tuple so
    collect_gemini_batch_results() can reuse the same fetch's .dest without a
    second round trip."""
    return client.batches.get(name=job_name)


def gemini_batch_is_terminal(job) -> bool:
    return job.state in _GEMINI_TERMINAL_STATES


def gemini_batch_counts(job) -> dict[str, int]:
    stats = job.completion_stats
    if stats is None:
        return {}
    return {
        "succeeded": int(stats.successful_count or 0),
        "failed": int(stats.failed_count or 0),
        "incomplete": int(stats.incomplete_count or 0),
    }


def cancel_gemini_batch(client: genai.Client, job_name: str) -> None:
    # Best-effort: the job may already have reached a terminal state on the
    # provider's side by the time Stop is noticed, in which case cancel()
    # itself errors -- that's not a failure worth surfacing, since the
    # outcome (job no longer running) is the same either way.
    try:
        client.batches.cancel(name=job_name)
    except Exception:
        pass


_PROVIDER_ITEM_ERROR = (
    "The AI provider could not process this image. The Progress Console shows the provider's message."
)


class ItemError(str):
    """A per-item off-peak error. The string value is a message this app
    wrote and may save; `detail` is the provider's own text, for the live
    Progress Console only (CODEX_REVIEW_2.md M-2). Typed rather than judged
    by its opening words, so provider text that happens to start like one of
    our sentences is never saved."""

    detail: str

    def __new__(cls, message: str, detail: str = "") -> ItemError:
        value = super().__new__(cls, message)
        value.detail = detail
        return value


def provider_item_error(detail: object) -> ItemError:
    return ItemError(_PROVIDER_ITEM_ERROR, str(detail or ""))


def safe_batch_item_error(error: str) -> str:
    if isinstance(error, ItemError):
        return str.__str__(error)
    return _PROVIDER_ITEM_ERROR


def item_error_for_log(error: str) -> str:
    """What the live log shows: the provider's detail when there is one."""
    if isinstance(error, ItemError) and error.detail:
        return error.detail
    return str.__str__(error)


def collect_gemini_batch_results(job, usage_sink: list | None = None) -> dict[int, tuple[str, str]]:
    """index -> (text, error_message). error_message is "" on success. If
    usage_sink is given, each successful item's token usage is appended to it
    (for the usage ledger); the return value is unchanged."""
    results: dict[int, tuple[str, str]] = {}
    responses = (job.dest.inlined_responses if job.dest else None) or []
    for item in responses:
        meta = item.metadata or {}
        try:
            index = int(meta.get("index", ""))
        except ValueError:
            continue
        if item.error:
            results[index] = ("", provider_item_error(item.error.message or item.error))
        else:
            text = (item.response.text if item.response else "") or ""
            candidates = (getattr(item.response, "candidates", None) or []) if item.response else []
            finish_reason = getattr(candidates[0], "finish_reason", None) if candidates else None
            # Same classification as real-time Gemini (CODEX_REVIEW_2.md H-5).
            saved, error = stop_reasons.finish("gemini", text, finish_reason, _TRUNCATION_NOTICE)
            results[index] = (saved, ItemError(error) if error else "")
            if usage_sink is not None and item.response is not None:
                usage_sink.append(
                    {
                        "index": index,
                        "usage": getattr(item.response, "usage_metadata", None),
                        "finish_reason": finish_reason,
                        "text_chars": len(text),
                    }
                )
    return results


# ---------------------------------------------------------------------------
# Anthropic
# ---------------------------------------------------------------------------

def submit_claude_batch(
    client: anthropic.Anthropic, model: str, system_prompt: str, images: list[Path],
    *, should_stop=None, before_send=None,
) -> str:
    import base64

    requests = []
    for index, path in enumerate(images):
        _check_stop(should_stop)
        data = path.read_bytes()
        detected = sniff_file_type(data)
        if detected is None:
            raise BatchSubmissionError(
                f"{path.name} does not look like a JPEG or PNG file (checked its content, "
                "not just its extension) -- aborting before submission."
            )
        mime_type = FILE_TYPE_MIME[detected]
        encoded = base64.standard_b64encode(data).decode("utf-8")
        source_block = {
            "type": "image",
            "source": {"type": "base64", "media_type": mime_type, "data": encoded},
        }
        requests.append(
            {
                "custom_id": str(index),
                "params": {
                    "model": model,
                    "max_tokens": 64000,
                    "output_config": {"effort": "high"},
                    "system": system_prompt,
                    "messages": [
                        {
                            "role": "user",
                            "content": [source_block, {"type": "text", "text": USER_INSTRUCTION}],
                        }
                    ],
                },
            }
        )
    # The SDK retries a failed/timed-out request by default (twice). Batch creation is
    # not idempotent, so a retry after a lost response would create a SECOND paid
    # batch (reviews/CODEX_REVIEW.md H-1) -- never retry this call automatically.
    _send_if_not_stopped(before_send)
    batch = client.with_options(max_retries=0).messages.batches.create(requests=requests)
    return batch.id


def poll_claude_batch(client: anthropic.Anthropic, batch_id: str):
    return client.messages.batches.retrieve(batch_id)


def claude_batch_is_terminal(batch) -> bool:
    return batch.processing_status == "ended"


def claude_batch_counts(batch) -> dict[str, int]:
    counts = batch.request_counts
    if counts is None:
        return {}
    return {
        "succeeded": int(counts.succeeded or 0),
        "errored": int(counts.errored or 0),
        "processing": int(counts.processing or 0),
        "canceled": int(counts.canceled or 0),
        "expired": int(counts.expired or 0),
    }


def cancel_claude_batch(client: anthropic.Anthropic, batch_id: str) -> None:
    try:
        client.messages.batches.cancel(batch_id)
    except Exception:
        pass


def collect_claude_batch_results(
    client: anthropic.Anthropic, batch_id: str, usage_sink: list | None = None
) -> dict[int, tuple[str, str]]:
    """index -> (text, error_message). error_message is "" on success. If
    usage_sink is given, each successful item's token usage is appended to it
    (for the usage ledger); the return value is unchanged."""
    results: dict[int, tuple[str, str]] = {}
    for item in client.messages.batches.results(batch_id):
        try:
            index = int(item.custom_id)
        except ValueError:
            continue
        result = item.result
        if result.type == "succeeded":
            text = "".join(block.text for block in result.message.content if block.type == "text")
            stop_reason = getattr(result.message, "stop_reason", None)
            # Same classification as real-time Claude (CODEX_REVIEW_2.md H-5).
            saved, error = stop_reasons.finish("claude", text, stop_reason, _TRUNCATION_NOTICE)
            results[index] = (saved, ItemError(error) if error else "")
            if usage_sink is not None:
                usage_sink.append(
                    {
                        "index": index,
                        "usage": getattr(result.message, "usage", None),
                        "finish_reason": getattr(result.message, "stop_reason", None),
                        "text_chars": len(text),
                    }
                )
        elif result.type == "errored":
            results[index] = ("", provider_item_error(result.error))
        else:
            # "canceled"/"expired" -- no content was ever produced for this item.
            message = (
                f"Request was {result.type}." if result.type in {"canceled", "expired"}
                else "The AI provider returned no result for this image."
            )
            results[index] = ("", ItemError(message))
    return results


# ---------------------------------------------------------------------------
# Provider-agnostic job orchestration
# ---------------------------------------------------------------------------

def _batch_was_cancelled(provider: str, job) -> bool:
    """Whether a job's own terminal state actually reflects cancellation --
    not just that Stop was pressed at some point during the run. The
    provider can finish a job's remaining items before a cancel request
    takes effect, which is a legitimate "it just finished anyway" outcome,
    not a cancellation, and deserves an honest message rather than a
    blanket "cancelled" label regardless of what actually happened. See
    reviews/CODEX_REVIEW.md finding H-1."""
    if provider == "claude":
        return bool(claude_batch_counts(job).get("canceled"))
    return job.state == genai_types.JobState.JOB_STATE_CANCELLED


def _record_batch_usage(
    *, provider, model, system_prompt, names, results, usage_sink, profile, job_id, submitted_at, counts
) -> None:
    """Write the Off-Peak run's usage ledger once results are in hand. A batch has
    no live per-image loop to instrument, so the whole run is recorded here, at
    collection time. Never raises (usage_ledger's own contract)."""
    ledger_run = usage_ledger.start_run(
        mode="off_peak",
        stage="transcribe",
        provider=provider,
        model=model,
        system_prompt=system_prompt,
        image_count=len(names),
        profile_id=str(profile.get("id", "")),
        profile_label=str(profile.get("label", "")),
        job_id=job_id,
        submitted_at=submitted_at,
        provider_counts=counts,
    )
    for item in usage_sink:
        index = item["index"]
        usage_ledger.record_call(
            provider=provider,
            model=model,
            usage=item["usage"],
            finish_reason=item["finish_reason"],
            text_chars=item["text_chars"],
            # Off-Peak submits the full system prompt inside every request; no cache
            # object is created (unlike run_batch()), so none is expected.
            cache_expected=False,
            run=ledger_run,
            image=names[index] if 0 <= index < len(names) else str(index),
        )
    for index, (_text, error) in results.items():
        if error:
            usage_ledger.event(
                "image_done", run=ledger_run, image=names[index] if 0 <= index < len(names) else str(index),
                ok=False, error=safe_batch_item_error(error)[:200],
            )
    # This run is written at collection time, so the ledger's own clock would read ~0s;
    # for a batch the meaningful duration is submission -> results in hand.
    try:
        elapsed = round((datetime.now() - datetime.fromisoformat(submitted_at)).total_seconds(), 1)
    except (TypeError, ValueError):
        elapsed = None
    usage_ledger.end_run(
        ledger_run,
        images_processed=len(names),
        failures=sum(1 for _t, e in results.values() if e),
        **({"wall_seconds": elapsed} if elapsed is not None else {}),
    )


class TranscribeOffPeakSink:
    """Where one off-peak job reports its progress and outcome. This default
    one is the Transcribe page's: app_state.state/lock/stop_event and the
    job's own entry in OFF_PEAK_JOB_FILE (keyed per job, so a later job never
    erases an unresolved earlier one -- reviews/CODEX_REVIEW_8.md M-3). Test
    Mode passes TestModeOffPeakSink (below) instead, one per run, so the job
    logic itself is shared."""

    def __init__(self) -> None:
        self.record_key = uuid.uuid4().hex

    def stop_requested(self) -> bool:
        return stop_event.is_set()

    def begin_submission(self) -> bool:
        with lock:
            if stop_event.is_set():
                return False
            state["batch_submitting"] = True
            return True

    def end_submission(self) -> None:
        with lock:
            state["batch_submitting"] = False

    def log(self, line: str) -> None:
        with lock:
            state["log"].append(line)
            state["log"] = state["log"][-300:]

    def submitted(self, provider: str, job_id: str, total: int, line: str) -> None:
        with lock:
            state["batch_provider"] = provider
            state["batch_job_id"] = job_id
            state["batch_counts"] = {"total": total}
            state["log"].append(line)
            state["log"] = state["log"][-300:]

    def progress(self, counts: dict[str, int], summary: str, line: str | None) -> None:
        with lock:
            state["batch_counts"] = counts
            state["summary"] = summary
            if line:
                state["log"].append(line)
                state["log"] = state["log"][-300:]

    def persist(self, **fields: object) -> bool:
        return write_off_peak_job_state(record_key=self.record_key, **fields)

    def clear_persisted(self) -> None:
        clear_off_peak_job_state(self.record_key)

    def finished(self, summary: str, download: Path | None) -> None:
        with lock:
            state["summary"] = summary
            state["log"].append(f"[{_log_timestamp()}] {summary}")
            state["log"] = state["log"][-300:]
            state["download"] = str(download) if download and download.exists() else ""

    def failed(self, message: str) -> None:
        with lock:
            state["log"].append(f"[{_log_timestamp()}] Fatal error: {message}")
            state["log"] = state["log"][-300:]
            state["summary"] = f"Fatal error: {message}"

    def released(self) -> None:
        with lock:
            state["running"] = False
            state["off_peak"] = False


class TestModeOffPeakSink:
    """One Test Mode run's off-peak job: logs go to the shared Test Mode log
    with the run's tag, the outcome to test_state["runs"][run_id], and the
    job record to its own entry in TEST_OFF_PEAK_JOBS_FILE. released() does
    nothing -- run_test_off_peak_job() frees the run slot once every run's
    job has finished."""

    def __init__(self, run_id: str, tag: str, markdown_file: Path) -> None:
        self.run_id = run_id
        self.tag = tag
        self.markdown_file = markdown_file
        # Unique per job, not just per run id: a reused run id must not
        # replace an earlier job's unresolved record (M-3).
        self.record_key = f"{run_id}#{uuid.uuid4().hex[:8]}"

    def _run_state(self) -> dict | None:
        return test_state["runs"].get(self.run_id)

    def stop_requested(self) -> bool:
        return test_stop_event.is_set()

    def begin_submission(self) -> bool:
        with test_lock:
            if test_stop_event.is_set():
                return False
            test_state["batch_submitting"] = int(test_state.get("batch_submitting") or 0) + 1
            return True

    def end_submission(self) -> None:
        with test_lock:
            test_state["batch_submitting"] = max(0, int(test_state.get("batch_submitting") or 0) - 1)

    def log(self, line: str) -> None:
        add_test_log(f"{self.tag} {line}")

    def submitted(self, provider: str, job_id: str, total: int, line: str) -> None:
        with test_lock:
            run_state = self._run_state()
            if run_state is not None:
                run_state["summary"] = f"Off-peak batch submitted ({total} image(s))."
        self.log(line)

    def progress(self, counts: dict[str, int], summary: str, line: str | None) -> None:
        with test_lock:
            run_state = self._run_state()
            if run_state is not None:
                run_state["summary"] = summary
        if line:
            self.log(line)

    def persist(self, **fields: object) -> bool:
        return write_test_off_peak_job_state(self.record_key, **fields)

    def clear_persisted(self) -> None:
        clear_test_off_peak_job_state(self.record_key)

    def finished(self, summary: str, download: Path | None) -> None:
        with test_lock:
            run_state = self._run_state()
            if run_state is not None:
                run_state["summary"] = summary
                run_state["download"] = str(download) if download and download.exists() else ""
                run_state["markdown"] = str(self.markdown_file) if self.markdown_file.exists() else ""
        self.log(f"[{_log_timestamp()}] {summary}")

    def failed(self, message: str) -> None:
        with test_lock:
            run_state = self._run_state()
            if run_state is not None:
                run_state["summary"] = f"Failed: {message}"
        self.log(f"[{_log_timestamp()}] Failed: {message}")

    def released(self) -> None:
        pass


def _validate_and_submit(
    *, project_dir, image_folder, extensions, model, provider, system_prompt,
    api_key_override, reverse_order, zoom_pages, sink=None,
):
    """Read and check the source images, build the provider clients and submit
    the batch. Returns (images, names, light_client, heavy_client, job_id).
    Raises SubmissionStopped if Stop is pressed before the batch is sent."""
    should_stop = sink.stop_requested if sink is not None else None
    _check_stop(should_stop)
    images = validated_images(
        image_folder,
        extensions,
        reverse_order=reverse_order,
        zoom_pages=zoom_pages,
    )
    if not images:
        raise BatchSubmissionError("No source images were found in the selected folder.")
    names = [display_name(path, image_folder) for path in images]

    key = (api_key_override or "").strip() or (
        claude_api_key(project_dir) if provider == "claude" else api_key(project_dir)
    )
    ensure_key_matches_model(model, key)
    if provider == "claude":
        check_claude_batch_envelope(images, system_prompt)
        heavy_client = _claude_client(key, BATCH_SUBMIT_TIMEOUT_SECONDS)
        light_client = _claude_client(key, BATCH_STATUS_TIMEOUT_SECONDS)
    else:
        heavy_client = _gemini_client(key, BATCH_SUBMIT_TIMEOUT_SECONDS)
        light_client = _gemini_client(key, BATCH_STATUS_TIMEOUT_SECONDS)

    _check_stop(should_stop)
    before_send = sink.begin_submission if sink is not None else None
    submit_started = time.monotonic()
    try:
        if provider == "claude":
            job_id = submit_claude_batch(
                heavy_client, model, system_prompt, images, should_stop=should_stop, before_send=before_send
            )
        else:
            job_id = submit_gemini_batch(
                heavy_client, model, system_prompt, images, zoom_pages=zoom_pages,
                should_stop=should_stop, before_send=before_send,
            )
    except (httpx.TimeoutException, httpx.RemoteProtocolError, anthropic.APIConnectionError) as exc:
        # Outcome UNKNOWN, not failure (reviews/CODEX_REVIEW.md H-1 / HD-1): the provider may
        # have accepted the batch even though its response never arrived, and it may
        # already be running -- and billing.
        elapsed = time.monotonic() - submit_started
        raise BatchSubmissionError(
            f"Submitting the off-peak batch ({len(images)} image(s)) did not finish within "
            f"{BATCH_SUBMIT_TIMEOUT_SECONDS}s (waited {elapsed:.0f}s) -- the connection stalled "
            "or dropped. Submission outcome unknown: the provider may already have accepted "
            f"this batch and be running (and billing) it. Check your {provider.capitalize()} "
            "account's batch list/dashboard for a job submitted around now BEFORE trying "
            "again, so you don't pay for the same batch twice."
        ) from exc
    finally:
        if sink is not None:
            sink.end_submission()

    return images, names, light_client, heavy_client, job_id


def watch_batch(
    *, provider: str, light_client, job_id: str, model: str, submitted_at: str, total: int, sink,
):
    """Poll one submitted batch until it reaches a terminal state, or until a
    requested cancellation has gone unconfirmed for
    CANCELLATION_CONFIRMATION_TIMEOUT_SECONDS. Stop (sink.stop_requested())
    sends a cancel request and keeps polling. Returns (job, cancelled,
    cancellation_unconfirmed). Shared by the transcription and translation
    off-peak jobs; raises after sustained poll failures."""
    submitted_at_iso = submitted_at
    cancelled = False
    cancel_requested_at: float | None = None
    cancellation_unconfirmed = False
    job = None
    consecutive_poll_failures = 0
    last_logged_counts: dict[str, int] | None = None
    while True:
        if sink.stop_requested():
            if not cancelled:
                cancelled = True
                cancel_requested_at = time.monotonic()
                sink.persist(
                    provider=provider, model=model, job_id=job_id,
                    submitted_at=submitted_at_iso, status="cancellation_requested",
                )
                sink.log(
                    f"[{_log_timestamp()}] Off-peak batch cancellation requested -- waiting "
                    "for the provider to confirm before reporting an outcome."
                )
            if provider == "claude":
                cancel_claude_batch(light_client, job_id)
            else:
                cancel_gemini_batch(light_client, job_id)

        try:
            if provider == "claude":
                job = poll_claude_batch(light_client, job_id)
                terminal = claude_batch_is_terminal(job)
                counts = claude_batch_counts(job)
            else:
                job = poll_gemini_batch(light_client, job_id)
                terminal = gemini_batch_is_terminal(job)
                counts = gemini_batch_counts(job)
        except Exception as exc:
            # Deliberately no "if cancelled: treat this as done" shortcut
            # here (there used to be one) -- see reviews/CODEX_REVIEW.md finding
            # H-1: a poll failure right after Stop says nothing about
            # whether the provider actually stopped the job, so it goes
            # through the exact same bounded transient-retry treatment as
            # any other poll failure. The cancellation-confirmation
            # deadline below (checked after a *successful* poll) is what
            # eventually gives up on a cancellation that truly never
            # confirms; this path gives up (the same way an uncancelled
            # run already does) only after sustained, repeated failures.
            if not _is_transient_poll_error(exc):
                raise
            consecutive_poll_failures += 1
            if consecutive_poll_failures > MAX_CONSECUTIVE_POLL_FAILURES:
                minutes = consecutive_poll_failures * POLL_INTERVAL_SECONDS // 60
                cancel_note = (
                    " You requested cancellation, but this app was never able to confirm it took "
                    "effect."
                    if cancelled
                    else ""
                )
                raise RuntimeError(
                    f"Couldn't check your off-peak batch job's status for about {minutes} minutes "
                    f"({consecutive_poll_failures} consecutive temporary provider errors) -- "
                    f"giving up on watching it.{cancel_note} This does NOT necessarily mean the "
                    f"job itself failed: a status check failing says nothing about the job, which "
                    f"keeps running on the provider's own servers regardless. Job id: {job_id}. "
                    "This app has no way to reconnect to an already-submitted job, so check the "
                    "provider's own console/dashboard for its outcome. "
                    f"(Last error: {exc})"
                ) from exc
            sink.log(
                f"[{_log_timestamp()}] Off-peak status check failed (transient, "
                f"{consecutive_poll_failures}/{MAX_CONSECUTIVE_POLL_FAILURES}) -- the batch "
                f"job itself is unaffected; retrying in {POLL_INTERVAL_SECONDS}s. ({exc})"
            )
            time.sleep(POLL_INTERVAL_SECONDS)
            continue

        consecutive_poll_failures = 0
        counts["total"] = total

        # Log a line only when the counts actually change, not on
        # every 30-second poll -- a multi-hour job would otherwise
        # bury the console in hundreds of identical "no change"
        # lines. Compared against a copy with "total" removed since
        # that key never changes and would never let this fire on
        # its own.
        counts_text = ", ".join(f"{k} {v}" for k, v in counts.items())
        comparable_counts = {k: v for k, v in counts.items() if k != "total"}
        progress_line = None
        if comparable_counts != last_logged_counts:
            progress_line = f"[{_log_timestamp()}] Off-peak progress: {counts_text}"
            last_logged_counts = comparable_counts
        sink.progress(counts, "Off-peak: " + counts_text, progress_line)

        if terminal:
            break
        if (
            cancelled
            and cancel_requested_at is not None
            and time.monotonic() - cancel_requested_at > CANCELLATION_CONFIRMATION_TIMEOUT_SECONDS
        ):
            cancellation_unconfirmed = True
            break
        time.sleep(POLL_INTERVAL_SECONDS)
    return job, cancelled, cancellation_unconfirmed


def run_off_peak_job(
    *,
    project_dir: Path,
    image_folder: Path,
    extensions,
    model: str,
    provider: str,
    system_prompt: str,
    api_key_override: str | None,
    markdown_file: Path,
    docx_file: Path,
    profile: dict[str, object],
    reverse_order: bool = False,
    zoom_pages: bool = False,
    sink: TranscribeOffPeakSink | TestModeOffPeakSink | None = None,
    submit_lock: threading.Lock | None = None,
) -> None:
    """The off-peak counterpart to run_support.py's run_job() -- same
    responsibility (produce the final .md/.docx and update state on
    completion), different mechanism for getting each image transcribed
    (one provider batch job instead of run_batch()'s synchronous per-image
    loop). Always run on a background thread by the caller (see
    handlers/transcribe_offpeak.py), matching run_job()'s own contract.
    reverse_order mirrors run_job()'s own TranscriptionConfig.reverse_order --
    see reviews/CODEX_REVIEW.md finding M-1: the confirmation UI promises a
    newest-to-oldest run will honor that order, so the submitted batch's
    request order (and therefore the output's entry order) must match it.

    sink decides where progress and the outcome are reported (Transcribe's
    state by default; one TestModeOffPeakSink per Test Mode run).
    submit_lock, when given, is held from reading the images through
    submission, so several jobs started together (Test Mode) never hold more
    than one batch's image bytes in memory at once."""
    if sink is None:
        sink = TranscribeOffPeakSink()
    job_id: str | None = None
    submitted_at_iso = ""
    try:
        # Page zoom (Gemini only) adds two page crops per photo to the in-memory
        # request list, roughly doubling it -- so the byte cap is halved.
        zoom_pages = zoom_pages and provider == "gemini"
        if submit_lock is not None:
            submit_lock.acquire()
        try:
            # Stop is honoured on entry, while waiting for another run's
            # submission, during preparation, and at the last check before
            # the create call -- with or without a submit_lock
            # (CODEX_REVIEW_2.md M-4). Nothing was sent, so nothing to cancel.
            images, names, light_client, heavy_client, job_id = _validate_and_submit(
                project_dir=project_dir,
                image_folder=image_folder,
                extensions=extensions,
                model=model,
                provider=provider,
                system_prompt=system_prompt,
                api_key_override=api_key_override,
                reverse_order=reverse_order,
                zoom_pages=zoom_pages,
                sink=sink,
            )
        except SubmissionStopped:
            sink.finished("Stopped before this off-peak batch was submitted.", None)
            return
        finally:
            if submit_lock is not None:
                submit_lock.release()
        submitted_at_iso = datetime.now().isoformat(timespec="seconds")
        sink.persist(
            provider=provider, model=model, job_id=job_id,
            submitted_at=submitted_at_iso, status="running",
        )  # a failed write is logged by the sink's persist itself (L-1)
        sink.submitted(
            provider,
            job_id,
            len(images),
            f"[{_log_timestamp()}] Off-peak batch submitted ({len(images)} image(s), job {job_id}). "
            "Processed on the provider's own schedule -- this may take a while.",
        )

        job, cancelled, cancellation_unconfirmed = watch_batch(
            provider=provider, light_client=light_client, job_id=job_id, model=model,
            submitted_at=submitted_at_iso, total=len(images), sink=sink,
        )

        if cancellation_unconfirmed:
            # Never reached a terminal state within the confirmation window
            # -- see reviews/CODEX_REVIEW.md finding H-1. This is the fix's whole
            # point: report honestly that we don't know, rather than saying
            # "cancelled" just because Stop was pressed. Nothing terminal
            # means nothing to collect results from, so this ends the run
            # here rather than falling through to output-writing below.
            minutes = CANCELLATION_CONFIRMATION_TIMEOUT_SECONDS // 60
            saved = sink.persist(
                provider=provider, model=model, job_id=job_id,
                submitted_at=submitted_at_iso, status="status_unknown",
            )
            recovery_note = (
                "This job's id is saved and will be shown again the next time this app starts, "
                "until you dismiss it (Reset All)."
                if saved
                else "The job id could NOT be saved to disk, so it will not be shown again after "
                "a restart -- copy it from this message now."
            )
            sink.finished(
                f"Off-peak batch cancellation could not be confirmed after {minutes} minutes -- "
                f"job {job_id} ({provider}) may still be running (and billing) on the provider's "
                "own servers. This app has no way to force-stop it from here: check the "
                f"provider's own console/dashboard for its actual status. {recovery_note}",
                None,
            )
            return

        # The loop only ever breaks (as opposed to raising) via `if
        # terminal: break` above, so `job` is guaranteed to be the
        # just-polled, terminal job object at this point -- there is no
        # "cancelled before a single poll succeeded" case left to handle
        # separately (there used to be one; see reviews/CODEX_REVIEW.md finding H-1
        # for why that path could report a false "cancelled" too).
        usage_sink: list[dict] = []
        if provider == "claude":
            try:
                results = collect_claude_batch_results(heavy_client, job_id, usage_sink=usage_sink)
            except httpx.TimeoutException as exc:
                raise RuntimeError(
                    f"The off-peak batch (job {job_id}) reached a terminal state on the provider's "
                    f"side, but downloading its results did not finish within "
                    f"{BATCH_SUBMIT_TIMEOUT_SECONDS}s -- the connection stalled. The job itself is "
                    "unaffected; check the provider's own console, or try again to re-download the "
                    "results."
                ) from exc
        else:
            results = collect_gemini_batch_results(job, usage_sink=usage_sink)
        _record_batch_usage(
            provider=provider,
            model=model,
            system_prompt=system_prompt,
            names=names,
            results=results,
            usage_sink=usage_sink,
            profile=profile,
            job_id=job_id,
            submitted_at=submitted_at_iso,
            counts=gemini_batch_counts(job) if provider != "claude" else {},
        )

        image_results: list[ImageResult] = []
        sink.log(f"[{_log_timestamp()}] Source folder: {image_folder}")
        with markdown_file.open("w", encoding="utf-8") as output:
            # Folder name only (reviews/CODEX_REVIEW_8.md L-3 / HD-2); the full path
            # is in the Progress Console line above.
            output.write(f"# Transcription Output\n\nSource folder: {Path(image_folder).name}\n")
            for index, name in enumerate(names):
                text, error = results.get(index, ("", ItemError("No result was returned for this image.")))
                if error:
                    # The provider's own per-item error text goes to the live
                    # log only; the saved document gets a fixed sentence
                    # (reviews/CODEX_REVIEW_8.md M-2).
                    sink.log(f"[{_log_timestamp()}] {name}: {item_error_for_log(error)}")
                    entry_text = f"ERROR: {safe_batch_item_error(error)}"
                    image_results.append(ImageResult(name, False, entry_text))
                else:
                    entry_text = text
                    image_results.append(ImageResult(name, True, text))
                    problem = image_problem(text)
                    if problem:
                        sink.log(f"[{_log_timestamp()}] {image_problem_log_line(name, problem)}")
                next_name, previous_name = physical_neighbors(names, index, reverse_order)
                output.write(
                    render_entry(name, entry_text, next_name, previous_name, keeps_line_structure(system_prompt))
                )

        def log_year_check(message: str) -> None:
            sink.log(f"[{_log_timestamp()}] {message}")

        apply_year_check(markdown_file, reverse_order, log_year_check)
        apply_page_check(markdown_file, reverse_order, log_year_check)

        if markdown_file.exists():
            write_docx(
                docx_file,
                markdown_file.read_text(encoding="utf-8"),
                native_language=str(profile.get("native_language", "")),
                translation_languages=list(profile.get("translation_languages") or []),
                record_type=str(profile.get("record_type", "")),
                model=model,
                profile_label=str(profile.get("label", "")),
            )

        failures = count_failures(image_results)
        really_cancelled = cancelled and _batch_was_cancelled(provider, job)
        if really_cancelled:
            summary = (
                f"Off-peak batch cancelled after {len(image_results)} image(s), {failures} failure(s)"
                f"{incomplete_summary_suffix(image_results)}."
            )
        elif cancelled:
                # Stop was requested, but the job's own terminal state
                # doesn't actually show a cancellation -- it finished
                # (successfully or not) before the cancel request took
                # effect. Results are fully real either way; only the
                # wording changes, so this isn't reported as a cancellation
            # that didn't happen. See reviews/CODEX_REVIEW.md finding H-1.
            summary = (
                f"Off-peak batch finished processing before cancellation took effect: "
                f"{len(image_results)} image(s), {failures} failure(s){incomplete_summary_suffix(image_results)}."
            )
        else:
            summary = (
                f"Off-peak: processed {len(image_results)} image(s), {failures} failure(s)"
                f"{incomplete_summary_suffix(image_results)}."
            )
        sink.finished(summary, docx_file)
        # Fully resolved -- nothing left to recover after a restart.
        sink.clear_persisted()
    except Exception as exc:
        message = humanize_provider_error(exc, model)
        if job_id:
            sink.persist(
                provider=provider, model=model, job_id=job_id,
                submitted_at=submitted_at_iso, status="status_unknown",
            )
        sink.failed(message)
    finally:
        sink.released()


def run_test_off_peak_job(
    form, run_specs: list[tuple[str, str, str, str, Path, Path]], profile: dict | None = None
) -> None:
    """Test Mode's off-peak counterpart to run_support.run_test_job(): every
    queued run (same run_specs shape) is submitted as its own provider batch
    and all of them are watched at the same time, each on its own thread with
    its own TestModeOffPeakSink. A batch can take hours, so running them one
    after another (the way run_test_job() does) would multiply the wait.
    Submissions themselves are serialized (submit_lock) to bound memory. One
    run's failure is recorded against that run only, as in run_test_job()."""
    model = DEFAULT_MODEL
    try:
        image_folder = resolved_source_folder(form)
        file_type = selected_file_type(form)
        profile = approved_profile(form, profile)
        system_prompt = build_system_prompt(tool="generic", profile=profile)
        add_test_log(f"Using prompt profile: {profile['label']}")
        source_count = preflight_source_file_type(image_folder, file_type)
        add_test_log(f"Found {source_count} {file_type_display(file_type)} source file(s) for this run.")
        reverse_order = form.getfirst("order", "oldest") != "oldest"

        submit_lock = threading.Lock()
        threads: list[threading.Thread] = []
        for run_id, label, model, api_key_value, markdown_file, output_file in run_specs:
            with test_lock:
                zoom_pages = bool((test_state["runs"].get(run_id) or {}).get("zoom_pages"))
            sink = TestModeOffPeakSink(run_id, f"[{label}: {model}]", markdown_file)
            thread = threading.Thread(
                target=run_off_peak_job,
                kwargs={
                    "project_dir": PROJECT_DIR,
                    "image_folder": image_folder,
                    "extensions": extensions_for_file_type(file_type),
                    "model": model,
                    "provider": provider_for_model(model),
                    "system_prompt": system_prompt,
                    "api_key_override": api_key_value,
                    "markdown_file": markdown_file,
                    "docx_file": output_file,
                    "profile": profile,
                    "reverse_order": reverse_order,
                    "zoom_pages": zoom_pages,
                    "sink": sink,
                    "submit_lock": submit_lock,
                },
                daemon=True,
            )
            thread.start()
            threads.append(thread)
        for thread in threads:
            thread.join()

        with test_lock:
            runs = list(test_state["runs"].values())
            completed = sum(1 for run in runs if run["download"])
            failed = sum(1 for run in runs if str(run["summary"]).startswith("Failed:"))
            if test_stop_event.is_set():
                test_state["summary"] = f"Stopped. {completed}/{len(runs)} run(s) have output."
            elif failed:
                test_state["summary"] = f"{completed}/{len(runs)} run(s) complete, {failed} failed."
            else:
                test_state["summary"] = f"{completed}/{len(runs)} run(s) complete."
    except Exception as exc:
        message = humanize_provider_error(exc, model)
        add_test_log(f"Fatal error: {message}")
        with test_lock:
            test_state["summary"] = f"Fatal error: {message}"
    finally:
        with test_lock:
            test_state["running"] = False
            test_state["off_peak"] = False
