"""Admin login/dashboard/queue actions. Deliberately no *open* self-service
signup here - the very first admin account is provisioned out-of-band via
create_admin.py, run by whoever controls the server; every one after that
can be created from inside here (see the admin account management section
below) by an admin who's already signed in, never by an outsider. Approving/
releasing print jobs is a position of trust over many users' shared printer
time; open admin signup would defeat the whole point of the review gate."""

import time
import zoneinfo
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from sqlmodel import Session, select

import sysmetrics
from auth import (
    admin_by_username,
    apply_remembered_name,
    check_lockout,
    generate_password,
    generate_pin,
    hash_secret,
    record_failed_login,
    record_successful_login,
    require_admin,
    verify_secret,
)
from backup import get_backup_history, get_last_successful_backup, is_stale
from backup import manifest as backup_manifest
from db import get_session
from feedback import FUTURE_OCCURRED_AT_ERROR, create_feedback, list_feedback, occurred_at_is_future
from filters import (
    apply_user_filters,
    event_filter_params,
    filtered_redirect as _filtered_redirect,
    job_filter_params,
    job_filters_from_query_params,
    query_suffix as _query_suffix,
    user_filter_params,
)
from jobs import (
    JobActionError,
    _admin_actor,
    cancel_printing_job,
    cancel_still_running_print,
    active_jobs,
    all_events,
    approve,
    corrected_duration_estimate_s,
    delete_all_old_jobs,
    delete_old_job,
    distinct_event_actions,
    distinct_job_colors,
    filament_status,
    finished_jobs,
    format_duration,
    is_old_job,
    job_events,
    log_event,
    mark_finished,
    printing_eta,
    queue_wait_seconds,
    reject,
    release,
    reprint_job,
    requeue_job,
    restored_copy_in_progress,
    send_job_back,
    slice_and_update,
    untracked_print_in_progress,
    user_has_active_jobs,
)
from models import Admin, Color, Job, JobStatus, QUEUE_STATUSES, Settings, TERMINAL_STATUSES, User
from printer import PrinterError, connection_status, pairing_status, start_pairing, system_information
from pseudonyms import Scrubber
from support_bundle import build_support_bundle
from templates_env import is_valid_timezone, set_display_timezone, set_print_time_thresholds, templates
from themes import DEFAULT_MODE, MODES, effective_theme, is_theme_selectable, is_valid_mode, is_valid_theme, theme_choices

router = APIRouter(prefix="/admin")

# See auth.apply_remembered_name's own docstring. A separate cookie from
# routers/user.py's own - two entirely separate login pages/accounts.
REMEMBERED_NAME_COOKIE = "queue3d_remembered_admin_username"

# Every JobStatus that can actually appear in active_jobs()/finished_jobs()
# respectively - the status dropdown on each filtered view (see
# templates/_job_filters.html) only ever offers a value that view's own
# query could actually return, not every JobStatus that exists (a draft
# status, e.g., can never show up on the admin queue or finished-jobs
# pages at all - see models.py's three-way status partition).
_QUEUE_STATUS_VALUES = [s.value for s in QUEUE_STATUSES]
_TERMINAL_STATUS_VALUES = [s.value for s in TERMINAL_STATUSES]




@router.get("/login")
def login_form(request: Request):
    # Pre-fills Username from a remembered previous login on this device,
    # if any (see auth.apply_remembered_name) - the exact same "username"
    # template variable a failed-login round-trip already populates
    # below, so admin_login.html needs no change at all for this.
    remembered_username = request.cookies.get(REMEMBERED_NAME_COOKIE)
    return templates.TemplateResponse(request, "admin_login.html", {"username": remembered_username})


@router.post("/login")
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    session: Session = Depends(get_session),
):
    username = username.strip()
    admin = admin_by_username(session, username)
    if admin is not None:
        lockout_error = check_lockout(admin)
        if lockout_error:
            return templates.TemplateResponse(
                request, "admin_login.html", {"error": lockout_error, "username": username}
            )
    if admin is None or not verify_secret(password, admin.password_hash):
        if admin is not None:
            record_failed_login(session, admin)
        return templates.TemplateResponse(
            request,
            "admin_login.html",
            {"error": "Username and password didn't match.", "username": username},
        )
    if admin.disabled:
        return templates.TemplateResponse(
            request,
            "admin_login.html",
            {"error": "This admin account has been disabled. Contact another admin.", "username": username},
        )

    record_successful_login(session, admin)
    request.session["admin_id"] = admin.id
    response = RedirectResponse("/admin/dashboard", status_code=303)
    apply_remembered_name(response, REMEMBERED_NAME_COOKIE, admin.remember_me, admin.username)
    return response


@router.post("/logout")
def logout(request: Request):
    request.session.pop("admin_id", None)
    return RedirectResponse("/admin/login", status_code=303)


def _dashboard_context(session: Session, admin: Admin, action_error: str | None = None, filters: dict | None = None):
    filters = filters or {}
    last_backup = get_last_successful_backup(session)
    threshold_days = get_settings(session).old_job_threshold_days
    # Always the *true*, unfiltered count - this banner is a global
    # backlog indicator ("go look at /admin/jobs/old"), not a "how many
    # of what you're currently filtering for are old" figure. Computing
    # it from a filtered query would make a real backlog silently
    # disappear from view just because the current filter happens not to
    # match any of it.
    old_job_count = sum(1 for job in active_jobs(session) if is_old_job(job, threshold_days))
    rows = []
    for job in active_jobs(session, **filters):
        # Split out, not just shown-alongside - an old, still-undecided
        # job moves to /admin/jobs/old entirely (see that route below),
        # per the user: "mutually exclusive, not shown in both."
        if is_old_job(job, threshold_days):
            continue
        user = session.get(User, job.user_id)
        estimate_s = corrected_duration_estimate_s(session, job)
        wait_s = queue_wait_seconds(job)
        rows.append(
            {
                "job": job,
                "user_name": user.name if user else "?",
                "eta": printing_eta(session, job),
                "duration_estimate_s": estimate_s,
                "duration_display": format_duration(estimate_s) if estimate_s else None,
                "queue_wait_display": format_duration(wait_s) if wait_s is not None else None,
                "filament": filament_status(session, job),
            }
        )
    return {
        "admin": admin,
        "last_backup": last_backup,
        "backup_stale": is_stale(last_backup),
        # Live, not cached - the same sysmetrics.low_disk_mounts() call
        # jobs.start_disk_space_poller() uses for its own once-per-
        # episode activity-log entry, so a low mountpoint is surfaced
        # here immediately for whoever's actually looking at the
        # dashboard right now, not only discoverable in the log later.
        "low_disk_mounts": sysmetrics.low_disk_mounts(),
        "rows": rows,
        "old_job_count": old_job_count,
        "old_job_threshold_days": threshold_days,
        "action_error": action_error,
        "printer_status": connection_status(),
        "pairing": pairing_status(),
        # Live, not cached - checked fresh on every dashboard load, per
        # the user, after a real dial-triggered reprint at the printer
        # itself went completely unnoticed by the app. See
        # jobs.untracked_print_in_progress's own docstring.
        "untracked_print": untracked_print_in_progress(session),
        # Filter form state - see templates/_job_filters.html. Scoped to
        # QUEUE_STATUSES only (queued/approved/printing) - nothing else
        # can ever appear in this view's own query to begin with.
        "filter_action": "/admin/dashboard",
        "filter_colors": distinct_job_colors(session),
        "filter_statuses": _QUEUE_STATUS_VALUES,
        "filter_date_label": "Queued",
        "filter_show_user": True,
        **{f"filter_{k}": v for k, v in filters.items()},
    }


@router.get("/dashboard")
def dashboard(
    request: Request,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
    filters: dict = Depends(job_filter_params),
):
    return templates.TemplateResponse(
        request, "admin_dashboard.html", _dashboard_context(session, admin, filters=filters)
    )


@router.get("/clock")
def server_clock(admin: Admin = Depends(require_admin)):
    """The Pi's clock, for admin_dashboard.html to compare with the
    browser's. Fetched, not rendered into the page: a page reopened from
    the browser's cache would carry an old time and raise a false alarm."""
    return {"now": time.time()}


@router.get("/dashboard/jobs-table")
def dashboard_jobs_table(
    request: Request,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
    filters: dict = Depends(job_filter_params),
):
    """Just the queue table, for the htmx polling in
    templates/_admin_jobs_table.html to re-fetch while a job is still
    printing - see that template for why polling stops on its own once
    none are. Mirrors routers/user.py's identical dashboard_jobs_table,
    same reasoning: takes the same filter query params as /dashboard so
    a filtered view doesn't silently revert to unfiltered every poll."""
    context = _dashboard_context(session, admin, filters=filters)
    return templates.TemplateResponse(request, "_admin_jobs_table.html", context)


@router.get("/printer-status")
def printer_status_fragment(
    request: Request,
    admin: Admin = Depends(require_admin),
):
    """Just the printer-status banner, for the htmx polling in
    templates/_printer_status.html to re-fetch while pairing is in
    progress - see that template for why polling stops on its own once
    it's done."""
    return templates.TemplateResponse(
        request,
        "_printer_status.html",
        {"printer_status": connection_status(), "pairing": pairing_status()},
    )


@router.post("/printer/pair")
def printer_pair(
    request: Request,
    admin: Admin = Depends(require_admin),
):
    """Kicks off pairing in the background (see printer.start_pairing) -
    a no-op if one's already running - then sends the admin straight back
    to the dashboard, which shows the "waiting for the dial press" state
    (and starts polling for it) from _dashboard_context above."""
    start_pairing()
    return RedirectResponse("/admin/dashboard", status_code=303)


@router.get("/printer/info")
def printer_info(
    request: Request,
    admin: Admin = Depends(require_admin),
):
    """Raw `get_system_information` reply from the printer - see
    printer.system_information(). Exists to find out what this actually
    contains (particularly `current_process` while a job is printing,
    towards a real progress indicator - see README.md's Printer to-do
    list) since MakerBot never documented this JSON-RPC method anywhere;
    not wired into anything else yet."""
    error = None
    info = None
    try:
        info = system_information()
    except PrinterError as e:
        error = str(e)
    return templates.TemplateResponse(
        request, "admin_printer_info.html", {"admin": admin, "info": info, "error": error}
    )


def _system_context(admin: Admin) -> dict:
    hist = sysmetrics.history()
    snap = sysmetrics.snapshot()
    recv_series = [s.net_recv_kBps for s in hist]
    sent_series = [s.net_sent_kBps for s in hist]
    disk_root_pct = snap["disk_root"].used / snap["disk_root"].total * 100
    disk_data_pct = (
        snap["disk_data"].used / snap["disk_data"].total * 100 if snap["disk_data"] else None
    )
    return {
        "admin": admin,
        "snapshot": snap,
        "uptime": format_duration(snap["uptime_s"]),
        "disk_root_pct": disk_root_pct,
        "disk_data_pct": disk_data_pct,
        "disk_mounts": sysmetrics.disk_mounts(),
        # The most recent sample on its own, for the "top" section's
        # live bars - separate from the *_series lists below, which are
        # the full history each chart needs. None for the brief instant
        # before the sampler's first tick has landed.
        "latest": hist[-1] if hist else None,
        # Transposed from "one Sample per tick, cpu_percpu across cores"
        # into "one series per core, across every tick" - what the
        # per-core history chart actually needs to draw one polyline per
        # core. A brand new history (nothing sampled yet on a
        # just-started server) safely produces an empty list of series,
        # not an error - the template renders an empty chart area rather
        # than a stale/fake one.
        "cpu_series": list(zip(*(s.cpu_percpu for s in hist))) if hist else [],
        "mem_series": [s.mem_percent for s in hist],
        "swap_series": [s.swap_percent for s in hist],
        "net_recv_series": recv_series,
        "net_sent_series": sent_series,
        # A sensible floor (64 KB/s) rather than scaling to whatever
        # tiny amount of traffic happened to occur - otherwise a mostly-
        # idle network would make ordinary background chatter look like
        # it's constantly maxing out the chart.
        "net_max": max([64.0] + recv_series + sent_series),
    }


@router.get("/system")
def system_page(
    request: Request,
    admin: Admin = Depends(require_admin),
):
    """The full page - see _system_metrics.html for the actual gauges/
    charts, shared with the self-polling fragment below so the two can
    never drift apart in what they render."""
    return templates.TemplateResponse(request, "admin_system.html", _system_context(admin))


@router.get("/system/refresh")
def system_refresh(
    request: Request,
    admin: Admin = Depends(require_admin),
):
    """Polled by `_system_metrics.html`'s own `hx-trigger` at the same
    cadence the background sampler actually produces new data
    (sysmetrics.SAMPLE_INTERVAL_S) - a faster poll would just re-render
    the identical numbers for nothing."""
    return templates.TemplateResponse(request, "_system_metrics.html", _system_context(admin))


@router.get("/backups")
def backups_page(
    request: Request,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """See README.md's Backups & recovery to-do item: an admin-visible
    way to confirm backups are actually capturing what's expected,
    rather than trusting the dashboard's single "last backup" timestamp
    alone. Two halves - `records` is the full attempt history
    (backup.get_backup_history); `manifest` is a live stat of what's
    actually sitting at each target right now (backup.manifest) - a log
    entry claiming success and the real file on disk are two different
    things to check."""
    return templates.TemplateResponse(
        request,
        "admin_backups.html",
        {
            "admin": admin,
            "records": get_backup_history(session),
            "manifest": backup_manifest(),
        },
    )


def _get_job_or_404(session: Session, job_id: int) -> Job:
    job = session.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="No such job")
    return job


# Where a queue action (approve/reject/release/mark_done/mark_failed)
# redirects on success, and which template+context re-renders it inline
# on failure - keyed by an optional return_to form field each action
# route below now accepts. Exists because an "old" job (see
# jobs.is_old_job) is excluded from the normal /admin/dashboard queue
# entirely, not just flagged there too (per the user: "mutually
# exclusive, not shown in both") - so approve/reject/release still have
# to work *from* /admin/jobs/old for a job that literally cannot appear
# on the main dashboard any more. Defaults to the main dashboard so
# every pre-existing form (which never sends this field) keeps working
# unchanged.
_RETURN_TARGETS = {
    "/admin/dashboard": (
        "admin_dashboard.html",
        lambda session, admin, error, filters: _dashboard_context(session, admin, error, filters),
    ),
    "/admin/jobs/old": (
        "admin_old_jobs.html",
        lambda session, admin, error, filters: _old_jobs_context(session, admin, error, filters),
    ),
}


def _perform_action(
    request: Request,
    session: Session,
    admin: Admin,
    job_id: int,
    action_fn,
    *args,
    return_to: str = "/admin/dashboard",
):
    """Shared body for every queue action below: look up the job, run the
    requested transition, and either redirect (success) or re-render
    wherever the action was actually submitted from with the error
    inline (failure) - e.g. releasing a job that isn't approved, or
    rejecting without a note.

    On success, carries the request's own current query string along
    (see _filtered_redirect/_query_suffix) - every action <form> on a
    filtered admin_dashboard.html/admin_old_jobs.html posts to a URL
    built with that same suffix (see those templates), so approving/
    rejecting/releasing/etc. from a filtered view lands back on that
    identical filtered view rather than silently resetting to unfiltered -
    *unless* that same filter would now show zero rows (see
    _filtered_redirect's own docstring), in which case it's dropped
    instead of leaving the admin on a real but empty-looking page. Read
    straight from request.query_params (not FastAPI-bound the way the
    GET pages' own `filters: dict = Depends(job_filter_params)` is) since
    this is a POST route - there's no query-param dependency to inject
    filters through here, only whatever a form's own action= happened to
    carry along."""
    job = _get_job_or_404(session, job_id)
    template_name, context_fn = _RETURN_TARGETS.get(return_to, _RETURN_TARGETS["/admin/dashboard"])
    filters = job_filters_from_query_params(request.query_params)
    try:
        action_fn(session, job, *args)
    except JobActionError as e:
        return templates.TemplateResponse(request, template_name, context_fn(session, admin, str(e), filters))
    still_has_rows = bool(context_fn(session, admin, None, filters)["rows"])
    return _filtered_redirect(return_to, request, still_has_rows)


@router.post("/jobs/{job_id}/approve")
def approve_job(
    request: Request,
    job_id: int,
    return_to: str = Form("/admin/dashboard"),
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    return _perform_action(request, session, admin, job_id, approve, admin, return_to=return_to)


@router.post("/jobs/{job_id}/reject")
def reject_job(
    request: Request,
    job_id: int,
    note: str = Form(...),
    return_to: str = Form("/admin/dashboard"),
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    return _perform_action(request, session, admin, job_id, reject, admin, note, return_to=return_to)


@router.post("/jobs/{job_id}/release")
def release_job(
    request: Request,
    job_id: int,
    return_to: str = Form("/admin/dashboard"),
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    return _perform_action(request, session, admin, job_id, release, admin, return_to=return_to)


@router.post("/jobs/{job_id}/mark_done")
def mark_done_job(
    request: Request,
    job_id: int,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    return _perform_action(request, session, admin, job_id, mark_finished, admin, True)


@router.post("/jobs/{job_id}/mark_failed")
def mark_failed_job(
    request: Request,
    job_id: int,
    reason: str = Form(...),
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    return _perform_action(request, session, admin, job_id, mark_finished, admin, False, reason)


@router.post("/jobs/{job_id}/cancel")
def cancel_print_job(
    request: Request,
    job_id: int,
    reason: str = Form(...),
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """Stops the print on the printer and records the job as failed -
    see jobs.cancel_printing_job."""
    return _perform_action(request, session, admin, job_id, cancel_printing_job, admin, reason)


@router.post("/printer/cancel")
def cancel_still_running(
    request: Request,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """The "still printing" banner's Stop button - see
    jobs.cancel_still_running_print."""
    try:
        cancel_still_running_print(session, admin)
    except JobActionError as e:
        return templates.TemplateResponse(request, "admin_dashboard.html", _dashboard_context(session, admin, str(e)))
    return RedirectResponse("/admin/dashboard", status_code=303)


def _old_jobs_context(session: Session, admin: Admin, action_error: str | None = None, filters: dict | None = None):
    filters = filters or {}
    threshold_days = get_settings(session).old_job_threshold_days
    rows = []
    for job in active_jobs(session, **filters):
        if not is_old_job(job, threshold_days):
            continue
        user = session.get(User, job.user_id)
        estimate_s = corrected_duration_estimate_s(session, job)
        wait_s = queue_wait_seconds(job)
        rows.append(
            {
                "job": job,
                "user_name": user.name if user else "?",
                "duration_estimate_s": estimate_s,
                "duration_display": format_duration(estimate_s) if estimate_s else None,
                "queue_wait_display": format_duration(wait_s) if wait_s is not None else None,
            }
        )
    return {
        "admin": admin,
        "rows": rows,
        "threshold_days": threshold_days,
        "action_error": action_error,
        # Filter form state - see _dashboard_context above (identical
        # reasoning: same status universe, same "Queued" date meaning -
        # this page is just the old-backlog slice of that exact query).
        "filter_action": "/admin/jobs/old",
        "filter_colors": distinct_job_colors(session),
        "filter_statuses": _QUEUE_STATUS_VALUES,
        "filter_date_label": "Queued",
        "filter_show_user": True,
        **{f"filter_{k}": v for k, v in filters.items()},
    }


@router.get("/jobs/old")
def old_jobs_page(
    request: Request,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
    filters: dict = Depends(job_filter_params),
):
    """Queued/approved jobs that have been waiting at least
    Settings.old_job_threshold_days - split entirely out of the normal
    /admin/dashboard queue (see jobs.is_old_job / _dashboard_context
    above), not just flagged alongside everything else there."""
    return templates.TemplateResponse(
        request, "admin_old_jobs.html", _old_jobs_context(session, admin, filters=filters)
    )


@router.post("/jobs/{job_id}/delete")
def delete_job_route(
    request: Request,
    job_id: int,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """Genuinely deletes a stale job - see jobs.delete_old_job for why
    this is a real, unrecoverable delete rather than another terminal
    status like reject(). Only reachable from the old-jobs page, and
    only meaningful for a job still queued/approved there - not a
    general "delete any job" action."""
    job = _get_job_or_404(session, job_id)
    filters = job_filters_from_query_params(request.query_params)
    try:
        delete_old_job(session, job, admin)
    except JobActionError as e:
        return templates.TemplateResponse(
            request, "admin_old_jobs.html", _old_jobs_context(session, admin, str(e), filters)
        )
    still_has_rows = bool(_old_jobs_context(session, admin, filters=filters)["rows"])
    return _filtered_redirect("/admin/jobs/old", request, still_has_rows)


@router.post("/jobs/{job_id}/requeue")
def requeue_job_route(
    request: Request,
    job_id: int,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """Resets a stale job's queued_at to now instead of deleting or
    rejecting it - see jobs.requeue_job. Only reachable from the
    old-jobs page (always redirects back there, no return_to needed -
    unlike approve/reject/release, there's nowhere else this button
    exists), and by definition the job won't show up there any more
    once its wait clock has been reset."""
    job = _get_job_or_404(session, job_id)
    filters = job_filters_from_query_params(request.query_params)
    try:
        requeue_job(session, job, admin)
    except JobActionError as e:
        return templates.TemplateResponse(
            request, "admin_old_jobs.html", _old_jobs_context(session, admin, str(e), filters)
        )
    still_has_rows = bool(_old_jobs_context(session, admin, filters=filters)["rows"])
    return _filtered_redirect("/admin/jobs/old", request, still_has_rows)


@router.post("/jobs/old/delete_all")
def delete_all_old_jobs_route(
    request: Request,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """Clears the old-jobs backlog *currently shown* in one click - see
    jobs.delete_all_old_jobs. Scoped to whatever filter is active (same
    as the confirm() text on admin_old_jobs.html's own button already
    says - "shown here," not "every old job that exists") so this can't
    reach past a filter and delete something the admin can't currently
    see. No JobActionError case to handle here unlike the single-job
    route above: every job this touches was just re-selected by
    is_old_job() itself, so there's nothing left that could fail
    _require_status's check inside delete_old_job()."""
    threshold_days = get_settings(session).old_job_threshold_days
    filters = job_filters_from_query_params(request.query_params)
    delete_all_old_jobs(session, admin, threshold_days, **filters)
    # Almost always empty at this point - "delete all" just removed every
    # old job the active filter could possibly match - but re-checked for
    # real (see _filtered_redirect) rather than assumed, in case something
    # new started matching in the moment between the query above and now.
    still_has_rows = bool(_old_jobs_context(session, admin, filters=filters)["rows"])
    return _filtered_redirect("/admin/jobs/old", request, still_has_rows)


# ---- user account management ----
# Scoped to users only for now, not other admins - see README.md's To do
# list ("Accounts") for why admin-managing-admins is a separate item: it
# raises its own safety question (what stops the last admin account from
# being disabled/deleted, including by itself) that deserves its own
# design pass rather than reusing this code as-is.


def _users_context(
    session: Session,
    admin: Admin,
    action_error: str | None = None,
    flash_notice: str | None = None,
    filters: dict | None = None,
):
    filters = filters or {}
    users = session.exec(select(User).order_by(User.name)).all()
    users = apply_user_filters(users, **filters)
    return {
        "admin": admin,
        "users": users,
        "action_error": action_error,
        "flash_notice": flash_notice,
        # Filter form state - see templates/_user_filters.html.
        "filter_action": "/admin/users",
        **{f"filter_{k}": v for k, v in filters.items()},
    }


@router.get("/users")
def users_page(
    request: Request,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
    filters: dict = Depends(user_filter_params),
):
    # Popped, not just read - see reset_user_pin below: the new PIN is
    # shown here exactly once, right after the redirect that follows
    # resetting it, same flash-via-session pattern as user.py's
    # flash_error. A page refresh must not keep re-showing a secret that
    # was already relayed.
    flash_notice = request.session.pop("flash_notice", None)
    return templates.TemplateResponse(
        request, "admin_users.html", _users_context(session, admin, flash_notice=flash_notice, filters=filters)
    )


def _get_user_or_404(session: Session, user_id: int) -> User:
    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="No such user")
    return user


def _user_filters_from_request(request: Request) -> dict:
    """Same idea as jobs.py's job_filters_from_query_params - reads
    user_filter_params' own fields straight from request.query_params for
    a POST route with no dependency injection of its own."""
    return user_filter_params(**{k: request.query_params.get(k) for k in ("q", "status", "date_from", "date_to")})


def _users_still_match(session: Session, filters: dict) -> bool:
    """Whether the given filter would still show at least one user right
    now - see _filtered_redirect. A real, fresh count each time (not the
    pre-action count minus one): disabling/enabling a user, in
    particular, can itself change whether *that exact user* still matches
    a `status=active`/`status=disabled` filter, not just remove them from
    the list some other way."""
    return bool(apply_user_filters(session.exec(select(User)).all(), **filters))


@router.post("/users/{user_id}/disable")
def disable_user(
    request: Request,
    user_id: int,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    user = _get_user_or_404(session, user_id)
    filters = _user_filters_from_request(request)
    user.disabled = True
    session.add(user)
    log_event(session, None, _admin_actor(admin), "user_disabled", detail=user.name)
    session.commit()
    return _filtered_redirect("/admin/users", request, _users_still_match(session, filters))


@router.post("/users/{user_id}/enable")
def enable_user(
    request: Request,
    user_id: int,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    user = _get_user_or_404(session, user_id)
    filters = _user_filters_from_request(request)
    user.disabled = False
    session.add(user)
    log_event(session, None, _admin_actor(admin), "user_enabled", detail=user.name)
    session.commit()
    return _filtered_redirect("/admin/users", request, _users_still_match(session, filters))


@router.post("/users/{user_id}/reset_pin")
def reset_user_pin(
    request: Request,
    user_id: int,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """The only recovery path for a forgotten PIN - there's no email to
    send a reset link to, and no security question, so an admin sets a
    new one directly and relays it in person. Generates it rather than
    taking one from a form: nothing for the admin to type or get wrong,
    and it's shown back exactly once (see users_page's flash_notice) for
    them to pass along right away. Never logged in plaintext - the
    activity log records that a reset happened and who did it, same as
    disable/enable/delete, not the credential itself."""
    user = _get_user_or_404(session, user_id)
    filters = _user_filters_from_request(request)
    new_pin = generate_pin()
    user.pin_hash = hash_secret(new_pin)
    session.add(user)
    log_event(session, None, _admin_actor(admin), "pin_reset", detail=user.name)
    session.commit()
    request.session["flash_notice"] = f"New PIN for {user.name}: {new_pin} - give it to them now, it won't be shown again."
    return _filtered_redirect("/admin/users", request, _users_still_match(session, filters))


@router.post("/users/{user_id}/delete")
def delete_user(
    request: Request,
    user_id: int,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    user = _get_user_or_404(session, user_id)
    filters = _user_filters_from_request(request)
    if user_has_active_jobs(session, user.id):
        error = f"Can't delete {user.name} - they still have a job in the queue or printing. Resolve it first."
        return templates.TemplateResponse(
            request, "admin_users.html", _users_context(session, admin, error, filters=filters)
        )
    log_event(session, None, _admin_actor(admin), "user_deleted", detail=user.name)
    session.delete(user)
    session.commit()
    return _filtered_redirect("/admin/users", request, _users_still_match(session, filters))


@router.post("/users/delete_all")
def delete_all_users(
    request: Request,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """Deletes every user *currently shown* - scoped to whatever filter
    is active (see admin_users.html's own "shown here" confirm() text
    and jobs.delete_all_old_jobs' identical reasoning) so this can't
    reach past a filter and delete someone the admin can't currently
    see."""
    filters = _user_filters_from_request(request)
    users = apply_user_filters(session.exec(select(User)).all(), **filters)
    blocked = [u.name for u in users if user_has_active_jobs(session, u.id)]
    if blocked:
        error = (
            "Didn't delete anyone - these users still have a job in the queue or "
            f"printing: {', '.join(blocked)}. Resolve those first."
        )
        return templates.TemplateResponse(
            request, "admin_users.html", _users_context(session, admin, error, filters=filters)
        )
    for user in users:
        log_event(session, None, _admin_actor(admin), "user_deleted", detail=user.name)
        session.delete(user)
    session.commit()
    # Almost always empty at this point - see delete_all_old_jobs_route's
    # identical reasoning - but re-checked for real rather than assumed.
    return _filtered_redirect("/admin/users", request, _users_still_match(session, filters))


# ---- admin account management ----
# Per the user, directly: any already-signed-in admin can create another
# admin from here - no separate "invite" step, no approval from a second
# admin, nothing beyond being signed in at all. Deliberately NOT open
# self-signup the way user registration is (routers/user.py's signup) -
# reaching this page at all already requires require_admin below, so this
# only ever grows the admin group from *inside* it, never from outside.
# No disable/reset-password for another admin here (unlike the Users page
# above) - not asked for; every admin today has identical, full
# permissions with no scoping between them yet (see README.md's To do
# list - "decided later," per the user), so there's nothing yet for a
# lesser role to even mean.


def _get_admin_or_404(session: Session, admin_id: int) -> Admin:
    admin = session.get(Admin, admin_id)
    if admin is None:
        raise HTTPException(status_code=404, detail="No such admin")
    return admin


def _admins_context(
    session: Session,
    admin: Admin,
    error: str | None = None,
    username: str = "",
    flash_notice: str | None = None,
):
    admins = session.exec(select(Admin).order_by(Admin.username)).all()
    return {
        "admin": admin,
        "admins": admins,
        "action_error": error,
        # Re-shown on a failed create so a typo in the username doesn't
        # also cost re-typing it - never the password, same as
        # user_signup.html never re-shows a submitted PIN on its own
        # error path.
        "username": username,
        "flash_notice": flash_notice,
    }


@router.get("/admins")
def admins_page(
    request: Request,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    # Popped, not just read - same one-time-reveal pattern as
    # users_page's own flash_notice (reset_admin_password below sets
    # this the same way reset_user_pin does) - a page refresh must not
    # keep re-showing a credential that's already been relayed.
    flash_notice = request.session.pop("flash_notice", None)
    return templates.TemplateResponse(
        request, "admin_admins.html", _admins_context(session, admin, flash_notice=flash_notice)
    )


@router.post("/admins/add")
def add_admin(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    confirm_password: str = Form(...),
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """Same validation create_admin.py itself applies (non-empty, not
    already taken, both password fields typed the same, at least 8
    characters) - kept independent of that script rather than shared,
    same as routers/user.py's own signup() doesn't share user_by_name's
    validation with anything either; this is a small, one-off check with
    nowhere else it needs to live. The admin this creates is a normal,
    deletable one (Admin.unremovable defaults to False) - only
    create_admin.py's own CLI path ever sets that."""
    username = username.strip()
    error = None
    if not username:
        error = "Username can't be empty."
    elif admin_by_username(session, username):
        error = f"An admin named '{username}' already exists."
    elif password != confirm_password:
        error = "Passwords didn't match."
    elif len(password) < 8:
        error = "Use at least 8 characters."

    if error:
        return templates.TemplateResponse(
            request, "admin_admins.html", _admins_context(session, admin, error, username)
        )

    new_admin = Admin(username=username, password_hash=hash_secret(password))
    session.add(new_admin)
    log_event(session, None, _admin_actor(admin), "admin_created", detail=username)
    session.commit()
    return RedirectResponse("/admin/admins", status_code=303)


@router.post("/admins/{admin_id}/delete")
def delete_admin(
    request: Request,
    admin_id: int,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """Refuses two cases, checked before anything else: deleting an
    Admin.unremovable account at all (see that field's own docstring -
    every admin created via create_admin.py, permanently, by design), and
    an admin deleting their own currently-signed-in account (not
    permission-related - that account might not even be unremovable -
    purely because it would immediately invalidate the session this very
    request is running under, a confusing state to leave anyone in;
    another admin can always delete it instead).

    Before the row itself is actually deleted, rewrites every Job this
    admin ever reviewed (Job.reviewed_by_admin_id) so that history
    doesn't go silently orphaned - see Job.reviewed_by_name's own
    docstring. Per the user: "replaced with admin's name as a string
    with deleted in parentheses.\""""
    target = _get_admin_or_404(session, admin_id)
    if target.unremovable:
        error = f"'{target.username}' was created via create_admin.py and can't be deleted."
        return templates.TemplateResponse(request, "admin_admins.html", _admins_context(session, admin, error))
    if target.id == admin.id:
        error = "Can't delete your own account while signed in as it - have another admin do it instead."
        return templates.TemplateResponse(request, "admin_admins.html", _admins_context(session, admin, error))

    reviewed_jobs = session.exec(select(Job).where(Job.reviewed_by_admin_id == target.id)).all()
    for job in reviewed_jobs:
        job.reviewed_by_name = f"{target.username} (deleted)"
        job.reviewed_by_admin_id = None
        session.add(job)

    log_event(session, None, _admin_actor(admin), "admin_deleted", detail=target.username)
    session.delete(target)
    session.commit()
    return RedirectResponse("/admin/admins", status_code=303)


@router.post("/admins/{admin_id}/disable")
def disable_admin(
    request: Request,
    admin_id: int,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """Refuses the same two cases delete_admin does, for the same two
    reasons - an Admin.unremovable target (disabling one is a
    functionally-identical way around the whole reason unremovable
    exists: it doesn't delete the account, but it locks it out just as
    completely - see models.Admin.disabled's own docstring), and your own
    currently-signed-in account (this would log out the very session
    running the request - see auth.get_current_admin)."""
    target = _get_admin_or_404(session, admin_id)
    if target.unremovable:
        error = f"'{target.username}' was created via create_admin.py and can't be disabled."
        return templates.TemplateResponse(request, "admin_admins.html", _admins_context(session, admin, error))
    if target.id == admin.id:
        error = "Can't disable your own account while signed in as it."
        return templates.TemplateResponse(request, "admin_admins.html", _admins_context(session, admin, error))

    target.disabled = True
    session.add(target)
    log_event(session, None, _admin_actor(admin), "admin_disabled", detail=target.username)
    session.commit()
    return RedirectResponse("/admin/admins", status_code=303)


@router.post("/admins/{admin_id}/enable")
def enable_admin(
    request: Request,
    admin_id: int,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """No unremovable/self checks needed here, unlike disable/delete above -
    re-enabling can't lock anyone out of anything, so there's nothing to
    guard against."""
    target = _get_admin_or_404(session, admin_id)
    target.disabled = False
    session.add(target)
    log_event(session, None, _admin_actor(admin), "admin_enabled", detail=target.username)
    session.commit()
    return RedirectResponse("/admin/admins", status_code=303)


@router.post("/admins/{admin_id}/reset_password")
def reset_admin_password(
    request: Request,
    admin_id: int,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """Same unremovable protection as disable/delete above (resetting an
    unremovable admin's password out from under them, without their
    consent, is just as much a way to lock them out as either of those)
    - no self-check needed though, unlike those two: an admin resetting
    their *own* password this way doesn't lock out the current session
    (it doesn't touch request.session at all), and admin_admins.html
    points that case at the dedicated self-service change-password form
    on /admin/settings instead (see update_admin_password below), which
    - unlike this route - requires the current password rather than
    generating a random replacement.

    Generates a random password rather than taking one from a form, same
    as reset_user_pin does for a user's PIN and for the same reasons:
    nothing for the acting admin to type or get wrong, and it's shown
    back exactly once for them to relay in person - never logged in
    plaintext, same as a user's reset PIN."""
    target = _get_admin_or_404(session, admin_id)
    if target.unremovable:
        error = f"'{target.username}' was created via create_admin.py - only they can change their own password."
        return templates.TemplateResponse(request, "admin_admins.html", _admins_context(session, admin, error))

    new_password = generate_password()
    target.password_hash = hash_secret(new_password)
    session.add(target)
    log_event(session, None, _admin_actor(admin), "admin_password_reset", detail=target.username)
    session.commit()
    request.session["flash_notice"] = (
        f"New password for {target.username}: {new_password} - give it to them now, it won't be shown again."
    )
    return RedirectResponse("/admin/admins", status_code=303)


# ---- settings ----
# A single-row table (models.Settings) rather than a generic key/value
# store - see that model's docstring for why. Currently just the one
# knob: how long a sliced-but-never-submitted draft sits before
# cleanup_drafts.py expires it (run from cron, same pattern as backup.py -
# see app/README.md).


def get_settings(session: Session) -> Settings:
    settings = session.get(Settings, 1)
    if settings is None:
        # First run: no row yet - create the default rather than making
        # every caller (this page, cleanup_drafts.py) handle a None case.
        settings = Settings(id=1)
        session.add(settings)
        session.commit()
        session.refresh(settings)
    return settings


def _admin_settings_context(
    request: Request, session: Session, admin: Admin, error: str | None = None, saved: bool = False
):
    # See routers/user.py's _user_settings_context for why this is
    # effective_theme(), not a plain `admin.theme or DEFAULT_THEME`.
    selected_theme = effective_theme(admin.theme, request)
    return {
        "admin": admin,
        "settings": get_settings(session),
        # See routers/user.py's _user_settings_context for why this is
        # theme_choices(), not the raw THEMES dict.
        "themes": theme_choices(request, selected_theme),
        "modes": MODES,
        "selected_theme": selected_theme,
        "selected_mode": admin.theme_mode or DEFAULT_MODE,
        # Sorted once per render, not cached - this list only matters
        # while the settings page itself is open, nowhere near often
        # enough to be worth a module-level cache the way
        # templates_env's actual display timezone is.
        "timezones": sorted(zoneinfo.available_timezones()),
        "error": error,
        "saved": saved,
    }


@router.get("/help")
def help_page(
    request: Request,
    admin: Admin = Depends(require_admin),
):
    """Admin-only help/how-to, kept as its own route rather than folded
    into the shared, no-login-required /help page (routers/help.py) -
    see that module's docstring for the real incident that made "one
    page, session-detected role" the wrong shape here: require_admin
    means this can never render for anyone who isn't *currently* a
    valid, signed-in admin, the same single-role contract every other
    admin-only page already relies on - no guessing which of two
    possibly-simultaneous session identities in the same browser this
    request "really" is."""
    return templates.TemplateResponse(request, "admin_help.html", {"admin": admin})


@router.get("/settings")
def settings_page(
    request: Request,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    return templates.TemplateResponse(request, "admin_settings.html", _admin_settings_context(request, session, admin))


@router.post("/settings")
def update_settings(
    request: Request,
    draft_expiry_days: int = Form(...),
    display_timezone: str = Form(...),
    old_job_threshold_days: int = Form(...),
    printer_host: str = Form(...),
    printer_port: int = Form(...),
    print_time_good_hours: float = Form(...),
    print_time_ask_hours: float = Form(...),
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    printer_host = printer_host.strip()
    error = None
    if draft_expiry_days < 1:
        error = "Draft expiry must be at least 1 day."
    elif not is_valid_timezone(display_timezone):
        error = "Not a real timezone choice."
    elif old_job_threshold_days < 1:
        error = "Old-job threshold must be at least 1 day."
    elif not printer_host:
        error = "Printer IP address can't be blank."
    elif not (1 <= printer_port <= 65535):
        error = "Printer port must be between 1 and 65535."
    elif not (0 < print_time_good_hours < print_time_ask_hours <= 48):
        error = "Print-time colours: the green limit must be above 0 and below the yellow limit, and yellow at most 48 hours."
    else:
        settings = get_settings(session)
        settings.draft_expiry_days = draft_expiry_days
        settings.display_timezone = display_timezone
        settings.old_job_threshold_days = old_job_threshold_days
        settings.printer_host = printer_host
        settings.printer_port = printer_port
        settings.print_time_good_hours = print_time_good_hours
        settings.print_time_ask_hours = print_time_ask_hours
        session.add(settings)
        session.commit()
        # Takes effect immediately, for every viewer, not just after a
        # restart - see templates_env.set_display_timezone for why this
        # in-process cache exists at all rather than a DB read per
        # timestamp shown.
        set_display_timezone(display_timezone)
        set_print_time_thresholds(print_time_good_hours, print_time_ask_hours)
    return templates.TemplateResponse(
        request, "admin_settings.html", _admin_settings_context(request, session, admin, error, error is None)
    )


@router.post("/settings/theme")
def update_admin_theme(
    request: Request,
    theme: str = Form(...),
    mode: str = Form(...),
    # False, not Form(...) - an unchecked checkbox sends no field at
    # all, same reasoning as routers/user.py's own update_settings.
    remember_me: bool = Form(False),
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """Separate from update_settings above on purpose - this is the
    signed-in admin's own personal preference (models.Admin.theme/
    theme_mode/remember_me), not part of the shared, site-wide Settings
    row every admin edits together, so it gets its own form/endpoint
    rather than being bundled into the same submit."""
    error = None
    if not is_valid_theme(theme):
        error = "Not a real theme choice."
    elif not is_theme_selectable(theme, request, admin.theme):
        error = "That theme isn't available right now."
    elif not is_valid_mode(mode):
        error = "Not a real mode choice."
    else:
        admin.theme = theme
        admin.theme_mode = mode
        admin.remember_me = remember_me
        session.add(admin)
        session.commit()
    response = templates.TemplateResponse(
        request, "admin_settings.html", _admin_settings_context(request, session, admin, error, error is None)
    )
    if error is None:
        # Takes effect on this device right now, not just "next login" -
        # see auth.apply_remembered_name's own docstring for why both
        # places matter.
        apply_remembered_name(response, REMEMBERED_NAME_COOKIE, admin.remember_me, admin.username)
    return response


@router.post("/settings/change_password")
def update_admin_password(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """Self-service - per the user: "all users (admins included) should
    be able to reset their own password." The only place an admin
    changes their *own* password without another admin's involvement at
    all - contrast reset_admin_password above, which is a *different*,
    already-signed-in admin doing it for them (generates a random
    replacement, needs no current password at all, since that other
    admin's own session is already the trust boundary). This route is
    reachable by anyone with an open, unattended session on this
    account, not just its real owner in person - requiring the current
    password first is the actual thing standing between that and a
    silent takeover, which reset_admin_password doesn't need since it's
    gated behind a *different* account's session instead. Works
    regardless of Admin.unremovable - that flag only ever restricts what
    *other* admins can do to this account, never what it can do to
    itself."""
    error = None
    if not verify_secret(current_password, admin.password_hash):
        error = "Current password didn't match."
    elif new_password != confirm_password:
        error = "New passwords didn't match."
    elif len(new_password) < 8:
        error = "Use at least 8 characters."
    else:
        admin.password_hash = hash_secret(new_password)
        session.add(admin)
        # No detail beyond who did it - same reasoning reset_user_pin/
        # reset_admin_password already follow: the activity log records
        # that a change happened, never the credential itself, old or new.
        log_event(session, None, _admin_actor(admin), "password_changed")
        session.commit()
    return templates.TemplateResponse(
        request, "admin_settings.html", _admin_settings_context(request, session, admin, error, error is None)
    )


# ---- finished jobs + audit log ----
# Two distinct views (see README.md's To do list, "Audit log" and
# "Job review & feedback" sections, for why they're kept separate rather
# than combined into one): browsing past jobs (this app's data/archive/
# contents, in effect) vs. one job's own full history of what happened to
# it and when. Built together after a real report - a rejection had
# actually recorded correctly (confirmed directly in the database) but an
# admin had no page anywhere to go see that, so it read as if nothing had
# happened at all.


@router.get("/jobs/finished")
def finished_jobs_page(
    request: Request,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
    filters: dict = Depends(job_filter_params),
):
    return _finished_jobs_response(request, session, admin, filters)


@router.post("/jobs/{job_id}/send-back")
def send_back_job(
    request: Request,
    job_id: int,
    background_tasks: BackgroundTasks,
    note: str = Form("", max_length=500),
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """Puts a copy of a finished job in its submitter's own list as a
    draft (see jobs.send_job_back), and slices it, the same as the
    submitter's own restore does. The original stays here, so whatever
    filter was on still has its rows."""
    job = _get_job_or_404(session, job_id)
    try:
        new_job = send_job_back(session, job, admin, note)
    except JobActionError as e:
        filters = job_filters_from_query_params(request.query_params)
        return _finished_jobs_response(request, session, admin, filters, str(e))
    background_tasks.add_task(
        slice_and_update,
        new_job.id,
        Path(new_job.stl_path),
        new_job.supports_enabled,
        new_job.support_style,
        scale_factor=new_job.scale_factor,
        rotate_x=new_job.rotate_x,
        rotate_y=new_job.rotate_y,
        rotate_z=new_job.rotate_z,
    )
    return _filtered_redirect("/admin/jobs/finished", request, True)


@router.post("/jobs/{job_id}/reprint")
def reprint_finished_job(
    request: Request,
    job_id: int,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """Queues another copy of a done job for its original submitter,
    exactly as it was sliced - see jobs.reprint_job. Goes to the queue
    afterwards, where the new job is waiting to be approved."""
    job = _get_job_or_404(session, job_id)
    try:
        user = session.get(User, job.user_id)
        if user is None:
            raise JobActionError("The user who submitted this job no longer exists.")
        reprint_job(session, job, user, admin=admin)
    except JobActionError as e:
        filters = job_filters_from_query_params(request.query_params)
        return _finished_jobs_response(request, session, admin, filters, str(e))
    return RedirectResponse("/admin/dashboard", status_code=303)


def _finished_jobs_response(
    request: Request, session: Session, admin: Admin, filters: dict, action_error: str | None = None
):
    rows = []
    for job in finished_jobs(session, **filters):
        user = session.get(User, job.user_id)
        rows.append(
            {
                "job": job,
                "user_name": user.name if user else "?",
                "current_copy": restored_copy_in_progress(session, job),
                "can_reprint": user is not None and job.status == JobStatus.done and bool(job.makerbot_path),
                "can_send_back": user is not None and not user.disabled and bool(job.stl_path),
            }
        )
    return templates.TemplateResponse(
        request,
        "admin_finished_jobs.html",
        {
            "admin": admin,
            "rows": rows,
            "action_error": action_error,
            # Filter form state - see templates/_job_filters.html.
            # Scoped to TERMINAL_STATUSES only - nothing else can appear
            # in this view's own query at all.
            "filter_action": "/admin/jobs/finished",
            "filter_colors": distinct_job_colors(session),
            "filter_statuses": _TERMINAL_STATUS_VALUES,
            "filter_date_label": "Finished",
            "filter_show_user": True,
            **{f"filter_{k}": v for k, v in filters.items()},
        },
    )


@router.get("/jobs/{job_id}/log")
def job_log_page(
    request: Request,
    job_id: int,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    job = _get_job_or_404(session, job_id)
    user = session.get(User, job.user_id)
    return templates.TemplateResponse(
        request,
        "admin_job_log.html",
        {
            "admin": admin,
            "job": job,
            "user_name": user.name if user else "?",
            "events": job_events(session, job_id),
        },
    )


# Global activity log - every event across every job, one table, most
# recent first, so an admin can see what's been happening at a glance
# without opening one job at a time. Per the user: this is the actual
# "admin log view," distinct from (and more central than) the per-job
# log above, which stays as a way to focus on one job's own history.
ACTIVITY_LOG_LIMIT = 500


@router.get("/log")
def activity_log_page(
    request: Request,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
    filters: dict = Depends(event_filter_params),
):
    rows = [
        {"event": event, "filename": filename, "photo_path": photo_path}
        for event, filename, photo_path in all_events(session, limit=ACTIVITY_LOG_LIMIT, **filters)
    ]
    return templates.TemplateResponse(
        request,
        "admin_log.html",
        {
            "admin": admin,
            "rows": rows,
            "limit": ACTIVITY_LOG_LIMIT,
            # Filter form state - see templates/_log_filters.html.
            # filter_action (this page's own GET target, "/admin/log")
            # and filter_action_value (the JobEvent.action filter's
            # *current value*) are named apart deliberately - both
            # otherwise being called "filter_action" collided the moment
            # this was written the same way _job_filters.html's context
            # is (spreading filters.items() straight into filter_<key>),
            # since event_filter_params' own field is itself named
            # "action" - silently overwriting the form's real target
            # with whatever the action filter happened to be.
            "filter_action": "/admin/log",
            "filter_actions": distinct_event_actions(session),
            "filter_q": filters["q"],
            "filter_actor": filters["actor"],
            "filter_action_value": filters["action"],
            "filter_date_from": filters["date_from"],
            "filter_date_to": filters["date_to"],
        },
    )


@router.get("/support-bundle")
def download_support_bundle(
    background_tasks: BackgroundTasks,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """On-demand diagnostic bundle for offline bugfixing with zero
    internet access - see support_bundle.py's own docstring for exactly
    what's in it and why. Written to a temp file (support_bundle.build_
    support_bundle already needs one internally for the safe DB copy, so
    this just reuses the same shape) and deleted via a BackgroundTask
    once the response has actually gone out - not before, or the
    download would be truncated."""
    bundle_path = build_support_bundle(session)
    background_tasks.add_task(bundle_path.unlink, missing_ok=True)
    filename = f"queue3d-support-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}.tar.gz"
    return FileResponse(bundle_path, media_type="application/gzip", filename=filename)


@router.get("/support-bundle/codes")
def support_bundle_codes(
    request: Request,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """Which person each code in a support bundle stands for (see
    pseudonyms.py) - only on the Pi, which is the point: the bundle
    leaves the site, this lookup doesn't. Covers current accounts and
    names that only appear in the activity log now (deleted accounts)."""
    scrubber = Scrubber(session)
    rows = sorted(
        ({"kind": kind, "name": name, "code": code} for (kind, name), code in scrubber.people.items()),
        key=lambda row: (row["kind"], row["name"].lower()),
    )
    return templates.TemplateResponse(request, "admin_bundle_codes.html", {"admin": admin, "rows": rows})


# ---- feedback ----
# See models.Feedback/feedback.py - a free-text support/bug-report
# channel, submitted by either account type, folded into
# download_support_bundle above. This admin side additionally shows every
# submitted report (not just this admin's own), unlike routers/user.py's
# own /feedback (a user's own history only) - the same "admin sees
# everyone's, a user sees only their own" split every other listing in
# this app already follows.


def _admin_feedback_context(
    session: Session,
    admin: Admin,
    error: str | None = None,
    saved: bool = False,
    description: str = "",
) -> dict:
    # Every user's jobs, not just this admin's own (admins don't submit
    # jobs) - capped at 100, most recent first, same convenience-not-
    # completeness reasoning as the user-side dropdown. Owner names
    # joined in separately (Job has no ORM relationship to User in this
    # app, by design - see models.Job's own snapshot-not-relation
    # precedent, e.g. reviewed_by_name) rather than looked up per-row.
    rows = session.exec(
        select(Job, User.name)
        .join(User, Job.user_id == User.id)
        .order_by(Job.created_at.desc())
        .limit(100)
    ).all()
    jobs = [job for job, _owner_name in rows]
    job_owners = {job.id: owner_name for job, owner_name in rows}
    return {
        "admin": admin,
        "jobs": jobs,
        "job_owners": job_owners,
        "feedback_list": list_feedback(session),
        "error": error,
        "saved": saved,
        # See routers/user.py's _feedback_context for why this is passed
        # explicitly rather than read back via request.form in the
        # template.
        "description": description,
    }


@router.get("/feedback")
def admin_feedback_page(
    request: Request,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    return templates.TemplateResponse(
        request, "admin_feedback.html", _admin_feedback_context(session, admin)
    )


@router.post("/feedback")
def admin_submit_feedback(
    request: Request,
    description: str = Form(...),
    job_id: str = Form(""),
    occurred_at: str = Form(""),
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    description = description.strip()
    error = None
    job = None
    if not description:
        error = "Describe what you were doing and what went wrong before submitting."
    elif occurred_at_is_future(occurred_at):
        error = FUTURE_OCCURRED_AT_ERROR
    elif job_id:
        job = session.get(Job, int(job_id))
        if job is None:
            error = "That job no longer exists."
    if error is None:
        create_feedback(
            session,
            actor=_admin_actor(admin),
            description=description,
            job=job,
            occurred_at_raw=occurred_at or None,
        )
    return templates.TemplateResponse(
        request,
        "admin_feedback.html",
        _admin_feedback_context(session, admin, error, error is None, description=description if error else ""),
    )


# ---- colors ----
# The admin-managed filament color list (see models.Color) - add/remove
# colors, set rolls/grams on hand, enable/disable which ones users can
# currently pick from. Deliberately no "still in use, can't delete" guard
# like users/admins get above - a job's color is a plain string snapshot,
# never a live reference to this table (see Color's own docstring), so
# deleting one here can never leave any job in a broken state.


def _colors_context(session: Session, admin: Admin, error: str | None = None):
    colors = session.exec(select(Color).order_by(Color.name)).all()
    return {"admin": admin, "colors": colors, "action_error": error}


def _parse_grams(raw: str) -> tuple[float | None, str | None]:
    """Shared by add/update below - grams_available is optional (a color
    can exist with only its roll count tracked), so this has to
    distinguish "left blank" (fine, means None/unknown) from "typed
    something that isn't a real non-negative number" (a real error, not
    silently coerced to None) - returns (value, error)."""
    raw = raw.strip()
    if not raw:
        return None, None
    try:
        grams = float(raw)
    except ValueError:
        return None, "Grams available must be a number."
    if grams < 0:
        return None, "Grams available can't be negative."
    return grams, None


@router.get("/colors")
def colors_page(
    request: Request,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    return templates.TemplateResponse(request, "admin_colors.html", _colors_context(session, admin))


@router.post("/colors/add")
def add_color(
    request: Request,
    name: str = Form(...),
    rolls_available: int = Form(0),
    grams_available: str = Form(""),
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    name = name.strip()
    grams, error = _parse_grams(grams_available)
    if not name:
        error = "Color name can't be empty."
    elif session.exec(select(Color).where(Color.name == name)).first() is not None:
        error = f'"{name}" already exists.'
    elif rolls_available < 0:
        error = "Rolls on hand can't be negative."
    if error:
        return templates.TemplateResponse(request, "admin_colors.html", _colors_context(session, admin, error))
    color = Color(name=name, rolls_available=rolls_available, grams_available=grams)
    session.add(color)
    log_event(session, None, _admin_actor(admin), "color_added", detail=name)
    session.commit()
    return RedirectResponse("/admin/colors", status_code=303)


def _get_color_or_404(session: Session, color_id: int) -> Color:
    color = session.get(Color, color_id)
    if color is None:
        raise HTTPException(status_code=404, detail="No such color")
    return color


@router.post("/colors/{color_id}/update")
def update_color(
    request: Request,
    color_id: int,
    enabled: bool = Form(False),
    rolls_available: int = Form(0),
    grams_available: str = Form(""),
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    color = _get_color_or_404(session, color_id)
    grams, error = _parse_grams(grams_available)
    if error is None and rolls_available < 0:
        error = "Rolls on hand can't be negative."
    if error:
        return templates.TemplateResponse(request, "admin_colors.html", _colors_context(session, admin, error))
    color.enabled = enabled
    color.rolls_available = rolls_available
    color.grams_available = grams
    session.add(color)
    log_event(
        session, None, _admin_actor(admin), "color_updated",
        detail=f"{color.name} (enabled={enabled}, rolls={rolls_available}, grams={grams})",
    )
    session.commit()
    return RedirectResponse("/admin/colors", status_code=303)


@router.post("/colors/{color_id}/delete")
def delete_color(
    request: Request,
    color_id: int,
    admin: Admin = Depends(require_admin),
    session: Session = Depends(get_session),
):
    color = _get_color_or_404(session, color_id)
    log_event(session, None, _admin_actor(admin), "color_deleted", detail=color.name)
    session.delete(color)
    session.commit()
    return RedirectResponse("/admin/colors", status_code=303)
