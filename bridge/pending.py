#!/usr/bin/env python3
"""pending.py — the batch's memory.

Why this exists: Parth answers questions whenever he has 5-10 minutes free, then walks
away for an hour. The original ask flow held a WebSocket open, took a lock, and blocked
on an in-memory queue with a 30-minute timeout — none of which survives an hour-long
gap, a bridge restart, or an extension reload. So the batch lives on disk instead, and
Telegram becomes a stateless view over these files. Nothing blocks; nothing times out.

  bridge/pending/<dedup_key>.json     (gitignored — job data + Parth's answers)

Status flow:
  awaiting   phase 1 wrote it; some questions may still need answers
  approved   Parth tapped ✅; phase 3 fills + submits it unattended
  held       filled but couldn't submit — needs Parth (out of the auto-flush pile)
  skipped    deferred (dashboard, or ✋ mid-question on Telegram) — kept visible with its
             answers, but out of flush + re-scrape until it's picked again
  (deleted)  submitted / rejected / (Telegram summary ✋) skipped — see below

Terminal states delete the file, because applied.json is the permanent record and a
pending file is only ever work-in-flight:
  submitted -> caller appends to applied.json (status "applied"), then delete()
  rejected  -> caller appends to applied.json (status "rejected"), then delete()
  skipped   -> delete() and write nothing, so tomorrow's queue serves it again

Writing the applied.json record is deliberately the CALLER's job, not ours: this module
stays pure file I/O so it can be tested without touching the real applied log.

`answer` is tri-state and the distinction matters:
  None  not yet resolved — still needs Parth
  ""    resolved as deliberately blank (he tapped "leave blank" on an optional)
  str   his answer
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core import paths  # noqa: E402

# These files hold typed answers and drafts, so they follow JOBCOPILOT_HOME when it is set
# rather than living beside the code. Unset, this is bridge/pending as before.
PENDING_DIR = paths.PENDING

AWAITING = "awaiting"
APPROVED = "approved"
# Approved, but phase 3 tried to submit it MAX_FLUSH_ATTEMPTS times without a
# confirmation (a swallowed submit, a verification gate, a form that needs Parth's
# hand). Held jobs drop out of the auto-flush pile so the idle-watcher stops re-firing
# them every 5 minutes forever; Parth finishes them with the panel or /retry re-queues.
HELD = "held"
# Deferred from the dashboard, or by ✋ on a question in Telegram: Parth doesn't want this
# one now, but wants it kept VISIBLE with whatever he has already answered (unlike the ✋ on
# the Telegram SUMMARY, which deletes the record so tomorrow's scrape re-serves it — fine
# there, because by then there is a full set of answers and nothing half-done to lose).
# A skipped record drops out of the auto-flush pile (that pile only pulls APPROVED) and is
# not re-served by the daily queue (handle_queue excludes every pending key). He un-skips
# it from the dashboard, or by picking it out of /jobs, when he's ready.
SKIPPED = "skipped"
# Still waiting on Parth EXPIRE_DAYS after the role was posted, so expire_stale() moved it
# out of the to-apply piles. The record and its answers stay; reopen() brings it back.
EXPIRED = "expired"
EXPIRE_DAYS = 7
# Parked while Parth waits on a referral. Like SKIPPED, it is out of the flush, /next and
# the collect queue. The timing lives in REFERRAL_WAIT_PATH, not here, because roles with
# no record yet (Discovered, By hand) can be parked too.
REFERRAL = "referral"
REFERRAL_DAYS = 2
REFERRAL_WAIT_PATH = paths.REFERRAL_WAIT


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _path(dedup_key: str, base: Path | str | None = None) -> Path:
    # dedup_key is scraper.dedup_key() -> 16 hex chars, so it's always a safe filename.
    return Path(base or PENDING_DIR) / f"{dedup_key}.json"


def save(rec: dict, base: Path | str | None = None) -> Path:
    """Write one pending record atomically. A half-written JSON here would strand a job
    with no way to notice, so write to a temp file in the same directory and rename —
    os.replace is atomic on Windows too."""
    d = Path(base or PENDING_DIR)
    d.mkdir(parents=True, exist_ok=True)
    rec["updated"] = _now()
    p = _path(rec["dedup_key"], d)
    fd, tmp = tempfile.mkstemp(dir=str(d), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(rec, fh, indent=2, ensure_ascii=False)
        os.replace(tmp, p)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return p


def load(dedup_key: str, base: Path | str | None = None) -> dict | None:
    p = _path(dedup_key, base)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        # A corrupt file shouldn't take the whole batch down — treat it as absent.
        return None


def all_jobs(status: str | None = None, base: Path | str | None = None) -> list[dict]:
    """Every pending record, oldest first. Oldest-first preserves the queue's
    freshest-first ordering: phase 1 writes them in the order triage served them."""
    d = Path(base or PENDING_DIR)
    if not d.exists():
        return []
    out = []
    for p in d.glob("*.json"):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if status is None or rec.get("status") == status:
            out.append(rec)
    return sorted(out, key=lambda r: r.get("created") or "")


def delete(dedup_key: str, base: Path | str | None = None) -> bool:
    p = _path(dedup_key, base)
    if not p.exists():
        return False
    p.unlink()
    return True


# Submitted records are moved here instead of being deleted, so the answers Parth gave
# survive the submit. all_jobs() globs "*.json" in the top dir only, so a subdir keeps
# them out of the active batch (and out of /status counts) without losing them.
ARCHIVE_SUBDIR = "submitted"


def archive(dedup_key: str, base: Path | str | None = None) -> bool:
    """Retire a submitted job's record but KEEP it: move the file into the submitted/
    subdir rather than deleting it. The full record — every answer given, the resume
    pick, the approved summary — stays on disk for later reuse and the future answer-bank
    sync. The active batch no longer sees it. Returns True if a record was moved."""
    src = _path(dedup_key, base)
    if not src.exists():
        return False
    dst_dir = Path(base or PENDING_DIR) / ARCHIVE_SUBDIR
    dst_dir.mkdir(parents=True, exist_ok=True)
    os.replace(src, dst_dir / f"{dedup_key}.json")  # atomic; overwrites any prior archive
    return True


def restore(dedup_key: str, base: Path | str | None = None) -> dict | None:
    """Move an archived record back into the active batch, awaiting review again.

    The inverse of archive(). Backs the dashboard's un-submit / un-block: without it, the
    role's answers stayed in submitted/ while the active batch had nothing, so the console
    showed no row at all until the next discovery run rediscovered the job from scratch.
    Returns the restored record, or None if there was nothing archived under that key."""
    src = Path(base or PENDING_DIR) / ARCHIVE_SUBDIR / f"{dedup_key}.json"
    if not src.exists():
        return None
    os.replace(src, _path(dedup_key, base))
    return reopen(dedup_key, base)


def load_archived(dedup_key: str, base: Path | str | None = None) -> dict | None:
    """Read back a submitted job's kept record (answers included), or None if absent."""
    p = Path(base or PENDING_DIR) / ARCHIVE_SUBDIR / f"{dedup_key}.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def archived_keys(base: Path | str | None = None) -> set[str]:
    """Every dedup_key with a kept record. Reads names only, so the dashboard can ask on each load."""
    return {p.stem for p in (Path(base or PENDING_DIR) / ARCHIVE_SUBDIR).glob("*.json")}


def put(job: dict, questions: list[dict], filled: list[dict],
        base: Path | str | None = None, warnings: list | None = None,
        ai_decisions: list | None = None, fields: list | None = None) -> dict | None:
    """Record what phase 1 found for one job. Returns the new record, or None if this
    job is already pending — never clobbers a record Parth has partly answered, which
    is what a re-run of phase 1 would otherwise do.

    warnings = required fields the DOM said were still empty after the phase-1 fill
    (beyond the questions themselves) — shown on the ✅ summary so Parth isn't
    approving blind. ats/ats_slug/ats_job_id ride along so phase 3 can rebuild a
    fillable URL for jobs whose queue URL points at a custom career domain.

    ai_decisions = what the optional AI fill + verify pass did on this form (see
    bridge/aipass.py), already applied to the page by phase 1. They are stored rather than
    recomputed because the whole point of that pass is ONE Claude call per job: phase 3
    re-opens the form hours later and replays these by field id, exactly as it replays
    Parth's own typed answers, instead of paying for a second opinion that could differ
    from the summary he approved."""
    key = job.get("dedup_key")
    if not key:
        raise ValueError("job needs a dedup_key")
    if load(key, base) is not None:
        return None
    rec = {
        "dedup_key": key,
        "company": job.get("company", ""),
        "title": job.get("title", ""),
        "location": job.get("location", ""),
        "url": job.get("url", ""),
        "ats": job.get("ats", ""),
        "ats_slug": job.get("ats_slug", ""),
        "ats_job_id": job.get("ats_job_id", ""),
        "compensation": job.get("compensation", ""),
        "employment_type": job.get("employment_type", ""),
        "resume": job.get("resume", ""),
        "posted": job.get("posted", ""),
        "filled": filled,
        "questions": [{**q, "answer": q.get("answer")} for q in questions],
        "warnings": list(warnings or []),
        "ai_decisions": list(ai_decisions or []),
        # Each form field's id, label, kind and options: what the console needs to offer an
        # edit with the form's own options, and what phase 3 replays that edit by.
        "fields": list(fields or []),
        "status": AWAITING,
        "created": _now(),
    }
    save(rec, base)
    return rec


def set_answer(dedup_key: str, qid: str, value: str | None,
               base: Path | str | None = None) -> dict | None:
    """Store one answer. Returns the updated record, or None if the job or question
    is unknown (e.g. a stale Telegram button tapped after the job was skipped).

    Passing None resets the question to unresolved — used by /edit to re-open an
    already-answered question so it gets served again for a fresh reply."""
    rec = load(dedup_key, base)
    if rec is None:
        return None
    for q in rec["questions"]:
        if q.get("id") == qid:
            q["answer"] = value
            save(rec, base)
            return rec
    return None


def set_resume_override(dedup_key: str, tag: str, display: str | None = None,
                        base: Path | str | None = None) -> dict | None:
    """Pin a specific resume track for this one job, overriding fill.js's best-of-4 pick.

    `tag` is the track id (quant/ds/tech/ai) fill.js will attach; `display` is the
    human string shown on the Telegram summary (rec["resume"]). Returns the updated
    record, or None if the job is gone.

    Phase 1's read-back stores the attached file as a "Resume" row in `filled`, and the
    phase-3 drift guard compares that row. So the override rewrites the row to the new
    file. Otherwise the new track reads as drift and holds the job. With no display, the
    row is dropped: fill.js holds an unknown tag on its own.
    """
    rec = load(dedup_key, base)
    if rec is None:
        return None
    rec["resume_override"] = tag
    if display is not None:
        rec["resume"] = display
    new_file = display.split(" (")[0].strip() if display else ""
    rows = []
    for f in rec.get("filled") or []:
        if str(f.get("label", "")).strip().lower() == "resume":
            if not new_file:
                continue
            f = {**f, "value": new_file}
        rows.append(f)
    rec["filled"] = rows
    save(rec, base)
    return rec


def set_edit(dedup_key: str, label: str, value: str,
             base: Path | str | None = None) -> dict | None:
    """Override one filled field with Parth's own value. Returns the record, or None if
    the job or the field is unknown.

    Phase 3 fills these fields from the profile, so changing only the shown value would
    change nothing on the form. The edit goes to `edits`, which phase 3 writes after the
    profile and the AI pass. The `filled` row changes too, because the drift guard
    compares against it. A job already approved is reopened to awaiting, because he
    approved the old value.
    """
    rec = load(dedup_key, base)
    if rec is None:
        return None
    k = _warn_key(label)
    if k == "resume":
        return None                 # a file, changed by track with set_resume_override
    rows = [f for f in rec.get("filled") or [] if _warn_key(f.get("label")) == k]
    if not rows:
        return None
    for f in rows:
        f["value"] = value
    field = next((f for f in rec.get("fields") or [] if _warn_key(f.get("label")) == k), {})
    edits = [e for e in rec.get("edits") or [] if _warn_key(e.get("label")) != k]
    edits.append({"id": field.get("id", ""), "label": rows[0].get("label", label), "value": value})
    rec["edits"] = edits
    if rec.get("status") == APPROVED:
        rec["status"] = AWAITING
    save(rec, base)
    return rec


def unanswered(rec: dict) -> list[dict]:
    return [q for q in rec.get("questions", []) if q.get("answer") is None]


def _warn_key(label) -> str:
    """A label reduced to what identifies the FIELD, for comparing across sources.

    The asterisk matters: warnings are the union of two lists that disagree about it.
    `emptyRequiredLabels` strips the required marker as it collects, the escalated
    labels on report.needsInput/flagged keep it, and the `new Set()` that unions them
    compares raw strings — so every escalated required field was listed twice, once as
    "What is your military status?*" and once without. Normalising here collapses the
    twins for records already on disk; fill.js stops making them going forward.
    """
    return _warn_text(label).casefold()


EDU_DATE_ID = re.compile(r"^(start|end)-(month|year)--(\d+)$", re.I)


def readable_label(label) -> str:
    """A label that is really just the control's id, turned into something answerable.

    The mirror of readableLabel() in extension/fill.js -- keep the two in step. That one
    fixes new fills at the moment a field escalates; this one fixes the 29 questions across
    16 records that were already written to disk before it existed, at the moment the
    console reads them. Both are purely presentational: the question's `id` is what phase 3
    matches an answer against, and neither touches it.

    The cause is Greenhouse's education block being scanned before the page has wired its
    <label for> elements, so labelFor() falls through to its last resort of `name || id`.
    Every id seen on disk is from that block -- school--0, degree--0, discipline--0,
    end-month--0.
    """
    raw = str(label if label is not None else "").strip()
    # Only machine ids qualify: one token, no spaces, and a separator. A real question has
    # spaces, so no human-written label can reach the rewrites below.
    if not raw or re.search(r"\s", raw) or not re.search(r"[-_]", raw):
        return raw

    m = EDU_DATE_ID.match(raw)
    if m:
        which, part, row = m.group(1), m.group(2), m.group(3)
        when = "Start" if which.lower() == "start" else "End"
        unit = "year" if part.lower() == "year" else "month"
        if row == "0":
            return f"{when} date {unit}"
        return f"{when} date {unit} (education {int(row) + 1})"

    m = re.match(r"^(.*?)--(\d+)$", raw)
    stem = re.sub(r"\s+", " ", re.sub(r"[-_]+", " ", m.group(1) if m else raw)).strip()
    if not stem:
        return raw
    nice = stem[0].upper() + stem[1:]
    if m and m.group(2) != "0":
        return f"{nice} (row {int(m.group(2)) + 1})"
    return nice


def _warn_text(label) -> str:
    """The label as it should READ: no required marker, no doubled whitespace.

    The marker is a DOM artifact of how the ATS renders "this one is mandatory", not part
    of the question, and the warning box already says every entry is required in its own
    heading. Stripping it here also means the surviving twin renders the same whichever
    of the two source lists happened to be seen first.
    """
    stripped = re.sub(r"\s+", " ", str(label or "").replace("✱", "").replace("*", "")).strip()
    return readable_label(stripped)


def open_warnings(rec: dict) -> list[str]:
    """The record's warnings, minus the ones its own contents disprove.

    `warnings` is a DOM snapshot taken once, during the phase-1 fill: the required
    fields that still read empty at that moment. It is never revisited, so it goes stale
    two ways. A field the fill did commit can be read back as empty on a custom widget
    (Greenhouse's React comboboxes report an empty `el.value` even when a value is
    showing) and stays on the list for good; and answering a question later never
    removes anything either.

    Measured on a live record 2026-08-24: 16 warnings, 15 of which the SAME record
    listed under `filled` with a real value. A warning box where 15 of 16 entries are
    false is worse than no warning box - it trains you to close it without reading, on
    exactly the screen whose job is to stop you approving something half-filled.

    So a warning is dropped when the record itself shows that field carrying a
    non-empty value. Deliberately not dropped when the value is blank: an answered-blank
    optional really does leave the form field empty, which is the case the warning is
    for. Nothing is written back - the raw snapshot stays on disk as the audit trail of
    what phase 1 actually saw.
    """
    have = {_warn_key(f.get("label")) for f in (rec.get("filled") or [])
            if str(f.get("value") or "").strip()}
    have |= {_warn_key(q.get("label")) for q in (rec.get("questions") or [])
             if str(q.get("answer") or "").strip()}
    out, seen = [], set()
    for w in (rec.get("warnings") or []):
        text = _warn_text(w)
        k = _warn_key(w)
        if not k or k in have or k in seen:
            continue
        seen.add(k)
        out.append(text)
    return out


def form_values(rec: dict) -> dict:
    """What the record says is already sitting in each field, keyed for comparison.

    Same key as the warnings use, so a field recorded under its raw control id matches the
    same field recorded under its hydrated label.
    """
    out = {}
    for f in (rec.get("filled") or []):
        val = str(f.get("value") or "").strip()
        k = _warn_key(f.get("label"))
        if k and val and k not in out:
            out[k] = val
    return out


def draft_from_form(rec: dict) -> list[dict]:
    """The record's questions, with a draft filled in from the form where one exists.

    Greenhouse's resume parser answers the education block before the extension ever scans
    it, and none of those fields match a taxonomy rule, so they escalated as "unrecognized
    required field" - and Parth was asked to type an answer into a box that visibly already
    had one. Measured on disk 2026-08-24: 115 open questions across 31 records that the
    SAME record lists under `filled` with a value.

    Deliberately a draft and not an answer. Resolving them outright would be a one-line
    change and it would also decide, for 31 records at once, that they may now be approved
    and submitted unattended - is_complete() gates approve(), and a value nobody has looked
    at is not the same as a value Parth accepted. So the drawer offers it on the "use draft"
    chip he already has, one click, with the gate left where it is. fill.js no longer
    escalates these at all, so this is for the backlog rather than for new records.
    """
    out = []
    have = form_values(rec)
    for q in (rec.get("questions") or []):
        q = {**q, "label": readable_label(q.get("label"))}
        if q.get("answer") is None and not q.get("draft"):
            v = have.get(_warn_key(q.get("label")))
            if v:
                q["draft"] = v
                q["_on_form"] = True
        out.append(q)
    return out


def is_complete(rec: dict) -> bool:
    """True when every question has been resolved. Optional questions still need an
    explicit "leave blank" — silence is not consent, and an unanswered optional is
    indistinguishable from one Parth never saw."""
    return not unanswered(rec)


# The bar every AI decision on a form must clear before the bridge approves it unattended.
AUTO_MIN_CONF = 0.9
# A link Parth queued himself is a role he already chose, so it clears a lower bar.
LINK_MIN_CONF = 0.8
# An AI-written free-text answer at least this long is an essay, which Parth always reads.
# Field kind cannot tell essays apart: forms use a plain `text` input for both "Ohio" and
# a 500-character "Why us?". Measured 2026-10-30, short facts stay under 130 characters
# and essays start near 330.
ESSAY_MIN_CHARS = 150


def auto_block(rec: dict, min_conf: float = AUTO_MIN_CONF) -> str | None:
    """Why this record may NOT be approved without Parth, or None when it may.

    Deterministic fills are trusted as they are. Everything else on the form must come from
    the AI pass at `min_conf` or above, and no AI-written essay may be on it. A record
    the AI pass never touched is refused: nothing has checked that the deterministic rules
    matched the right fields.
    """
    if not is_complete(rec):
        return f"{len(unanswered(rec))} open question(s)"
    if open_warnings(rec):
        return "required fields read empty"
    decisions = rec.get("ai_decisions") or []
    if not decisions:
        return "no AI pass"
    with_options = {f.get("id") for f in rec.get("fields") or [] if f.get("options")}
    for d in decisions:
        label = d.get("label") or d.get("id") or "a field"
        if d.get("action") in ("flag", "propose"):
            return f"AI {d['action']}: {label}"
        if (d.get("action") in ("fill", "replace") and d.get("id") not in with_options
                and len(str(d.get("value") or "")) >= ESSAY_MIN_CHARS):
            return f"AI wrote an essay: {label}"
        if d.get("hot"):
            return f"AI replaced a hard fact: {label}"
        if d.get("applied") is False:
            return f"AI value not written: {label}"
        if float(d.get("confidence") or 0) < min_conf:
            return f"AI {round(float(d.get('confidence') or 0) * 100)}% on {label}"
    return None


def approve(dedup_key: str, base: Path | str | None = None) -> dict | None:
    """Mark a job ready for phase 3. Refuses while questions are outstanding, so a
    stale ✅ tap can't send a half-answered form to a real employer."""
    rec = load(dedup_key, base)
    if rec is None or not is_complete(rec):
        return None
    rec["status"] = APPROVED
    rec.pop("focus_at", None)   # it has left the answering pile; the pin has nothing to hold
    save(rec, base)
    return rec


def hold(dedup_key: str, base: Path | str | None = None,
         reason: str | None = None) -> dict | None:
    """Park an approved job that phase 3 filled but couldn't submit — a form that came out
    different from what Parth approved, a required field only he can fill, an email
    verification gate, or a click that never confirmed. Keeps the record (and his answers)
    on disk but out of the auto-flush pile, so the idle-watcher stops re-driving a form
    that's already been filled. `reason` is the short human note shown in the held pile.
    Returns the updated record, or None if the job is gone."""
    rec = load(dedup_key, base)
    if rec is None:
        return None
    rec["status"] = HELD
    rec.pop("focus_at", None)
    if reason:
        rec["hold_reason"] = reason
    save(rec, base)
    return rec


def unhold_all(base: Path | str | None = None) -> list[dict]:
    """Re-queue every held job: back to APPROVED, attempt counter reset. Drives /retry.
    Returns the list of jobs that were re-queued."""
    out = []
    for rec in all_jobs(HELD, base):
        rec["status"] = APPROVED
        rec["flush_attempts"] = 0
        rec.pop("hold_reason", None)
        save(rec, base)
        out.append(rec)
    return out


def skip(dedup_key: str, base: Path | str | None = None) -> dict | None:
    """Defer a job from the dashboard: keep the record (and any answers) on disk but out of
    the auto-flush pile and out of re-scrape serving, while staying visible in the 'in queue'
    bucket. Returns the updated record, or None if the job is gone."""
    rec = load(dedup_key, base)
    if rec is None:
        return None
    rec["status"] = SKIPPED
    rec.pop("hold_reason", None)
    rec.pop("focus_at", None)   # deferring it is the opposite of pinning it
    save(rec, base)
    return rec


def reopen(dedup_key: str, base: Path | str | None = None) -> dict | None:
    """Send a job (skipped/approved/held) back to the awaiting pile so it shows up for
    review again — its answers are kept. Clears the flush-attempt counter and hold reason.
    Returns the updated record, or None if the job is gone."""
    rec = load(dedup_key, base)
    if rec is None:
        return None
    if rec.get("status") == EXPIRED:
        rec["keep"] = True  # brought back by hand, so expire_stale must not take it again
    rec["status"] = AWAITING
    rec["flush_attempts"] = 0
    rec.pop("hold_reason", None)
    save(rec, base)
    return rec


def clear_focus(base: Path | str | None = None) -> None:
    """Drop the /jobs pin from every record. Only one job is ever pinned: the pin means
    "serve THIS one next", and two of those is a contradiction."""
    for rec in all_jobs(None, base):
        if rec.pop("focus_at", None) is not None:
            save(rec, base)


def focus(dedup_key: str, base: Path | str | None = None) -> dict | None:
    """Pin one job to the front of the /next queue — what tapping a row in /jobs does.

    The batch has deliberately no cursor: "the current job" is derived from disk every
    time, which is what makes an hour-long gap and a bridge restart survivable. A pin has
    to survive the same gaps, so it is not a variable in this process — it is a `focus_at`
    stamp ON the record, read back by serving_order(). Picking a job from the phone and
    then answering it an hour later after a restart lands on the same job.

    Picking a deferred or held job implies wanting to work on it, so it comes back to the
    awaiting pile first (reopen keeps its answers). An APPROVED job is not pinnable: it is
    queued for an unattended submit, and re-opening it under a flush in flight is the one
    race this store exists to avoid — the caller checks status and says so.

    Returns the pinned record, or None if the job is gone.
    """
    rec = load(dedup_key, base)
    if rec is None:
        return None
    clear_focus(base)
    if rec.get("status") != AWAITING:
        rec = reopen(dedup_key, base) or rec
    rec["focus_at"] = _now()
    save(rec, base)
    return rec


def answered_count(rec: dict) -> int:
    """How many of this job's questions are resolved — the 2 in "2/4"."""
    return len([q for q in (rec.get("questions") or []) if q.get("answer") is not None])


def progress(rec: dict) -> str:
    """The at-a-glance "2/4" for the /jobs list. "no questions" reads better than 0/0:
    a job phase 1 found nothing to ask about is ready to approve, not unstarted."""
    total = len(rec.get("questions") or [])
    if not total:
        return "no questions"
    return f"{answered_count(rec)}/{total}"


# /next serving tiers, lowest served first.
TIER_READY = 0          # nothing left to answer, one ✅ from approved
TIER_IN_PROGRESS = 1    # he started answering this one and did not finish
TIER_FRESH = 2          # never touched


def next_tier(rec: dict) -> int:
    """Which serving tier a record is in. See serving_order."""
    qs = rec.get("questions") or []
    answered = [q for q in qs if q.get("answer") is not None]
    if answered and len(answered) < len(qs):
        return TIER_IN_PROGRESS
    # Covers both "every question answered" and "phase 1 found no questions at all".
    if not unanswered(rec):
        return TIER_READY
    return TIER_FRESH


def job_date(rec: dict) -> str:
    """The date a job is ordered by: its posting date, else the day phase 1 collected it.

    Records written before 2026-09-14 have no `posted` field unless it was backfilled
    from the queue history, so the collect date is the fallback."""
    return str(rec.get("posted") or rec.get("created") or "")[:10]


def expire_stale(days: int = EXPIRE_DAYS, base: Path | str | None = None,
                 today: date | None = None) -> list[dict]:
    """Expire every record still waiting on Parth more than `days` after its job_date.

    Approved records are left alone because the flush is about to send them. Returns the
    records that moved."""
    cutoff = ((today or date.today()) - timedelta(days=days)).isoformat()
    out = []
    for rec in all_jobs(None, base):
        when = job_date(rec)
        if (rec.get("status") in (AWAITING, SKIPPED, HELD, REFERRAL) and not rec.get("keep")
                and when and when < cutoff):
            if rec.get("status") == REFERRAL:
                unpark_referral(rec.get("dedup_key"))
            rec["status"] = EXPIRED
            rec.pop("focus_at", None)
            save(rec, base)
            out.append(rec)
    return out


# ── Awaiting referral ────────────────────────────────────────────────────────────────

def referral_waits(path: Path | str | None = None) -> dict:
    """{dedup_key: {company, title, url, from, parked, asked?}} for every parked role."""
    p = Path(path or REFERRAL_WAIT_PATH)
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_waits(waits: dict, path: Path | str | None = None) -> None:
    p = Path(path or REFERRAL_WAIT_PATH)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(waits, indent=2), encoding="utf-8")


def park_referral(dedup_key: str, row: dict, base: Path | str | None = None,
                  path: Path | str | None = None) -> None:
    """Park a role to wait for a referral. `row["bucket"]` is the pile it came from."""
    waits = referral_waits(path)
    waits[dedup_key] = {"company": row.get("company", ""), "title": row.get("title", ""),
                        "url": row.get("url", ""), "from": row.get("bucket") or "",
                        "parked": _now()}
    _save_waits(waits, path)
    rec = load(dedup_key, base)
    if rec is not None:
        rec["status"] = REFERRAL
        rec.pop("focus_at", None)
        save(rec, base)


def unpark_referral(dedup_key: str, path: Path | str | None = None) -> dict | None:
    """Drop a role from the wait list. Returns its entry, or None if it was not parked.
    The caller decides the record's next status."""
    waits = referral_waits(path)
    entry = waits.pop(dedup_key, None)
    if entry is not None:
        _save_waits(waits, path)
    return entry


def mark_referral_asked(dedup_key: str, path: Path | str | None = None) -> None:
    waits = referral_waits(path)
    if dedup_key in waits:
        waits[dedup_key]["asked"] = _now()
        _save_waits(waits, path)


def due_referrals(now: datetime | None = None,
                  path: Path | str | None = None) -> list[tuple[str, str]]:
    """(dedup_key, "ask" | "timeout") for every parked role whose wait is over.

    "ask" comes REFERRAL_DAYS after parking. "timeout" comes REFERRAL_DAYS after the
    question went unanswered, and counts as a No.
    """
    now = now or datetime.now(timezone.utc)
    wait = timedelta(days=REFERRAL_DAYS)
    out = []
    for key, w in referral_waits(path).items():
        if w.get("asked"):
            if now - datetime.fromisoformat(w["asked"]) >= wait:
                out.append((key, "timeout"))
        elif now - datetime.fromisoformat(w["parked"]) >= wait:
            out.append((key, "ask"))
    return out


def by_date_then_questions(recs: list[dict]) -> list[dict]:
    """Newest `job_date` first. On the same date, the job with fewer questions left
    comes first, because it is closer to a finished application."""
    # Two stable sorts: the second key is applied first.
    out = sorted(recs, key=lambda r: len(unanswered(r)))
    return sorted(out, key=job_date, reverse=True)


def serving_order(base: Path | str | None = None) -> list[dict]:
    """Every awaiting job in the order /next should hand them over.

    A job picked by hand from /jobs is pinned and comes before all of it. Then three tiers:
      1. Complete but unapproved. One ✅ turns it into a real application, so these
         clear fastest.
      2. Started and unfinished. Parth already read the role, so it comes before
         untouched work.
      3. Everything untouched.

    Each tier is ordered by `by_date_then_questions`. The web console uses the same tiers
    and key, so both surfaces show the same order.
    """
    awaiting = all_jobs(AWAITING, base)          # oldest first

    # Tier 0: the one job Parth picked from /jobs, if any. An explicit pick outranks every
    # heuristic below — the tiers are a guess at what he'd want next, and this is him
    # saying it. Only ever one (focus() clears the others), but sort defensively so a
    # hand-edited record can't produce an order that depends on the glob.
    pinned = [r for r in awaiting if r.get("focus_at")]
    pinned.sort(key=lambda r: r.get("focus_at") or "", reverse=True)

    tiers = {TIER_IN_PROGRESS: [], TIER_READY: [], TIER_FRESH: []}
    for rec in awaiting:
        if rec.get("focus_at"):
            continue
        tiers[next_tier(rec)].append(rec)

    return (pinned
            + by_date_then_questions(tiers[TIER_READY])
            + by_date_then_questions(tiers[TIER_IN_PROGRESS])
            + by_date_then_questions(tiers[TIER_FRESH]))


def next_job(base: Path | str | None = None) -> dict | None:
    """The next job wanting Parth's attention — see serving_order for the ordering.
    A zero-question job still counts: it's complete but unapproved, so it needs his ✅."""
    order = serving_order(base)
    return order[0] if order else None


def next_question(rec: dict) -> dict | None:
    qs = unanswered(rec)
    return qs[0] if qs else None


def counts(base: Path | str | None = None) -> dict:
    """Batch state for /status."""
    jobs = all_jobs(None, base)
    awaiting = [r for r in jobs if r.get("status") == AWAITING]
    return {
        "jobs": len(jobs),
        "awaiting": len(awaiting),
        "approved": len([r for r in jobs if r.get("status") == APPROVED]),
        "held": len([r for r in jobs if r.get("status") == HELD]),
        "skipped": len([r for r in jobs if r.get("status") == SKIPPED]),
        "ready": len([r for r in awaiting if is_complete(r)]),
        "questions_left": sum(len(unanswered(r)) for r in awaiting),
    }
