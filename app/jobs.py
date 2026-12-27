"""Job queries and state transitions. Kept out of routers/ so the actual
business logic (what's allowed, what moves where) is testable on its own
and routers stay thin HTTP glue.
"""

import math
import shutil
import statistics
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlmodel import Session, select, update

from db import engine
from filters import apply_event_filters, apply_job_filters
from models import Admin, Color, DRAFT_STATUSES, Job, JobEvent, JobStatus, QUEUE_STATUSES, TERMINAL_STATUSES, User
from pipeline import TIMEOUT_MESSAGE, placed_offset, run_slice
from printer import PrinterError, cancel_print, capture_photo, send_print_job, system_information
from storage import (
    archive_paths,
    archive_photo_path,
    delete_job_files,
    move_job_to_archive,
    queue_paths,
    read_makerbot_duration_s,
    read_makerbot_filament_g,
    scratch_paths,
    scratch_stl_path,
)
import slice_queue
import sysmetrics


class JobActionError(Exception):
    """Raised when a requested transition isn't valid from a job's current
    state - e.g. releasing a job that isn't approved, or releasing a second
    job while one is already printing (only one job can be on the printer
    at a time)."""


def log_event(session: Session, job_id: int | None, actor: str, action: str, detail: str = "") -> None:
    """Appends one row to the activity log (models.JobEvent) - see that
    model's docstring for why this exists. Called from every function
    below that changes a job's status (and from upload()/cleanup_drafts.py
    for the two that don't live in this module), right alongside the
    session.add(job)/commit() for that same change, so the log and the
    job's own current state can never end up telling two different
    stories about the same action. `job_id=None` for an account
    lifecycle action (see routers/user.py's signup, routers/admin.py's
    disable/enable/delete) that isn't tied to any one job."""
    session.add(JobEvent(job_id=job_id, actor=actor, action=action, detail=detail))


def _user_actor(session: Session, user_id: int) -> str:
    user = session.get(User, user_id)
    return f"user:{user.name}" if user else f"user:#{user_id}"


def _admin_actor(admin: Admin) -> str:
    return f"admin:{admin.username}"


def jobs_for_user(
    session: Session,
    user_id: int,
    *,
    q: str | None = None,
    color: str | None = None,
    status: str | None = None,
    min_minutes: float | None = None,
    max_minutes: float | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> list[Job]:
    """Every filter kwarg defaults to None (every call site pre-dating the
    filters feature - see filters.py - keeps working unfiltered), applied
    via apply_job_filters against created_at ("when uploaded" - the closest
    thing this view has to its own single "date" column, since a draft
    that's never been queued has no queued_at/finished_at at all yet)."""
    query = select(Job).where(Job.user_id == user_id)
    query = apply_job_filters(
        query,
        q=q,
        color=color,
        status=status,
        min_minutes=min_minutes,
        max_minutes=max_minutes,
        date_from=date_from,
        date_to=date_to,
        date_column=Job.created_at,
    )
    return session.exec(query.order_by(Job.created_at.desc())).all()


def active_jobs(
    session: Session,
    *,
    q: str | None = None,
    color: str | None = None,
    status: str | None = None,
    min_minutes: float | None = None,
    max_minutes: float | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    user: str | None = None,
) -> list[Job]:
    """Everything actually in the shared queue, oldest-queued first - this
    is what a reviewing admin looks at. An explicit allow-list
    (models.QUEUE_STATUSES), not just "not terminal" - a sliced-but-
    unsubmitted draft is also not terminal, but must never show up here;
    see models.py's comment on the three-way status partition this and
    user_has_active_jobs below both rely on.

    Filter kwargs default to None - see jobs_for_user above - and are
    applied against queued_at, matching the "Queued" column both
    admin_dashboard.html and admin_old_jobs.html already show for this
    exact data. `status` further narrows *within* QUEUE_STATUSES (e.g.
    queued vs. approved specifically); it isn't a way to reach anything
    outside that allow-list, since the WHERE above already restricts to
    it regardless of what's asked for here."""
    query = select(Job).where(Job.status.in_(list(QUEUE_STATUSES)))
    query = apply_job_filters(
        query,
        q=q,
        color=color,
        status=status,
        min_minutes=min_minutes,
        max_minutes=max_minutes,
        date_from=date_from,
        date_to=date_to,
        date_column=Job.queued_at,
        user=user,
    )
    return session.exec(query.order_by(Job.queued_at.asc())).all()


def finished_jobs(
    session: Session,
    *,
    q: str | None = None,
    color: str | None = None,
    status: str | None = None,
    min_minutes: float | None = None,
    max_minutes: float | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    user: str | None = None,
) -> list[Job]:
    """Everything done with (models.TERMINAL_STATUSES - rejected/done/
    failed/expired), most-recently-finished first - the admin "browse
    finished jobs" view. Distinct from active_jobs() (the live queue) and
    from job_events() below (one job's full history, not a cross-job
    list).

    Filter kwargs default to None - see jobs_for_user above - applied
    against finished_at, matching the "Finished" column
    admin_finished_jobs.html already shows."""
    query = select(Job).where(Job.status.in_(list(TERMINAL_STATUSES)))
    query = apply_job_filters(
        query,
        q=q,
        color=color,
        status=status,
        min_minutes=min_minutes,
        max_minutes=max_minutes,
        date_from=date_from,
        date_to=date_to,
        date_column=Job.finished_at,
        user=user,
    )
    return session.exec(query.order_by(Job.finished_at.desc())).all()


def distinct_job_colors(session: Session) -> list[str]:
    """Every color name that's actually been recorded on some job, past or
    present - for the color filter dropdown on every job-listing page.
    Deliberately not _enabled_colors() (routers/user.py) - that's what's
    *offered* to pick from going forward, not what's actually filterable
    history; a color since disabled or renamed must still be findable
    here for an old job that used it (see models.Color's own docstring on
    why a job keeps its recorded name regardless of what happens to the
    Color row later)."""
    return sorted(
        session.exec(select(Job.color_name).where(Job.color_name.is_not(None)).distinct()).all()
    )


def job_events(session: Session, job_id: int) -> list[JobEvent]:
    """A job's full audit trail, oldest first - see models.JobEvent. By id,
    the order things were recorded in, not by time: the Pi's clock can go
    backwards after a power cut."""
    return session.exec(
        select(JobEvent).where(JobEvent.job_id == job_id).order_by(JobEvent.id.asc())
    ).all()


def all_events(
    session: Session,
    limit: int = 500,
    *,
    q: str | None = None,
    actor: str | None = None,
    action: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> list[tuple[JobEvent, str, str | None]]:
    """Every event across every job, most-recent first - the global admin
    activity log ("what's been happening, at a glance"), per the user:
    a single table of everything, not just reachable one job at a time.
    Distinct from job_events() above, which that per-job log still uses.

    Returns (event, original_filename, photo_path) triples from one
    joined query rather than N+1 separate lookups - `actor` is already a
    plain human-readable label stored directly on JobEvent (see that
    model's docstring), so the job's filename and (for a done/failed
    event) its photo are the only other things the log table needs.
    An *outer* join, not an inner one - an account lifecycle event
    (job_id=None, see that model's docstring) has no job to join at all,
    and should still show up here rather than silently vanishing from the
    query; original_filename/photo_path both come back None for those.

    Filter kwargs default to None (see jobs_for_user above), applied via
    filters.apply_event_filters - this used to be capped at `limit` with
    no way to narrow it further at all (per the user's own prior
    "filters for narrowing this down are on the to-do list" - see
    admin_log.html); now that filters exist, `limit` still caps the
    *filtered* result the same way, so a broad query still can't return
    an unbounded page."""
    query = (
        select(JobEvent, Job.original_filename, Job.photo_path)
        .join(Job, JobEvent.job_id == Job.id, isouter=True)
    )
    query = apply_event_filters(query, q=q, actor=actor, action=action, date_from=date_from, date_to=date_to)
    return session.exec(query.order_by(JobEvent.id.desc()).limit(limit)).all()


def distinct_event_actions(session: Session) -> list[str]:
    """Every distinct JobEvent.action value ever actually recorded - for
    the activity log's action filter dropdown, a real list of what's
    actually happened rather than a hand-maintained (and easily
    out-of-date) list of every action string log_event() is ever called
    with somewhere in this codebase."""
    return sorted(session.exec(select(JobEvent.action).distinct()).all())


def user_has_active_jobs(session: Session, user_id: int) -> bool:
    """Used to guard deleting a user - see routers/admin.py's user
    management actions. Deleting someone with a job still in flight would
    either orphan a queue entry mid-review or, worse, leave a printing job
    with no owner to attribute it to. Unlike active_jobs() above, this
    deliberately still counts drafts (not just queued+) as "active" - a
    draft has real files sitting in scratch/ and represents unfinished
    work, even though an admin never sees it; deleting a draft-only user
    is left to draft expiry cleaning things up first, same as anyone
    else's job."""
    return (
        session.exec(
            select(Job)
            .where(Job.user_id == user_id)
            .where(Job.status.not_in(list(TERMINAL_STATUSES)))
        ).first()
        is not None
    )


def queue_position(session: Session, job: Job) -> int | None:
    """1-based position among jobs waiting their turn (queued/approved),
    oldest-queued first across all users - None if this job isn't in that
    waiting state at all. Ordered by queued_at (when submit_draft actually
    put it in the queue), not created_at (when it was first uploaded) -
    sitting on a sliced draft for a while before submitting must not let
    it cut in ahead of jobs submitted right away in the meantime."""
    if job.status not in (JobStatus.queued, JobStatus.approved):
        return None
    ahead = session.exec(
        select(Job)
        .where(Job.status.in_([JobStatus.queued, JobStatus.approved]))
        .where(Job.queued_at < job.queued_at)
    ).all()
    return len(ahead) + 1


def queue_wait_seconds(job: Job) -> float | None:
    """How long ago a job actually joined the queue (job.queued_at), or
    None if it hasn't yet (still a draft) - same reasoning
    queue_position() above already uses for ordering: created_at (upload
    time) isn't queue time, since sitting on a draft for a while before
    submitting isn't time spent waiting in line. Same naive/aware
    handling as auth.check_lockout() (see that function's docstring for
    the full explanation) - queued_at is always written as UTC but comes
    back tzinfo-naive once round-tripped through SQLite."""
    if job.queued_at is None:
        return None
    queued_at = job.queued_at.replace(tzinfo=None)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return max(0.0, (now - queued_at).total_seconds())


def is_old_job(job: Job, threshold_days: int) -> bool:
    """True once a still-undecided job has been waiting at least
    threshold_days (models.Settings.old_job_threshold_days) - the split
    point between the normal admin queue view and /admin/jobs/old.

    Deliberately queued/approved only, never printing - per the user,
    confirmed directly rather than guessed (README.md's to-do list
    explicitly flagged this as an open question): a print that's
    actively running is being acted on, not sitting in an undecided
    backlog, and already has its own live progress/ETA display (see
    "Live print progress") - a separate "this is old" signal on top of
    that would just be a second, different kind of staleness mixed into
    one view. Same scoping queue_wait_seconds() above already uses for
    exactly that reason."""
    if job.status not in (JobStatus.queued, JobStatus.approved):
        return False
    wait_s = queue_wait_seconds(job)
    return wait_s is not None and wait_s >= threshold_days * 86400


def _duration_correction_factor(session: Session) -> float:
    """Median ratio of actual-to-estimated duration across past
    *successful* prints, applied to future estimates in printing_eta()
    below - per the user, after noticing the slicer's own estimate run
    consistently short in real use. Only `done` jobs count, never
    `failed` ones: a failed print's duration says nothing about how long
    a full print actually takes - it could have been cut short at any
    point, 5% or 95% of the way through, by a cancellation or a real
    fault alike, and averaging that in would corrupt the correction
    rather than improve it. `max(1.0, ...)` - only ever corrects
    *upward* - since underestimating is the specific, observed problem;
    there's no evidence yet that a future estimate running long needs
    correcting the other way, and assuming so could make things worse.
    Median rather than mean so one unusually slow print doesn't skew
    every future estimate as more data accumulates. Returns 1.0 (no
    correction) with no `done` jobs yet to learn from.

    Each job's own actual duration prefers `Job.actual_duration_s` - the
    printer's own `current_process.elapsed_time`, captured directly by
    `mark_finished()` at the moment it ran (see that field's own
    comment in models.py) - over the `finished_at - released_at`
    wall-clock fallback below, since that wall-clock figure necessarily
    includes whatever delay elapsed between the print actually
    finishing and an admin (or the automatic poller) noticing;
    `finished_at` is when that happened, not confirmed to be the exact
    moment the printer itself actually stopped (`released_at` is
    accurate the other direction - see jobs.release). Not every job has
    `actual_duration_s` though - it's only ever set from a live read
    that happened to succeed right when it mattered most, and the
    connection dying at exactly that moment is common enough that it
    motivated the printer status banner in the first place - so the
    wall-clock figure remains a real, needed fallback for whichever
    jobs don't have it, not dead code superseded by this."""
    done_jobs = session.exec(
        select(Job).where(
            Job.status == JobStatus.done,
            Job.released_at.is_not(None),
            Job.finished_at.is_not(None),
            Job.duration_estimate_s.is_not(None),
            Job.duration_estimate_s > 0,
        )
    ).all()
    ratios = []
    for job in done_jobs:
        if job.actual_duration_s and job.actual_duration_s > 0:
            actual_s = job.actual_duration_s
        else:
            actual_s = (job.finished_at - job.released_at).total_seconds()
        ratios.append(actual_s / job.duration_estimate_s)
    if not ratios:
        return 1.0
    return max(1.0, statistics.median(ratios))


def corrected_duration_estimate_s(session: Session, job: Job) -> float | None:
    """job.duration_estimate_s scaled by _duration_correction_factor()
    above, or None if the slicer never produced an estimate for this job
    at all. The single place every displayed duration/ETA should go
    through - per the user, after noticing a job's displayed estimate
    changed (20 min shown at queue time, corrected to ~28 once released)
    depending on *when* it was looked at rather than showing the same,
    best-available number everywhere consistently. Cheap enough to call
    per job/request - one small indexed query - that no caching is worth
    the complexity yet."""
    if job.duration_estimate_s is None:
        return None
    return job.duration_estimate_s * _duration_correction_factor(session)


def filament_status(session: Session, job: Job) -> dict | None:
    """This job's own recorded filament use (job.filament_grams, read
    straight from the real sliced .makerbot - see
    storage.read_makerbot_filament_g), plus - only when there's a
    specific color with tracked inventory to check it against - a
    best-effort comparison against how much of that color is on hand.

    Returns None only when there's truly nothing to show at all: never
    successfully sliced yet (filament_grams is None). That's the *only*
    reason to hide this - per the user, after noticing the whole thing,
    including the required-amount figure, was disappearing just because
    "Any available" was picked (no specific color to check inventory
    for) or that color simply had no gram total entered - neither of
    those makes the required amount itself any less known, only the
    inventory comparison genuinely impossible.

    `available_g`/`enough` are None (not present in a meaningful sense)
    rather than the whole result being None whenever a comparison can't
    be made: no color selected ("Any available"), that color no longer
    exists (renamed/removed since this job was submitted - see
    models.Color's own docstring for why a job's color_name is a
    snapshot, never a live reference to it), or an admin never entered a
    gram total for it (tracking rolls without tracking grams is a
    legitimate, supported choice, not an error). A caller must check
    `enough is not None` before trusting it either way - `not
    result["enough"]` alone would wrongly treat "unknown" the same as
    "not enough."

    Per the user, this whole feature is "best effort": the printer has no
    way to report actual remaining filament, so `available_g` here is
    only ever as fresh as the last time an admin updated
    Color.grams_available by hand - a caller displaying `enough: False`
    should say so, not present this as a hard guarantee either way."""
    if job.filament_grams is None:
        return None
    result = {"required_g": job.filament_grams, "available_g": None, "enough": None}
    if not job.color_name:
        return result
    color = session.exec(select(Color).where(Color.name == job.color_name)).first()
    if color is None or color.grams_available is None:
        return result
    result["available_g"] = color.grams_available
    result["enough"] = color.grams_available >= job.filament_grams
    return result


def format_duration(seconds: float) -> str:
    """"1d 2h 15m"-style formatting for any duration this app shows - a
    print's estimated length, previously always rendered as raw total
    minutes ("1500 min" for a genuinely multi-day print, per README.md's
    to-do list). Rounds to the nearest whole minute first (matching what
    was already shown - this never claimed second-level precision), then
    decomposes that into days/hours/minutes rather than rounding each
    unit separately, which would risk e.g. 59.6 minutes independently
    rounding to "1h 0m" out of an input that only rounds to "1h" as a
    whole. Drops leading AND trailing zero-value units ("2h" not
    "0d 2h 0m") but always shows at least "0m" rather than an empty
    string, for a (unrealistic in practice, but not impossible) estimate
    under 30 seconds."""
    total_minutes = round(seconds / 60)
    days, remainder = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(remainder, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes or not parts:
        parts.append(f"{minutes}m")
    return " ".join(parts)


def printing_eta(session: Session, job: Job) -> datetime | None:
    """Estimated completion time for a job that's actively printing, or
    None if it isn't printing or there's nothing to estimate from
    (released_at/duration_estimate_s both need to be set - a job released
    before duration estimation existed, or one the slicer couldn't
    estimate for, has neither). `released_at + ` the history-corrected
    estimate (see corrected_duration_estimate_s above) - a fallback for
    whenever a live read isn't available (see print_progress below for
    the real thing), so per the user, this is a clearly-labeled countdown
    from that estimate, not a claim of real progress. Rendered
    client-side (see static/countdown.js) rather than recomputed "minutes
    remaining" server-side, so it keeps ticking between page loads/htmx
    polls without needing a matching request each time.

    `.replace(tzinfo=None)` on released_at - the same recurring
    naive-vs-aware gotcha local_time() already defends against (see its
    own docstring): found by testing, not assumed, that released_at can
    come back tzinfo-*aware* here (depends on exactly how/when it's
    read), while every caller of this function (_jobs_table.html,
    admin_dashboard.html) appends a literal "Z" to the isoformat()
    result for countdown.js to parse, assuming a bare, offset-less
    string. An aware value's isoformat() already carries its own
    "+00:00" suffix, so appending "Z" on top produced a string with two
    conflicting offset markers at once ("...+00:00Z") - invalid enough
    that the browser's own Date() silently parsed it as Invalid Date,
    surfacing as a very literal "~NaNm over the estimate" in the UI.
    Stripping tzinfo first, unconditionally, makes this work the same
    regardless of which way released_at happens to come back."""
    if job.status != JobStatus.printing or job.released_at is None or job.duration_estimate_s is None:
        return None
    released_at = job.released_at.replace(tzinfo=None)
    return released_at + timedelta(seconds=corrected_duration_estimate_s(session, job))


def print_progress(job: Job) -> dict | None:
    """Live progress for a job that's printing right now, read directly
    from the printer (printer.system_information()) rather than derived
    from the original time estimate - see printing_eta() above for that
    estimate-only fallback, still needed for whenever this isn't
    available. Confirmed live against the real printer:
    `current_process.progress` tracks genuine print progress (its ratio
    to elapsed time visibly grows rather than staying constant, and it
    matched what the printer's own screen showed at the same moment) -
    but only once `current_process.step == "printing"`. Earlier steps
    (seen: "final_heating") reset `progress` to their own, unrelated
    0-100 scale (heating-to-temperature progress, not print progress), so
    showing it as print-percent then would be actively misleading -
    other, undocumented step values presumably exist too, and get the
    same conservative treatment: a percentage is only ever returned for
    the one step confirmed to mean "percent of the print done."

    Returns None - "no live reading available," not "0% done" - if the
    job isn't printing, the read fails (printer unreachable; this is
    read-only/best-effort and must never block anything else), or
    current_process doesn't actually name this job's file (a stale reply,
    or genuinely a different job - matched by filename since
    current_process has no job id of its own to compare against)."""
    if job.status != JobStatus.printing or not job.makerbot_path:
        return None
    try:
        info = system_information()
    except PrinterError:
        return None
    current = info.get("current_process")
    if not current:
        return None
    if Path(current.get("filename") or "").name != Path(job.makerbot_path).name:
        return None
    step = current.get("step")
    return {
        "step": step,
        "percent": current.get("progress") if step == "printing" else None,
        "time_remaining_s": current.get("time_remaining"),
    }


def _require_status(job: Job, *allowed: JobStatus):
    if job.status not in allowed:
        allowed_names = ", ".join(s.value for s in allowed)
        raise JobActionError(f"Job is '{job.status.value}', expected one of: {allowed_names}")


def approve(session: Session, job: Job, admin: Admin) -> Job:
    _require_status(job, JobStatus.queued)
    job.status = JobStatus.approved
    job.reviewed_at = datetime.now(timezone.utc)
    job.reviewed_by_admin_id = admin.id
    job.reviewed_by_name = admin.username
    job.admin_note = None
    session.add(job)
    log_event(session, job.id, _admin_actor(admin), "approved")
    session.commit()
    session.refresh(job)
    return job


def reject(session: Session, job: Job, admin: Admin, note: str) -> Job:
    _require_status(job, JobStatus.queued, JobStatus.approved)
    if not note.strip():
        raise JobActionError("A note is required when rejecting a job.")
    job.status = JobStatus.rejected
    job.reviewed_at = datetime.now(timezone.utc)
    job.reviewed_by_admin_id = admin.id
    job.reviewed_by_name = admin.username
    job.admin_note = note.strip()
    job.finished_at = datetime.now(timezone.utc)
    move_job_to_archive(job)
    session.add(job)
    log_event(session, job.id, _admin_actor(admin), "rejected", detail=job.admin_note)
    session.commit()
    session.refresh(job)
    return job


def _delete_job_genuinely(
    session: Session, job: Job, actor: str, detail: str, *allowed: JobStatus
) -> None:
    """The actual delete both delete_old_job() and delete_own_job() below
    share - a genuine, unrecoverable delete, not another terminal status
    like reject() (which deliberately keeps the job and archives its
    files as a permanent record). Only the actor label, detail wording,
    and *allowed* statuses differ between "an admin clearing a stale
    job" and "a user removing their own" - the delete mechanics
    themselves are identical.

    The job's own prior event history (submit, slice, queue-submission,
    etc.) is deleted along with it rather than left behind as orphaned
    rows a global log join can no longer resolve to a filename - once
    the job itself is gone, that per-job history has nothing left to
    attach meaningfully to. What actually persists is one new,
    job_id=None event recording the deletion itself - the exact same
    pattern user_deleted already uses for a User that's gone by the
    time anyone reads that log entry back."""
    _require_status(job, *allowed)
    for event in session.exec(select(JobEvent).where(JobEvent.job_id == job.id)).all():
        session.delete(event)
    delete_job_files(job)
    log_event(session, None, actor, "job_deleted", detail=detail)
    session.delete(job)
    session.commit()


def delete_old_job(session: Session, job: Job, admin: Admin) -> None:
    """Genuinely deletes a stale, still-undecided job - reachable only
    from /admin/jobs/old (routers/admin.py), never a general "delete any
    queued job" action. Per the user, this specific action "removes the
    job... and deletes the model files, with no undo" - see
    _delete_job_genuinely() above for the shared mechanics with
    delete_own_job() below, this branch's admin-side equivalent for a
    job that's gone stale rather than one its own submitter no longer
    wants. queued/approved only - a draft is never admin-visible in the
    first place (see models.QUEUE_STATUSES), so this never needs to
    reach one."""
    user = session.get(User, job.user_id)
    submitter = user.name if user else "?"
    _delete_job_genuinely(
        session,
        job,
        _admin_actor(admin),
        f"{job.original_filename} (submitted by {submitter})",
        JobStatus.queued,
        JobStatus.approved,
    )


def delete_own_job(session: Session, job: Job, user: User) -> None:
    """A user deleting their own still-undecided job - per README.md's
    to-do list, "they may no longer want it," with the same genuine,
    no-undo delete semantics as delete_old_job() above (see
    _delete_job_genuinely() for the shared mechanics). queued/approved,
    same as the admin path (once released and printing, an admin is
    already acting on it; deleting out from under that would be a
    different, much riskier action never asked for) - plus
    slice_failed, per the user's own follow-up ask: a draft that never
    successfully sliced has nothing worth keeping around and no "submit"
    option either, so re-slicing or waiting out the existing draft-expiry
    cleanup were the only ways to get rid of one before this. Also a
    sliced draft, and a 'submitted' one still waiting its turn to slice:
    a zip often holds the same model in several formats, and a user
    wants to keep one and drop the rest. A draft that's slicing right
    now can't be deleted until it finishes (see slice_queue.withdraw).

    Also rejected, per the user - "I don't want to keep rejected jobs
    around" - the same genuine no-undo delete, not another "Restore &
    edit" copy, which already existed for this status but leaves the
    original rejected record sitting there regardless. Deliberately NOT
    extended to done/failed/expired here - only rejected was actually
    asked for, and those three raise different questions (a done job is
    a real completed-print record; a failed one might be worth keeping to
    see why; an expired draft never even reached a decision) worth their
    own consideration rather than bundling in by assumption.
    delete_job_files() (see storage.py) has to know to look in archive/
    for a rejected job's files, not queue/ - getting that wrong would
    delete the database row while leaving the real files behind as
    permanently orphaned garbage, so that was fixed there directly, not
    worked around here.

    No "submitted by" clause in the log detail unlike delete_old_job()'s -
    the actor label (user:<name>) already says who, since here the actor
    and the submitter are always the same person."""
    if job.status == JobStatus.submitted and not slice_queue.withdraw(job.id):
        raise JobActionError(f"{job.original_filename} is slicing right now - delete it once it finishes.")
    _delete_job_genuinely(
        session,
        job,
        f"user:{user.name}",
        job.original_filename,
        JobStatus.uploaded,
        JobStatus.submitted,
        JobStatus.sliced,
        JobStatus.queued,
        JobStatus.approved,
        JobStatus.slice_failed,
        JobStatus.rejected,
    )


# What the submitter sees when an admin sends a job back without a note.
SENT_BACK_DEFAULT_NOTE = "Change what's needed, then submit it again."


def restored_copy_in_progress(session: Session, job: Job) -> Job | None:
    """A copy of this archived job (see restore_job) that its owner still
    has as a draft or in the queue, or None."""
    return session.exec(
        select(Job)
        .where(Job.restored_from_job_id == job.id)
        .where(Job.status.not_in(list(TERMINAL_STATUSES)))
        .order_by(Job.id.desc())
    ).first()


def send_job_back(session: Session, job: Job, admin: Admin, note: str = "") -> Job:
    """An admin putting an archived job back in its submitter's own list,
    as an editable draft - requested from the field, for a failed print the
    submitter needed to change. The same copy restore_job makes for the
    submitter; `note` says what to change and is shown to them. Refused
    while they already have a copy on the go, so a double-click or a second
    admin doesn't leave them with two."""
    user = session.get(User, job.user_id)
    if user is None:
        raise JobActionError("The user who submitted this job no longer exists.")
    if user.disabled:
        raise JobActionError(f"{user.name}'s account is disabled, so they couldn't open it.")
    existing = restored_copy_in_progress(session, job)
    if existing is not None:
        raise JobActionError(f"Job #{job.id} is already back with {user.name}, as job #{existing.id} ({existing.status.value}).")
    return restore_job(session, job, user, admin=admin, note=note)


def restore_job(session: Session, job: Job, user: User, admin: Admin | None = None, note: str = "") -> Job:
    """Copies an archived job's model into a brand-new draft the user can
    modify and resubmit, rather than only being able to start over with a
    fresh upload - per README.md's to-do list, "useful both for fixing a
    failed/rejected submission and for reprinting or tweaking a past
    successful one." Only ever reaches jobs in models.TERMINAL_STATUSES
    (rejected/done/failed/expired) - a slice_failed job is NOT included
    here despite an earlier version of that to-do item mentioning it: a
    slice_failed job is a draft (models.DRAFT_STATUSES), its files are
    still in scratch/ (never archived at all), and it already has a full
    edit/re-slice/delete path via the normal job-edit page - it has
    nothing to "restore" from.

    A genuine copy, not a move (per the same to-do item) - the archived
    job and its own history are completely untouched; only a brand-new,
    independent Job row and a duplicated .stl file are created. The new
    draft starts pre-filled with the archived job's own scale/rotation/
    support settings rather than plain defaults - the whole point is
    reusing a previous submission, including whatever tuning (a specific
    rotation that fixed a real slicing failure, say) it took to get there
    the first time, not discarding it and hoping the model still slices
    cleanly at 100%/0°/0°/0° from scratch.

    Deliberately does NOT itself schedule the re-slice - the caller
    (routers/user.py, which already owns the BackgroundTasks dependency
    for every other job-creating action) does that immediately after,
    the exact same shape upload() already uses.

    `admin` is set when an admin did this for the user (send_job_back).
    Their note is kept as the new draft's own admin_note, which is
    otherwise always empty on a draft."""
    _require_status(job, *TERMINAL_STATUSES)
    archived_stl, _archived_makerbot, _archived_supports = archive_paths(job.id)
    if not archived_stl.exists():
        raise JobActionError("The original model file for this job is no longer available to restore.")

    new_job = Job(
        user_id=user.id,
        original_filename=job.original_filename,
        status=JobStatus.submitted,
        supports_enabled=job.supports_enabled,
        support_style=job.support_style,
        raft_enabled=job.raft_enabled,
        scale_factor=job.scale_factor,
        rotate_x=job.rotate_x,
        rotate_y=job.rotate_y,
        rotate_z=job.rotate_z,
        offset_x=job.offset_x,
        offset_y=job.offset_y,
        color_name=job.color_name,
        restored_from_job_id=job.id,
        admin_note=(note.strip() or SENT_BACK_DEFAULT_NOTE) if admin is not None else None,
    )
    session.add(new_job)
    session.commit()
    session.refresh(new_job)

    new_stl_path = scratch_stl_path(new_job.id)
    shutil.copy(archived_stl, new_stl_path)
    new_job.stl_path = str(new_stl_path)
    session.add(new_job)
    detail = f"from job #{job.id} ({job.original_filename}, was {job.status.value})"
    if admin is None:
        log_event(session, new_job.id, f"user:{user.name}", "restored", detail=detail)
    else:
        log_event(
            session, new_job.id, _admin_actor(admin), "sent_back",
            detail=f"{detail} to {user.name}: {new_job.admin_note}",
        )
    session.commit()
    session.refresh(new_job)
    return new_job


def reprint_job(session: Session, job: Job, user: User, admin: Admin | None = None) -> Job:
    """One-click "print another exactly as it was queued" - per the user,
    distinct from restore_job() above: restore explicitly lands on an
    editable draft for "fixing or tweaking" before resubmitting, since a
    rejected/failed/expired job might genuinely need a change to work at
    all. A job that already finished successfully doesn't need that - so
    this skips re-slicing entirely (reusing the exact archived
    .makerbot byte-for-byte, rather than re-running OrcaSlicer/mbotmake
    against the same geometry and settings to reproduce, most likely,
    the exact same result a little later and a little riskier) and goes
    straight into the shared queue - not a draft at all - ready for an
    admin to release like any other queued job.

    Scoped to JobStatus.done only, not the other TERMINAL_STATUSES - a
    rejected job was turned away for a reason an admin should see
    reconsidered, not silently resubmitted unchanged; an expired draft
    never actually printed at all, so there's nothing proven to reprint;
    a failed print might have failed for a reason worth checking (bed
    adhesion, say) before blindly retrying the identical file - all
    three of those are what restore_job() is for instead.

    A fresh queued_at (matching submit_draft's own convention), same as
    requeue_job() below - genuinely joins the back of the line, not the
    position the original job happened to hold.

    `user` is who the new job belongs to. `admin` is set when an admin
    asked for it (the Finished jobs page): the job is still the original
    submitter's, and the log names the admin."""
    _require_status(job, JobStatus.done)
    archived_stl, archived_makerbot, archived_supports = archive_paths(job.id)
    if not archived_stl.exists() or not archived_makerbot.exists():
        raise JobActionError("The original files for this job are no longer available to reprint.")

    new_job = Job(
        user_id=user.id,
        original_filename=job.original_filename,
        status=JobStatus.queued,
        supports_enabled=job.supports_enabled,
        support_style=job.support_style,
        raft_enabled=job.raft_enabled,
        scale_factor=job.scale_factor,
        rotate_x=job.rotate_x,
        rotate_y=job.rotate_y,
        rotate_z=job.rotate_z,
        offset_x=job.offset_x,
        offset_y=job.offset_y,
        color_name=job.color_name,
        queued_at=datetime.now(timezone.utc),
    )
    session.add(new_job)
    session.commit()
    session.refresh(new_job)

    new_stl, new_makerbot, new_supports = queue_paths(new_job.id)
    shutil.copy(archived_stl, new_stl)
    shutil.copy(archived_makerbot, new_makerbot)
    new_job.stl_path = str(new_stl)
    new_job.makerbot_path = str(new_makerbot)
    if archived_supports.exists():
        shutil.copy(archived_supports, new_supports)
        new_job.supports_path = str(new_supports)
    new_job.duration_estimate_s = read_makerbot_duration_s(new_makerbot)
    new_job.filament_grams = read_makerbot_filament_g(new_makerbot)
    session.add(new_job)
    log_event(
        session, new_job.id, _admin_actor(admin) if admin else f"user:{user.name}", "reprint_queued",
        detail=f"from job #{job.id} ({job.original_filename})" + (f" for {user.name}" if admin else ""),
    )
    session.commit()
    session.refresh(new_job)
    return new_job


def requeue_job(session: Session, job: Job, admin: Admin) -> Job:
    """The "still relevant, just give it another chance" option
    alongside delete_old_job() above, on /admin/jobs/old - per the user,
    a way to move a stale job back to the normal queue rather than only
    being able to delete or reject it. Status is untouched (still
    queued or approved); only queued_at resets to now, which is also
    what queue_position() orders by - so this genuinely sends it to the
    back of the line again, the same as if it had just been submitted,
    not just a display change that leaves it cutting ahead of jobs that
    have been waiting less time."""
    _require_status(job, JobStatus.queued, JobStatus.approved)
    job.queued_at = datetime.now(timezone.utc)
    session.add(job)
    log_event(session, job.id, _admin_actor(admin), "requeued")
    session.commit()
    session.refresh(job)
    return job


def delete_all_old_jobs(session: Session, admin: Admin, threshold_days: int, **filters) -> int:
    """Bulk version of delete_old_job() above, for clearing an entire
    backlog in one click rather than one job at a time - per the user.
    Re-checks is_old_job() itself against the current threshold rather
    than trusting whatever a caller's own page happened to render a
    moment earlier, so this can't delete something that's since been
    requeued or is otherwise no longer actually old. Each job is deleted
    exactly the way delete_old_job() deletes one (its own event history
    removed, files deleted, one job_id=None "job_deleted" event logged) -
    just looped, not a separate bulk-specific code path; one commit per
    job rather than a single batched commit, same as calling the
    single-job delete route N times by hand would do - simple over
    optimal for what's expected to be a handful of jobs at once, not
    thousands. Returns how many were actually deleted.

    **filters (see filters.apply_job_filters) narrows this to whatever
    the old-jobs page is currently filtered to when the button is
    clicked - "delete all old jobs" must actually mean "delete every old
    job *shown right now*," not silently reach past an active filter and
    delete jobs the admin can't even currently see. Passing none (the
    default) keeps deleting the entire backlog, same as before this
    filters feature existed."""
    to_delete = [job for job in active_jobs(session, **filters) if is_old_job(job, threshold_days)]
    for job in to_delete:
        delete_old_job(session, job, admin)
    return len(to_delete)


def printer_currently_busy() -> dict | None:
    """Live read of whatever the printer itself is actually doing right
    now, independent of anything in our own database - the real
    physical source of truth, not our own belief about it. Per the
    user, after a real incident: a bed-adhesion failure was cancelled
    and reprinted directly at the printer's own dial, entirely outside
    the app, which had (and could have had) no idea it happened.

    Returns the raw `current_process` dict if it's a genuinely
    still-in-progress process - not yet `complete`/`cancelled`/`error`,
    the same three-way check `check_and_finish_active_print` already
    uses to know when a process needs action - or `None` if the printer
    is free (no `current_process` at all) or it already resolved
    (finished but not yet cleared by the printer itself - see that
    function's own note on this happening).

    Read-only and best-effort: an unreachable printer (`PrinterError`)
    also returns `None` - this can't block anything on a check it
    couldn't actually perform, and `release()`'s own `send_print_job`
    call below will fail loudly on its own if the printer is genuinely
    unreachable at that point anyway."""
    try:
        info = system_information()
    except PrinterError:
        return None
    current = info.get("current_process")
    if not current:
        return None
    if current.get("complete") or current.get("cancelled") or current.get("error"):
        return None
    return current


def _job_from_makerbot_filename(session: Session, filename: str | None) -> Job | None:
    """Recovers the actual Job a raw printer-reported filename refers to,
    if it matches this app's own "<job id>.makerbot" naming convention
    (see storage.queue_paths/archive_paths - every file this app ever
    sends is named exactly this way) - used by untracked_print_in_progress
    below to turn a bare "29.makerbot" into something an admin can
    actually recognize. Per the user, after noticing the banner showed
    only the raw filename: the printer's own on-device "reprint" option
    resends the exact same file that was originally sent, so its name
    already carries the original job's id - there was no reason to
    settle for a meaningless-looking number when the real job (and
    everything about it) is one lookup away. None if the filename
    doesn't parse as one of our ids at all, or that id no longer exists
    (e.g. genuinely deleted since)."""
    if not filename:
        return None
    stem = Path(filename).stem  # strips any directory prefix and the .makerbot extension in one step
    if not stem.isdigit():
        return None
    return session.get(Job, int(stem))


def untracked_print_in_progress(session: Session) -> dict | None:
    """The printer genuinely mid-print (see printer_currently_busy above)
    while nothing in our own queue is marked 'printing' - meaning
    whatever's running was started some other way, not released through
    this app. Shared by release()'s own guard against sending a second
    job onto a printer that's already busy this way, and by the admin
    dashboard's live banner (routers/admin.py's _dashboard_context) -
    checked fresh on every call, never cached, so it can't show stale.

    The returned dict is whatever printer_currently_busy provides, plus
    two keys this function adds: 'job' (the actual Job the printer's own
    filename resolves to via _job_from_makerbot_filename above, or None
    if it doesn't match/no longer exists) and 'job_user_name' (that
    job's submitter, resolved here rather than making a template do its
    own database lookup)."""
    current = printer_currently_busy()
    if current is None:
        return None
    already_tracked = session.exec(select(Job).where(Job.status == JobStatus.printing)).first()
    if already_tracked is not None:
        return None
    result = dict(current)
    job = _job_from_makerbot_filename(session, current.get("filename"))
    result["job"] = job
    result["job_user_name"] = None
    if job is not None:
        submitter = session.get(User, job.user_id)
        result["job_user_name"] = submitter.name if submitter else None
    return result


def release(session: Session, job: Job, admin: Admin) -> Job:
    """Sends an approved job to the printer and marks it printing. Actually
    talks to the hardware (see printer.py) - only flips the status once
    the upload genuinely succeeds, so a failed send leaves the job
    'approved' rather than claiming a print started that may not have.

    Guards against two different ways the printer could already be busy:
    a job this app itself already released (the database check, as
    before), and - per the user, after the real dial-reprint incident
    printer_currently_busy's own docstring describes - one started some
    other way entirely, which the database alone could never catch since
    it never went through the app at all. Physical reality is the actual
    source of truth for "is the printer busy," not just this app's own
    belief about it."""
    _require_status(job, JobStatus.approved)
    already_printing = session.exec(
        select(Job).where(Job.status == JobStatus.printing)
    ).first()
    if already_printing is not None:
        raise JobActionError(
            f"Job #{already_printing.id} is already printing - mark it done/failed first."
        )
    if printer_currently_busy() is not None:
        raise JobActionError(
            "The printer itself reports it's already mid-print, even though "
            "nothing here is marked 'printing' - most likely started directly "
            "from the printer's own controls rather than released through the "
            "app. Let it finish (or stop it at the printer) before releasing "
            "another job."
        )
    if not job.makerbot_path:
        raise JobActionError("This job has no sliced file to send.")

    try:
        send_print_job(Path(job.makerbot_path))
    except PrinterError as e:
        raise JobActionError(str(e))

    job.status = JobStatus.printing
    job.released_at = datetime.now(timezone.utc)
    session.add(job)
    log_event(session, job.id, _admin_actor(admin), "released")
    session.commit()
    session.refresh(job)
    return job


# Rotations to try automatically after a slice fails at the requested
# orientation, chosen by what the failure was. Rotation only helps in two
# ways:
#
# - A model too big for the bed at one orientation can fit at another.
#   Turning it about Z changes its footprint (90 degrees swaps its length
#   onto the bed's long axis, 45 lays it along the diagonal); laying it
#   on its side trades height for footprint. A candidate that still
#   doesn't fit fails slice.py's size check within seconds, before
#   OrcaSlicer ever starts.
# - Any other slicer failure can only change with a different face on the
#   bed, since turning about Z slices the same layers. So: each of the
#   four sides.
#
# This used to be one list of 11 for every failure, including Z turns of
# 180-315 degrees that only mirror 0-135 and can't change anything. The
# 45-degree Z turns that fixed real models (a Flexi_Seal gasket, an F-35)
# got past mbotmake's bed-centering check, which is now a warning and no
# longer fails a slice (see slicing/mbotmake/mbotmake).
SIZE_ROTATE_CANDIDATES = [(0.0, 0.0, 90.0), (0.0, 0.0, 45.0), (90.0, 0.0, 0.0), (0.0, 90.0, 0.0)]
FACE_ROTATE_CANDIDATES = [(90.0, 0.0, 0.0), (-90.0, 0.0, 0.0), (0.0, 90.0, 0.0), (0.0, -90.0, 0.0)]

# How long the retries may take in total, after the first attempt. A
# student's whole lunch period is about 20 minutes, and
# the old sweep could take that long. Each retry gets only the time
# left, and one doesn't start without at least as long as the first
# attempt took.
AUTO_ROTATE_BUDGET_S = 180

# A failure whose output contains one of these is about the setup, not
# the model's shape, so rotating can't help and isn't tried: a missing
# system library, an unwritable file, a slice that ran out of time.
_NOT_SHAPE_FAILURE_MARKERS = (
    "missing host",
    "filesystem_error",
    "Input/output error",
    "Permission denied",
    "Read-only file system",
    TIMEOUT_MESSAGE,
)
# slice.py's ModelTooLargeError, and OrcaSlicer's own wording if
# anything reaches it out of bounds.
_SIZE_FAILURE_MARKERS = ("doesn't fit on the printer's", "fully inside the print volume")
# slice.py's message for a model that fits but was moved partly off the
# plate (stl_to_3mf.check_fits_build_volume).
PLACEMENT_FAILURE_MARKER = "hangs off the edge"


def rotation_candidates_for(detail: str) -> list[tuple[float, float, float]]:
    """Which rotations to retry after a failure with this output - see
    SIZE_ROTATE_CANDIDATES/FACE_ROTATE_CANDIDATES above. Empty when
    rotating can't help."""
    if any(marker in detail for marker in _NOT_SHAPE_FAILURE_MARKERS):
        return []
    if any(marker in detail for marker in _SIZE_FAILURE_MARKERS):
        return SIZE_ROTATE_CANDIDATES
    return FACE_ROTATE_CANDIDATES


def _slice_with_rotation_retry(stl_path, scratch_makerbot, enable_supports, support_style, scratch_supports, scale_factor, rotate_x, rotate_y, rotate_z, rotation_deliberate=False, on_progress=None, offset_x=0.0, offset_y=0.0, raft=False):
    """Tries the requested orientation first, then - only if that fails
    *and* the caller says nothing about the requested orientation was
    actually deliberate - retries the rotations rotation_candidates_for()
    picks for that failure, stopping at the first success or when
    AUTO_ROTATE_BUDGET_S runs out. on_progress(text), if given, is
    called before each retry with what to show the user. offset_x/y
    (where the model was moved on the plate) apply to the requested
    orientation only: a move made for one orientation means nothing for
    another, so each retry is placed the default way. Returns (success, detail, used_rotate_x,
    used_y, used_z, auto_rotated) - auto_rotated is True only when a
    candidate other than the originally-requested rotation is what
    actually worked, so the caller can record what really got sliced
    and note that it wasn't what was asked for.

    A real, reported problem, not a hypothetical: a model that first
    slices lying on its side, reoriented deliberately via "Snap to
    surface" (or by hand) to stand upright instead because it prints
    better that way - if *that* chosen orientation happens to fail the
    same bed-centering check a naive upload can fail, this used to
    silently sweep straight past it back to whatever candidate slices
    "successfully" (by this check's own narrow definition, which has
    nothing to do with which orientation actually prints *better* -
    that's a judgment call only the person who clicked Snap to surface
    can make), overriding a choice that was never naive or accidental
    in the first place.

    A first fix here tried to tell "deliberate" from "untouched
    default" purely by *value*: sweep only when the requested rotation
    was exactly x=0/y=0/z=0. That's wrong, and a real re-slice proved
    it wrong immediately: Snap to surface computes a *result*, not a
    fixed number, and its result can legitimately land back on exactly
    0/0/0 - e.g. clicking the face that makes the model's own original,
    as-modeled orientation the new "bottom," which is precisely what
    "make it stand up the way it was designed to" usually means. A
    deliberately-chosen 0/0/0 is indistinguishable from an
    untouched-default 0/0/0 by value alone, so the old check re-swept
    exactly the case it was supposed to protect - silently landing right
    back on whatever candidate (the model's side, say) had passed the
    bed-centering check before.

    A second fix tracked *intent* instead of the number, but only for
    one form submission at a time - also wrong, and also caught by a
    real re-slice: reloading the edit page (which any status change, or
    just navigating back to it, does) reset that per-request signal, so
    a *second* re-slice of the exact same job - one whose orientation
    had already been deliberately chosen and had already sliced
    successfully - looked "untouched" all over again and got swept past
    regardless.

    `rotation_deliberate` here is fed by `job.rotation_manual` (see that
    column's own docstring in models.py), which fixes both: sticky for
    the rest of the job's life once any re-slice actually touches
    rotation, so neither a page reload nor an unrelated settings-only
    re-slice can undo it, with job_edit.html's own "auto_orient"
    checkbox as the one explicit way back to automatic search. See
    app/README.md's "A real silently-overridden-orientation incident"
    for the full story, including both earlier attempts this replaces.

    Which rotations are retried depends on the failure (see
    rotation_candidates_for). This used to retry every failure the same
    way, a corrupt file or a missing library included - a field install
    with a setup problem ran 11 full slices per upload before reporting
    an error rotation could never have fixed."""
    started = time.monotonic()
    success, detail = run_slice(
        stl_path,
        scratch_makerbot,
        enable_supports=enable_supports,
        support_style=support_style,
        raft=raft,
        supports_json_path=scratch_supports if enable_supports or raft else None,
        scale_factor=scale_factor,
        rotate_x=rotate_x,
        rotate_y=rotate_y,
        rotate_z=rotate_z,
        offset_x=offset_x,
        offset_y=offset_y,
    )
    first_attempt_s = time.monotonic() - started
    if success:
        return success, detail, rotate_x, rotate_y, rotate_z, False

    if PLACEMENT_FAILURE_MARKER in detail:
        # It fits, it was just moved partly off the plate - the slicer's
        # own message says to move it back. Another orientation would
        # undo the move as well as the orientation.
        return False, detail, rotate_x, rotate_y, rotate_z, False

    if rotation_deliberate or (rotate_x, rotate_y, rotate_z) != (0.0, 0.0, 0.0):
        # A deliberate orientation (drag-rotate, typed values, or Snap
        # to surface) - respected even on failure, never silently
        # replaced, and even when it happens to equal the plain
        # default's own value (see this function's own docstring).
        # Once a job's rotation has ever been deliberately set,
        # job.rotation_manual stays sticky (see its own docstring) - not
        # reset by a page reload, and not undone by typing/dragging to a
        # *different* rotation (still deliberate) or even back to
        # 0/0/0 (that's still a deliberate action, not "never touched" -
        # see _slice_with_rotation_retry's own docstring). So "try a
        # different value" is real advice, but "reset to 0/0/0" no
        # longer means "opt back into automatic search" the way it used
        # to - only the explicit checkbox does that now.
        note = (
            f"This orientation (x={rotate_x:g}, y={rotate_y:g}, z={rotate_z:g}) failed to "
            "slice. Not automatically re-rotated, since this orientation was set "
            "deliberately rather than left at the default - it's respected even when it "
            "fails, not silently replaced with whatever orientation happens to pass the "
            "printer's own bed-centering check, which has nothing to do with which "
            "orientation actually prints better. Try a different orientation, or check "
            "\"Let this app search for a working orientation automatically\" and re-slice "
            "to opt back into that search.\n\n"
        )
        return False, note + detail, rotate_x, rotate_y, rotate_z, False

    original_detail = detail
    candidates = [c for c in rotation_candidates_for(detail) if c != (rotate_x, rotate_y, rotate_z)]
    deadline = time.monotonic() + AUTO_ROTATE_BUDGET_S
    tried = 0
    for attempt, (rx, ry, rz) in enumerate(candidates, start=1):
        remaining = deadline - time.monotonic()
        if remaining < first_attempt_s:
            break
        tried = attempt
        if on_progress:
            on_progress(f"didn't slice as uploaded - trying another orientation ({attempt} of {len(candidates)})")
        success, detail = run_slice(
            stl_path,
            scratch_makerbot,
            enable_supports=enable_supports,
            support_style=support_style,
            raft=raft,
            supports_json_path=scratch_supports if enable_supports or raft else None,
            scale_factor=scale_factor,
            rotate_x=rx,
            rotate_y=ry,
            rotate_z=rz,
            timeout_s=remaining,
        )
        if success:
            return success, detail, rx, ry, rz, True

    # Every candidate failed - report the ORIGINAL requested orientation's
    # own failure back, not whichever candidate happened to run last; it's
    # the one the user actually asked for and the most relevant to show.
    if tried:
        note = f"Also tried {tried} other orientation{'s' if tried != 1 else ''} automatically"
        if tried < len(candidates):
            note += f" (stopped at the {AUTO_ROTATE_BUDGET_S // 60}-minute limit)"
        note += ", and none of them sliced. Try rotating it yourself in the editor.\n\n"
        original_detail = note + original_detail
    return False, original_detail, rotate_x, rotate_y, rotate_z, False


def _head_and_tail(text: str, limit: int) -> str:
    """Shortens text to about `limit` characters by cutting the middle.
    A slice failure's detail starts with this app's own explanation
    (e.g. the deliberate-orientation note above) and ends with the
    slicer's actual error, so keeping only the tail cut the explanation
    off mid-word while the middle is mostly traceback."""
    if len(text) <= limit:
        return text
    marker = "\n[...]\n"
    head = (limit - len(marker)) * 2 // 5
    tail = limit - len(marker) - head
    return text[:head] + marker + text[-tail:]


def slice_and_update(
    job_id: int,
    stl_path: Path,
    enable_supports: bool,
    support_style: str | None,
    scale_factor: float = 1.0,
    rotate_x: float = 0.0,
    rotate_y: float = 0.0,
    rotate_z: float = 0.0,
    resubmit_to_queue: bool = False,
) -> None:
    """Queues this job's slice and returns at once - slicing runs one model
    at a time, in upload order (see slice_queue.py), via
    _slice_and_update_now below. Called as a FastAPI BackgroundTask from
    routers/user.py's upload, re-slice and restore handlers."""
    slice_queue.submit(
        job_id,
        lambda: _slice_and_update_now(
            job_id, stl_path, enable_supports, support_style,
            scale_factor, rotate_x, rotate_y, rotate_z, resubmit_to_queue,
        ),
    )


def _slice_and_update_now(
    job_id: int,
    stl_path: Path,
    enable_supports: bool,
    support_style: str | None,
    scale_factor: float = 1.0,
    rotate_x: float = 0.0,
    rotate_y: float = 0.0,
    rotate_z: float = 0.0,
    resubmit_to_queue: bool = False,
) -> None:
    """Runs slicing for a draft and records the outcome as 'sliced' (ready
    to preview and, if the user wants, submit) or 'slice_failed' - never
    'queued' directly any more, now that slicing and submitting are split;
    see submit_draft below for the separate, explicit action that actually
    puts a job in the queue. Runs on slice_queue's worker thread, queued
    by slice_and_update above, so no request blocks on however long
    slicing takes. Opens its own Session - the request's is long closed
    by the time this runs (see db.py's per-request get_session).

    Output goes to scratch/, not queue/ - a draft's files stay in scratch/
    for as long as it's a draft, however many times it gets re-sliced;
    only submit_draft moves anything into queue/. resubmit_to_queue is
    the one exception: True only when this re-slice started from a job
    that was already queued/approved a moment ago (see start_reslice's
    own was_queued return value, threaded through from
    routers/user.py's reslice()) - on success, that means immediately
    rejoining the shared queue itself, moving scratch/ back to queue/
    inline, right here, rather than landing on 'sliced' waiting for a
    separate manual "Submit to queue" click it was never going to need
    (it was already committed to the queue before this started). Always
    resets to 'queued', never back to 'approved' even if that's what it
    was a moment ago - a materially different file hasn't been
    re-reviewed yet - with a *fresh* queued_at, per the user: any edit
    sends it to the back of the line, the same as a genuinely new
    submission, not the position it already held. On failure, nothing
    special happens beyond the normal draft behavior: it lands on
    'slice_failed', a draft, invisible to admins until the user fixes
    and resubmits it - the job genuinely gives up its claim on a print
    slot until it can actually produce a valid file again, which is
    correct, not a bug: an unprintable file has no business still
    holding a place in line.

    Any unexpected exception here (not just an ordinary slicer failure,
    which run_slice already reports as (False, detail)) still has to leave
    the job in a real terminal-for-this-attempt state rather than stuck at
    'submitted' forever with no way for the user to tell it isn't still
    working - a background task's exceptions don't propagate anywhere a
    user would ever see them.

    If slicing fails at the requested orientation *and* `job.rotation_manual`
    is False, automatically retries other rotations (see rotation_candidates_for) before
    giving up, since real models have repeatedly been fixed by nothing
    more than rotating. If a candidate other than the one requested is
    what actually worked, job.rotate_x/y/z are updated to reflect what
    was *actually* sliced (not silently left showing the orientation
    that failed), and a short note is recorded so this isn't a silent
    surprise - see job_edit.html's own handling of a 'sliced' job with a
    note still set. A job whose rotation was ever deliberately set
    (`rotation_manual`, maintained by start_reslice - see its own and
    models.Job.rotation_manual's docstrings) is never swept past this
    way on failure, regardless of its value or of how many re-slices
    (and page reloads) have happened since - read fresh from `job` here,
    not passed in as a parameter, specifically so it can't go stale
    against whatever start_reslice just committed moments before this
    background task actually runs.
    """
    with Session(engine) as session:
        job = session.get(Job, job_id)
        if job is None:
            return

        scratch_stl, scratch_makerbot, scratch_supports = scratch_paths(job.id)
        try:
            success, detail, used_rotate_x, used_rotate_y, used_rotate_z, auto_rotated = _slice_with_rotation_retry(
                stl_path,
                scratch_makerbot,
                enable_supports,
                support_style,
                scratch_supports,
                scale_factor,
                rotate_x,
                rotate_y,
                rotate_z,
                job.rotation_manual,
                on_progress=lambda note: slice_queue.set_note(job.id, note),
                offset_x=job.offset_x,
                offset_y=job.offset_y,
                raft=job.raft_enabled,
            )
        except Exception as e:
            success, detail, auto_rotated = False, f"Unexpected error while slicing: {e}", False
            used_rotate_x, used_rotate_y, used_rotate_z = rotate_x, rotate_y, rotate_z

        actor = _user_actor(session, job.user_id)
        if success:
            job.makerbot_path = str(scratch_makerbot)
            job.duration_estimate_s = read_makerbot_duration_s(scratch_makerbot)
            job.filament_grams = read_makerbot_filament_g(scratch_makerbot)
            # A raft is drawn from the same file as supports, and it's
            # where the preview learns how far the raft lifts the model.
            if (enable_supports or job.raft_enabled) and scratch_supports.exists():
                job.supports_path = str(scratch_supports)
            else:
                job.supports_path = None  # clear a stale one from a previous re-slice attempt

            if resubmit_to_queue:
                # Per the user: an already-queued job that gets re-sliced
                # immediately rejoins the shared queue on success, rather
                # than landing on 'sliced' waiting for a separate manual
                # "Submit to queue" click it was never going to need - it
                # was already committed to the queue before this started.
                # Mirrors submit_draft's own scratch/->queue/ move, just
                # inline here instead of a separate explicit action.
                queue_stl, queue_makerbot, queue_supports = queue_paths(job.id)
                if scratch_stl.exists():
                    shutil.move(str(scratch_stl), str(queue_stl))
                    job.stl_path = str(queue_stl)
                shutil.move(str(scratch_makerbot), str(queue_makerbot))
                job.makerbot_path = str(queue_makerbot)
                if job.supports_path:  # just set above, still pointing at scratch/ if set at all
                    shutil.move(job.supports_path, str(queue_supports))
                    job.supports_path = str(queue_supports)
                job.status = JobStatus.queued
                job.queued_at = datetime.now(timezone.utc)
            else:
                job.status = JobStatus.sliced

            # Where it was actually sliced: a retry at another orientation
            # is placed the default way, and the slicer moves a model that
            # hasn't been moved onto the plate when it would otherwise hang
            # off an edge (see pipeline.run_slice). The preview reads these.
            if auto_rotated:
                job.offset_x = job.offset_y = 0.0
            placed = placed_offset(detail)
            if placed:
                job.offset_x, job.offset_y = placed
                log_event(
                    session, job.id, actor, "centered",
                    detail=f"hung off the edge of the plate where it was placed by default - centered by its outline (moved x={placed[0]:.1f}, y={placed[1]:.1f} mm)",
                )

            if auto_rotated:
                job.rotate_x, job.rotate_y, job.rotate_z = used_rotate_x, used_rotate_y, used_rotate_z
                job.slice_error = (
                    f"Note: the requested orientation (x={rotate_x:g}, y={rotate_y:g}, z={rotate_z:g}) "
                    f"failed to slice, so this was automatically rotated to "
                    f"x={used_rotate_x:g}, y={used_rotate_y:g}, z={used_rotate_z:g} to make it work."
                )
                log_event(
                    session, job.id, actor, "sliced",
                    detail=f"auto-rotated after the requested orientation failed (now x={used_rotate_x:g}, y={used_rotate_y:g}, z={used_rotate_z:g})",
                )
            else:
                job.slice_error = None  # clear a stale one from a previous failed attempt
                log_event(session, job.id, actor, "sliced")
            if resubmit_to_queue:
                log_event(session, job.id, actor, "queued", detail="automatic - rejoined the queue after a re-slice, with a fresh wait time")
        else:
            job.status = JobStatus.slice_failed
            job.slice_error = _head_and_tail(detail, 4000)  # cap - slicer output can be long
            log_event(session, job.id, actor, "slice_failed", detail=_head_and_tail(job.slice_error, 1000))

        session.add(job)
        session.commit()


def fail_interrupted_slices() -> int:
    """Marks every job still 'submitted' as 'slice_failed', returning how
    many. Called once at startup (main.py), before anything can queue a
    slice: slicing state lives only in memory (see slice_queue.py), so a
    'submitted' job at that point is one a restart or crash interrupted,
    and it would otherwise show "slicing" forever. A slice_failed draft
    can be re-sliced from its edit page."""
    with Session(engine) as session:
        stuck = session.exec(select(Job).where(Job.status == JobStatus.submitted)).all()
        for job in stuck:
            job.status = JobStatus.slice_failed
            job.slice_error = "Slicing was interrupted because the app restarted before it finished. Open Edit and re-slice it."
            session.add(job)
            log_event(session, job.id, "system", "slice_failed", detail="interrupted by an app restart")
        session.commit()
        return len(stuck)


MIN_SCALE_FACTOR = 0.01  # 1% - below this, a model isn't meaningfully printable any more
MAX_SCALE_FACTOR = 100.0  # 10000% - a model exported in the wrong units can be ~1 mm across
# How far a model can be moved from the middle of the plate, in mm - the
# plate's own width; anything further is off it entirely.
MAX_OFFSET_MM = 295.0


def start_reslice(
    session: Session,
    job: Job,
    enable_supports: bool,
    support_style: str | None,
    scale_factor: float = 1.0,
    rotate_x: float = 0.0,
    rotate_y: float = 0.0,
    rotate_z: float = 0.0,
    rotation_touched: bool = False,
    auto_orient: bool = False,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
    raft: bool = False,
) -> tuple[Path, bool]:
    """Resets a draft to re-slice the same already-uploaded file with new
    settings - the whole point of splitting slicing from submitting: a
    user can freely iterate on support settings, scale, or now rotation
    (see models.Job.rotate_x/y/z) before ever deciding to submit.

    rotation_touched is this one form submission's own signal that a
    rotation control was actually used (see job_edit.html's
    "rotation_touched" hidden field) - OR'd into job.rotation_manual
    (sticky once True - see that column's own docstring) rather than
    replacing it outright, so a re-slice that doesn't touch rotation at
    all (toggling supports, say) can't accidentally un-mark a job whose
    orientation was already deliberately chosen on an *earlier*
    re-slice. auto_orient is the one explicit way back the other
    direction - job_edit.html's own checkbox for "let this app search
    for a working orientation automatically on this re-slice" -
    overriding both the incoming flag and whatever was already sticky.
    The actual sweep-or-not decision this drives happens later, in
    slice_and_update/_slice_with_rotation_retry, reading job.rotation_manual
    fresh once the background task this kicks off actually runs - not
    passed through as a parameter, so it can never go stale against what
    gets committed here.

    Also reachable for an already-queued/approved job, per the user,
    after "Edit was supposed to be all edit capability... same as the
    edit before queuing" - not just color, which is all it was scoped to
    right after that page first got reused for queued jobs. A queued
    job's files already live in queue/, not scratch/ (see
    storage.queue_paths vs scratch_paths) - this moves them back before
    slicing touches anything, the mirror image of what submit_draft does
    going the other way, so the rest of this function (and
    slice_and_update below) can treat every case identically from here.
    While it's mid-reslice, status is 'submitted' - the *same* status a
    brand new upload sits in while its own first slice runs - which, as
    a side effect with no special-casing needed, pulls it out of
    active_jobs() (models.QUEUE_STATUSES doesn't include it) for exactly
    as long as slicing takes: per the user, deliberately, so an admin
    can never approve/release a file that's still being written.

    Returns (stl_path, was_queued) - was_queued has to be threaded
    through to slice_and_update's own BackgroundTask call (see
    routers/user.py's reslice()), since by the time that task actually
    runs, job.status here has already been flipped to 'submitted' and
    there's no way to recover "was this queued a moment ago" from the
    job itself any more.

    No bounds check on the rotation angles the way scale gets one - any
    float is a valid rotation (sin/cos are periodic, so e.g. 370 degrees
    and 10 degrees produce the identical result), there's no "too
    rotated" the way there's a "too small/too large" for scale."""
    _require_status(job, JobStatus.uploaded, JobStatus.sliced, JobStatus.slice_failed, JobStatus.queued, JobStatus.approved)
    first_slice = job.status == JobStatus.uploaded
    if not (MIN_SCALE_FACTOR <= scale_factor <= MAX_SCALE_FACTOR):
        raise JobActionError(
            f"Scale must be between {MIN_SCALE_FACTOR * 100:.0f}% and {MAX_SCALE_FACTOR * 100:.0f}%."
        )
    if not all(math.isfinite(v) and abs(v) <= MAX_OFFSET_MM for v in (offset_x, offset_y)):
        raise JobActionError("That position is off the build plate. Click \"Center on plate\" and re-slice.")
    was_queued = job.status in (JobStatus.queued, JobStatus.approved)
    if was_queued:
        queue_stl, queue_makerbot, queue_supports = queue_paths(job.id)
        scratch_stl, scratch_makerbot, scratch_supports = scratch_paths(job.id)
        if queue_stl.exists():
            shutil.move(str(queue_stl), str(scratch_stl))
            job.stl_path = str(scratch_stl)
        if queue_makerbot.exists():
            shutil.move(str(queue_makerbot), str(scratch_makerbot))
        if queue_supports.exists():
            shutil.move(str(queue_supports), str(scratch_supports))
    job.supports_enabled = enable_supports
    job.support_style = support_style
    job.scale_factor = scale_factor
    job.rotate_x = rotate_x
    job.rotate_y = rotate_y
    job.rotate_z = rotate_z
    job.offset_x = offset_x
    job.offset_y = offset_y
    job.raft_enabled = raft
    job.rotation_manual = False if auto_orient else (job.rotation_manual or rotation_touched)
    job.status = JobStatus.submitted
    job.slice_error = None
    session.add(job)
    style_detail = (
        f"supports={enable_supports}"
        + (f" style={support_style}" if support_style else "")
        + (" raft" if raft else "")
        + (f" scale={scale_factor:.2f}" if scale_factor != 1.0 else "")
        + (
            f" rotate=({rotate_x:.1f},{rotate_y:.1f},{rotate_z:.1f})"
            + (" [manual]" if job.rotation_manual and (rotate_x, rotate_y, rotate_z) == (0.0, 0.0, 0.0) else "")
            if job.rotation_manual or (rotate_x, rotate_y, rotate_z) != (0.0, 0.0, 0.0)
            else ""
        )
        + (f" move=({offset_x:.1f},{offset_y:.1f})" if (offset_x, offset_y) != (0.0, 0.0) else "")
        + (" [auto-orient requested]" if auto_orient else "")
        + (" (was queued - temporarily left the queue while this re-slices)" if was_queued else "")
    )
    log_event(session, job.id, _user_actor(session, job.user_id), "slice_started" if first_slice else "reslice_started", detail=style_detail)
    session.commit()
    return Path(job.stl_path), was_queued


def start_chosen_slice(session: Session, job: Job) -> Path:
    """Starts slicing an 'uploaded' job (one of several from a zip, saved
    unsliced until its user picks it - see models.JobStatus.uploaded)
    with the settings it was uploaded with. Returns the STL path for the
    caller to queue slice_and_update on; slices run one at a time in the
    order they're started (slice_queue.py), so the order a user clicks
    Slice is the order they slice in."""
    _require_status(job, JobStatus.uploaded)
    job.status = JobStatus.submitted
    session.add(job)
    log_event(session, job.id, _user_actor(session, job.user_id), "slice_started", detail="chosen from a zip upload")
    session.commit()
    return Path(job.stl_path)


def submit_draft(session: Session, job: Job) -> Job:
    """The explicit "submit to queue" action - moves a successfully-sliced
    draft's files from scratch/ to queue/ and actually puts it in the
    queue. Nothing before this point (uploading, slicing, re-slicing) is
    ever visible to an admin or counted in queue_position - see
    active_jobs() above."""
    _require_status(job, JobStatus.sliced)
    scratch_stl, scratch_makerbot, scratch_supports = scratch_paths(job.id)
    queue_stl, queue_makerbot, queue_supports = queue_paths(job.id)
    if scratch_stl.exists():
        shutil.move(str(scratch_stl), str(queue_stl))
        job.stl_path = str(queue_stl)
    if scratch_makerbot.exists():
        shutil.move(str(scratch_makerbot), str(queue_makerbot))
        job.makerbot_path = str(queue_makerbot)
    if scratch_supports.exists():
        shutil.move(str(scratch_supports), str(queue_supports))
        job.supports_path = str(queue_supports)
    job.status = JobStatus.queued
    job.queued_at = datetime.now(timezone.utc)
    session.add(job)
    log_event(session, job.id, _user_actor(session, job.user_id), "queued")
    session.commit()
    session.refresh(job)
    return job


def mark_finished(
    session: Session,
    job: Job,
    admin: Admin | None,
    success: bool,
    reason: str = "",
    current_process: dict | None = None,
) -> Job:
    """Records a print's outcome - a manual admin action (`admin` set), or
    an automatic one (`admin=None`, actor logged as `"system"` - same
    convention `cleanup_drafts.py` already uses for automated draft
    expiry) from check_and_finish_active_print() below, now that live
    printer status reporting exists (see release() above and
    print_progress()) to actually notice a print ending on its own.

    current_process: the printer's own current_process reading, if the
    caller already has a fresh one on hand - check_and_finish_active_print
    does, from the very read that confirmed completion, and passes it
    straight through here rather than this function reading again a
    moment later, which risks missing it entirely (the printer can
    clear current_process right as a print ends - see that function's
    own docstring). The manual Mark done/Mark failed path has no such
    reading queued up, so it takes its own fresh, best-effort one
    instead. Either way, feeds Job.actual_duration_s (see that field's
    own comment, and _duration_correction_factor, for why this is a
    more accurate "how long did this actually take" than the wall-clock
    finished_at - released_at fallback) whenever current_process
    actually matches this job's file and reports elapsed_time.

    Also captures a photo of the build plate via the printer's camera,
    regardless of outcome - success, failure, or (today, since there's no
    separate "stopped manually" state yet) whatever this was marked as -
    so both the submitting user and an admin have a visual record of what
    actually happened, not just a status word. Per the user: this also
    lets an admin visually confirm which physical print belongs to which
    submitter's claim. A failed capture (camera unreachable, printer
    already powered back off, etc.) never blocks recording the print's
    own outcome - it's a best-effort extra, not a precondition, and the
    reason for a missing photo is still recorded in the log entry either
    way. `reason` is prepended to that photo-outcome log note either way
    (e.g. why an automatic detection decided this was a failure, or that
    it detected completion), and - on a failure specifically - is also
    stored on Job.failure_reason so the submitter sees *why*, not just
    that it failed (see routers/admin.py's mark_failed_job, which
    requires one from a manual "Mark failed" the same way reject()
    requires admin_note). Ignored on success: a 'done' job has nothing to
    explain.

    `finished_at` is stamped *after* the photo attempt below, not before -
    per the user, now that automatic detection (check_and_finish_active_print)
    means this whole function typically runs within ~15s of the printer
    actually reporting the print over, rather than depending on an admin
    noticing and clicking by hand. A few extra seconds spent trying to
    reach the camera is a small, bounded price (capture_photo's own
    connect+capture timeouts cap it well under a minute even on total
    failure - see printer.py) for finished_at reflecting the true end of
    the whole "wrap this job up" sequence, not just the instant this
    function happened to start - see _duration_correction_factor above,
    which this timestamp directly feeds."""
    if job.status in (JobStatus.done, JobStatus.failed):
        raise JobActionError(f"This job was already marked {job.status.value}.")
    _require_status(job, JobStatus.printing)
    # Claims the job before the slow part below (a fresh printer read
    # and a photo, several seconds): only one caller can move it off
    # 'printing', and the status is saved at once. Checking `job.status`
    # alone let three "Mark failed" clicks within 23 seconds on a real
    # job each pass, each logging its own 'failed' and taking its own
    # photo - every one of them had loaded the job before the first
    # finished. The automatic poller goes through here too.
    new_status = JobStatus.done if success else JobStatus.failed
    claimed = session.exec(
        update(Job)
        .where(Job.id == job.id, Job.status == JobStatus.printing)
        .values(status=new_status)
        .execution_options(synchronize_session=False)
    ).rowcount
    session.commit()
    session.refresh(job)
    if claimed != 1:
        raise JobActionError(f"This job was already marked {job.status.value}.")
    if not success and reason:
        job.failure_reason = reason
    move_job_to_archive(job)

    if current_process is None and job.makerbot_path:
        try:
            current_process = system_information().get("current_process")
        except PrinterError:
            current_process = None
    duration_detail = ""
    if (
        current_process
        and job.makerbot_path
        and Path(current_process.get("filename") or "").name == Path(job.makerbot_path).name
        and current_process.get("elapsed_time") is not None
    ):
        job.actual_duration_s = current_process["elapsed_time"]
        duration_detail = "actual duration captured"

    try:
        jpeg_data = capture_photo()
        photo_path = archive_photo_path(job.id)
        photo_path.write_bytes(jpeg_data)
        job.photo_path = str(photo_path)
        photo_detail = "photo captured"
    except PrinterError as e:
        photo_detail = f"photo capture failed: {e}"
    job.finished_at = datetime.now(timezone.utc)
    if duration_detail:
        photo_detail = f"{duration_detail}; {photo_detail}"
    if reason:
        photo_detail = f"{reason}; {photo_detail}"

    session.add(job)
    actor = _admin_actor(admin) if admin is not None else "system"
    log_event(session, job.id, actor, job.status.value, detail=photo_detail)
    session.commit()
    session.refresh(job)
    return job


def cancel_printing_job(session: Session, job: Job, admin: Admin, reason: str) -> Job:
    """An admin's "Cancel print": stops the print on the printer, then
    records the job as failed with `reason`, the same as "Mark failed"
    (photo, actual duration and all - see mark_finished). Marking a job
    failed alone doesn't stop the printer, and a real failed print kept
    going after it. If the printer can't be told to stop, nothing is
    recorded and the admin is told to cancel it on the printer itself.
    See printer.cancel_print for where the command comes from."""
    _require_status(job, JobStatus.printing)
    if not reason.strip():
        raise JobActionError("Give a reason, so the submitter knows why it was stopped.")
    try:
        cancel_print()
    except PrinterError as e:
        raise JobActionError(f"{e} Cancel it on the printer's own screen, then use Mark failed.")
    return mark_finished(session, job, admin, False, reason=f"cancelled from the app - {reason.strip()}")


def cancel_still_running_print(session: Session, admin: Admin) -> Job | None:
    """Stops a print the printer is still running after its job was
    already marked done or failed here (the admin dashboard's "still
    printing" banner). Logs it on that job, which it returns; None if the
    printer isn't running one of this app's finished jobs any more."""
    current = untracked_print_in_progress(session)
    job = current.get("job") if current else None
    if job is None or job.status not in (JobStatus.done, JobStatus.failed):
        return None
    try:
        cancel_print()
    except PrinterError as e:
        raise JobActionError(f"{e} Cancel it on the printer's own screen.")
    log_event(session, job.id, _admin_actor(admin), "print_cancelled", detail="stopped from the app after it was already marked " + job.status.value)
    session.commit()
    return job


def check_and_finish_active_print(session: Session) -> Job | None:
    """Polled from a background thread (see main.py's startup handler),
    not from any request - the actual point of "automatic," per the user
    after noticing every real photo-capture failure so far traced back to
    the same root cause: the connection dying in the gap between a print
    actually finishing and an admin *noticing* and clicking "Mark done."
    Closing that gap is the whole reason this exists, not just saving a
    click - the connection this uses is whichever one was already live
    from the most recent progress poll, not one that's had time to go
    idle or get killed by a cancel in the meantime.

    Deliberately conservative: only acts on an *explicit* positive signal
    from the printer (`current_process.complete`/`cancelled`/`error`),
    never on absence or ambiguity. If current_process has already gone
    missing or stopped matching this job's file by the time this polls -
    which can genuinely happen if the printer clears it before an
    in-between poll catches the transition, or the connection simply
    isn't reachable this round - this does nothing and leaves the job
    `printing`, same as if this feature didn't exist, rather than guess
    at an outcome it can't actually confirm. The manual Mark done/Mark
    failed buttons stay exactly as they were - a safety net for whatever
    this misses, not something this replaces.

    Returns the job if it just took action, else None (nothing printing,
    printer unreachable, or nothing conclusive to act on yet)."""
    job = session.exec(select(Job).where(Job.status == JobStatus.printing)).first()
    if job is None or not job.makerbot_path:
        return None
    try:
        info = system_information()
    except PrinterError:
        return None
    current = info.get("current_process")
    if not current or Path(current.get("filename") or "").name != Path(job.makerbot_path).name:
        return None

    error = current.get("error")
    cancelled = bool(current.get("cancelled"))
    complete = bool(current.get("complete"))
    if cancelled or error:
        why = "cancelled at the printer" if cancelled else f"printer reported an error: {error}"
        return mark_finished(
            session, job, admin=None, success=False, reason=f"detected automatically - {why}", current_process=current
        )
    if complete:
        return mark_finished(
            session, job, admin=None, success=True, reason="detected automatically - print complete", current_process=current
        )
    return None


_AUTO_FINISH_POLL_INTERVAL_S = 15

# Whether an untracked print (see untracked_print_in_progress above) has
# already been logged for the episode currently in progress - module-level,
# in-memory, not persisted, deliberately: this only exists to stop the
# poller writing a fresh log entry every 15s for however long the same
# untracked print keeps running, not to survive an app restart (a restart
# mid-episode just logs it again once, which is fine - it's still true).
_untracked_print_logged = False


def _log_untracked_print_once(session: Session) -> None:
    """Called every poll tick alongside check_and_finish_active_print -
    unlike that function, this runs unconditionally rather than being
    gated behind the app's own database already believing something is
    printing, since catching exactly the case where it *doesn't* believe
    that (but the printer disagrees) is the whole point - see
    untracked_print_in_progress's own docstring for the real incident
    this exists because of. Logs once when an episode starts, not
    again until it's over (see _untracked_print_logged above) and a new
    one begins - admin-visible immediately either way via the dashboard's
    own live banner, which doesn't depend on this log entry at all."""
    global _untracked_print_logged
    current = untracked_print_in_progress(session)
    if current is not None:
        if not _untracked_print_logged:
            _untracked_print_logged = True
            job = current.get("job")
            if job is not None and job.status in (JobStatus.done, JobStatus.failed):
                # Marked finished here while the printer kept going - see
                # admin_dashboard.html's banner for this same case.
                log_event(
                    session, job.id, "system", "still_printing",
                    detail=(
                        f"Marked {job.status.value}, but the printer is still printing "
                        "it - it has to be cancelled on the printer itself."
                    ),
                )
            else:
                log_event(
                    session, None, "system", "untracked_print_detected",
                    detail=(
                        f"Printer reports actively printing "
                        f"{current.get('filename') or 'an unknown file'!r} with no "
                        "matching queue job - likely started directly from the "
                        "printer's own controls, not released through the app."
                    ),
                )
            session.commit()
    else:
        _untracked_print_logged = False


def _auto_finish_poll_loop():
    while True:
        try:
            with Session(engine) as session:
                check_and_finish_active_print(session)
                _log_untracked_print_once(session)
        except Exception:
            # Best-effort background loop - never let one bad tick (a
            # transient DB hiccup, an unexpected reply shape) kill the
            # whole poller. The manual Mark done/Mark failed buttons are
            # always there regardless of whether this is working.
            pass
        time.sleep(_AUTO_FINISH_POLL_INTERVAL_S)


def start_auto_finish_poller() -> None:
    """Starts the loop above on a daemon thread - called once, from
    main.py's startup handler. See check_and_finish_active_print() for
    what it actually checks each tick, and why it's deliberately
    conservative about when it acts."""
    threading.Thread(target=_auto_finish_poll_loop, daemon=True).start()


# 5 minutes - disk space doesn't need checking anywhere near as often as
# a print's own live status; frequent enough to catch a filling disk
# well before it's an emergency, far too infrequent for the check itself
# (a handful of stat() calls) to ever be a real cost.
_DISK_SPACE_POLL_INTERVAL_S = 300

# Which mountpoint labels (sysmetrics.disk_mounts()'s own) are currently
# past LOW_DISK_THRESHOLD_PERCENT and already logged - same
# episode-based shape as _untracked_print_logged above: log once when a
# mountpoint crosses into low space, stay silent on every later tick
# while it's still low, and allow a fresh log entry if it clears and
# fills up again later rather than only ever firing once per process
# lifetime.
_disk_space_logged: set[str] = set()


def _disk_space_poll_loop():
    while True:
        try:
            low = {m["label"]: m for m in sysmetrics.low_disk_mounts()}
            with Session(engine) as session:
                for label, mount in low.items():
                    if label in _disk_space_logged:
                        continue
                    _disk_space_logged.add(label)
                    log_event(
                        session, None, "system", "low_disk_space",
                        detail=(
                            f"{label} ({mount['path']}) is at "
                            f"{mount['percent']:.0f}% used - see /admin/system "
                            "for current disk space on every mountpoint."
                        ),
                    )
                session.commit()
            # Cleared mountpoints can log again if they fill up a second
            # time later - only ever done outside the loop above so a
            # label clearing mid-iteration can't affect this same tick's
            # own logging decision for it.
            for label in list(_disk_space_logged):
                if label not in low:
                    _disk_space_logged.discard(label)
        except Exception:
            # Best-effort background loop, same shape as every other
            # poller here - never let one bad tick (a transient /proc or
            # disk read) kill the whole thing.
            pass
        time.sleep(_DISK_SPACE_POLL_INTERVAL_S)


def start_disk_space_poller() -> None:
    """Starts the loop above on a daemon thread - called once, from
    main.py's startup handler, alongside start_auto_finish_poller.
    Closes README.md's Backups & recovery to-do item: low disk space on
    the OS drive, the data drive, or either backup drive should be
    surfaced before a backup silently fails or the queue can't accept
    new uploads, not discovered after the fact - a permanent activity-
    log record even if nobody happens to be looking at the dashboard
    when it first crosses the threshold. The dashboard's own live
    banner (routers/admin.py's _dashboard_context, same
    sysmetrics.low_disk_mounts() call) is the immediate, no-log-diving-
    required version of the same check for whoever's looking right
    now."""
    threading.Thread(target=_disk_space_poll_loop, daemon=True).start()
