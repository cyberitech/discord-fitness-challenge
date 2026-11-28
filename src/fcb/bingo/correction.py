"""Member self-service corrections for bingo check-ins.

A member can ask to swap a square a check-in crossed for a different one, or to cross a
square the bot missed. The change is applied directly, but only when it holds up:

- It is anchored to one of the member's own check-ins, which the bot finds from the
  Discord reply chain (never from anything the model says).
- The evidence is that check-in plus the member's other check-ins from the
  ``EVIDENCE_WINDOW`` before it, since people often post one workout across several
  messages. Older check-ins can't be used, and their squares can't be moved.
- The matcher re-reads those screenshots and judges the member's claim. Only squares it
  accepts as validly requested are added. Squares those check-ins crossed are only
  removed when a valid requested square needs their activities, or when the member
  validly says one was wrong. Owner-set squares are never touched.
- The whole change is one database transaction, and the member can undo it.

Every attempt, applied or not, is logged as ``bingo.member_correction``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from fcb import imaging
from fcb.bingo import matching
from fcb.bingo import scoring
from fcb.bingo import store
from fcb.db import dao

logger = logging.getLogger(__name__)

EVIDENCE_WINDOW = timedelta(hours=12)
MAX_IMAGES = 20  # Bedrock's per-request image limit
# Largest image payload a real check-in has sent successfully (about 12 MB).
MAX_IMAGE_BYTES_TOTAL = 12_000_000


@dataclass
class CorrectionOutcome:
    status: str  # applied | rejected | no_change | refused | error
    message: str  # plain-language result for the chat agent to relay
    added: list[str] = field(default_factory=list)  # task descriptions
    removed: list[str] = field(default_factory=list)
    points_before: int | None = None
    points_after: int | None = None

    def for_agent(self) -> str:
        return json.dumps(
            {
                "result": self.status,
                "message": self.message,
                "added": self.added,
                "removed": self.removed,
                "points_before": self.points_before,
                "points_after": self.points_after,
            }
        )


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _stats(sub: dict[str, Any]) -> dict[str, Any]:
    try:
        return json.loads(sub["extracted_stats"]) if sub.get("extracted_stats") else {}
    except json.JSONDecodeError:
        return {}


def evidence_window(anchor: dict[str, Any], checkins: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The anchor plus the member's check-ins from the ``EVIDENCE_WINDOW`` before it."""
    end = _parse_ts(anchor.get("posted_at"))
    if end is None:
        return [anchor]
    start = end - EVIDENCE_WINDOW
    window = []
    for sub in checkins:
        ts = _parse_ts(sub.get("posted_at"))
        if int(sub["id"]) == int(anchor["id"]) or (ts is not None and start <= ts <= end):
            window.append(sub)
    return window


def _label(card_key: str, task: str) -> str:
    return f"{scoring.CARD_LABELS.get(card_key, card_key)}: {task}"


def _load_anchor(
    guild_id: str, user_id: str, anchor_submission_id: int | None
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
    """Return (anchor submission, active bingo event, refusal reason)."""
    if anchor_submission_id is None:
        return None, None, (
            "No check-in is linked to this message. Reply to your check-in post (or to my "
            "reply to it) with what should change."
        )
    sub = dao.get_submission(int(anchor_submission_id), guild_id=guild_id)
    if sub is None or str(sub.get("discord_user_id")) != str(user_id):
        return None, None, "That check-in isn't one of yours, so I can't change it."
    if not _stats(sub).get("bingo") or sub.get("event_id") is None:
        return None, None, "That post isn't a bingo check-in."
    event_id = int(sub["event_id"])
    event = next(
        (
            e
            for e in dao.list_active_events(guild_id)
            if int(e["id"]) == event_id and store.is_bingo_event(event_id)
        ),
        None,
    )
    if event is None:
        return None, None, "That bingo challenge isn't running anymore, so squares are final."
    return sub, event, None


def _load_images(window: list[dict[str, Any]], anchor_id: int) -> tuple[
    list[tuple[bytes, str]], list[dict[str, Any]]
]:
    """Images for the window, anchor first, then newest to oldest, within the caps.

    Returns (images, check-ins that contributed at least one image).
    """
    def newest_first(sub: dict[str, Any]) -> tuple[bool, float]:
        ts = _parse_ts(sub.get("posted_at"))
        return (int(sub["id"]) != anchor_id, -(ts.timestamp() if ts else 0.0))

    ordered = sorted(window, key=newest_first)
    images: list[tuple[bytes, str]] = []
    used: list[dict[str, Any]] = []
    total = 0
    for sub in ordered:
        contributed = False
        for img in dao.get_submission_images(int(sub["id"])):
            loaded = imaging.load_stored_image(img["image_path"])
            if loaded is None:
                continue
            if len(images) >= MAX_IMAGES or total + len(loaded[0]) > MAX_IMAGE_BYTES_TOTAL:
                break
            images.append(loaded)
            total += len(loaded[0])
            contributed = True
        if contributed:
            used.append(sub)
    return images, used


def _refresh_submission(sub_id: int, guild_id: str, *, status: str | None = None,
                        extra: dict[str, Any] | None = None) -> None:
    """Rewrite a check-in's ``crossed`` list from the crossings table (plus extra fields)."""
    sub = dao.get_submission(sub_id, guild_id=guild_id)
    if sub is None:
        return
    stats = _stats(sub)
    stats["crossed"] = [
        f"{c['card_key']}:{c['cell_index']}" for c in store.crossings_for_submission(sub_id)
    ]
    if extra:
        stats.update(extra)
    store.update_submission_result(
        sub_id, status=status or str(sub["status"]), extracted_stats=stats
    )


def _log(guild_id: str, user_id: str, outcome: CorrectionOutcome, context: dict[str, Any],
         category: str = "bingo.member_correction") -> None:
    try:
        dao.record_event(
            level="INFO",
            category=category,
            message=(
                f"member correction {outcome.status}: "
                + (f"added {outcome.added} " if outcome.added else "")
                + (f"removed {outcome.removed} " if outcome.removed else "")
                + (outcome.message if outcome.status != "applied" else "")
            )[:500],
            actor=user_id,
            guild_id=guild_id,
            context={
                "result": outcome.status,
                "added": outcome.added,
                "removed": outcome.removed,
                "points_before": outcome.points_before,
                "points_after": outcome.points_after,
                **context,
            },
        )
    except Exception:  # auditing must never break the correction
        logger.exception("bingo correction audit log failed")


def correct_checkin(
    *,
    guild_id: str,
    user_id: str,
    anchor_submission_id: int | None,
    member_message: str,
    interpretation: str,
) -> CorrectionOutcome:
    """Validate and apply one member correction. See the module docstring for the rules."""
    anchor, event, refusal = _load_anchor(guild_id, user_id, anchor_submission_id)
    base_ctx: dict[str, Any] = {
        "anchor_submission_id": anchor_submission_id,
        "member_message": member_message[:500],
        "interpretation": interpretation[:500],
    }
    if refusal or anchor is None or event is None:
        outcome = CorrectionOutcome("refused", refusal or "Can't change that check-in.")
        _log(guild_id, user_id, outcome, base_ctx)
        return outcome

    event_id = int(event["id"])
    anchor_id = int(anchor["id"])
    window = evidence_window(anchor, store.member_checkins(event_id, user_id))
    images, used = _load_images(window, anchor_id)
    if not images:
        outcome = CorrectionOutcome(
            "error", "I couldn't find the screenshots for that check-in, so I can't re-check it."
        )
        _log(guild_id, user_id, outcome, base_ctx)
        return outcome
    used_ids = [int(s["id"]) for s in used]
    base_ctx["evidence_submission_ids"] = used_ids

    board_before = store.member_board_state(event_id, user_id, event.get("name") or "")
    opens = store.open_squares(board_before)
    cells = {
        (card["card_key"], cell["index"]): cell
        for card in board_before["cards"]
        if card["available"]
        for cell in card["cells"]
    }
    credited: list[dict[str, Any]] = []
    for c in store.crossings_for_submissions(used_ids):
        cell = cells.get((c["card_key"], int(c["cell_index"])))
        if cell is None:
            continue
        credited.append(
            {
                "cell_key": f"{c['card_key']}:{c['cell_index']}",
                "card_key": c["card_key"],
                "cell_index": int(c["cell_index"]),
                "task": cell["text"],
                "submission_id": int(c["submission_id"]),
            }
        )
    if not opens:
        outcome = CorrectionOutcome("no_change", "Every square on your board is already crossed.")
        _log(guild_id, user_id, outcome, base_ctx)
        return outcome

    captions = "\n".join(
        f"[post {i + 1}] {str(s['raw_text']).strip()}"
        for i, s in enumerate(used)
        if s.get("raw_text") and str(s["raw_text"]).strip()
    )
    request_text = (
        f"Member's own words: {member_message!r}\n"
        f"The chat assistant's reading of the request: {interpretation!r}"
    )
    try:
        result = matching.match_bingo(
            images,
            opens,
            captions or None,
            credited_squares=credited,
            correction=request_text,
        )
    except Exception as e:
        logger.exception(f"bingo correction matching failed for submission {anchor_id}")
        outcome = CorrectionOutcome("error", "Something went wrong re-checking those screenshots.")
        _log(guild_id, user_id, outcome, {**base_ctx, "error": str(e)[:300]})
        return outcome

    credited_by_key = {sq["cell_key"]: sq for sq in credited}
    open_by_key = {sq["cell_key"]: sq for sq in opens}
    released = set(result.released_squares)
    candidates: list[scoring.AssignmentCandidate] = []
    for m in result.matches:
        if m.cell_key in credited_by_key:
            keep = m.cell_key not in released
            candidates.append(
                scoring.AssignmentCandidate(
                    cell=m.cell_key, activity_indices=m.activity_indices,
                    confidence=m.confidence, reason=m.reason, keep=keep,
                )
            )
        elif m.cell_key in open_by_key and m.member_requested:
            # A correction only adds what the member validly asked for.
            candidates.append(
                scoring.AssignmentCandidate(
                    cell=m.cell_key, activity_indices=m.activity_indices,
                    confidence=m.confidence, reason=m.reason, requested=True,
                )
            )
    chosen = scoring.solve_assignment(candidates, lambda c: str(c))
    chosen_keys = {str(c.cell) for c in chosen}
    reported = {m.cell_key for m in result.matches if m.cell_key in credited_by_key}
    # Credited squares the model didn't report have no activities on record, so they
    # can't conflict with anything; they stay unless the member validly released them.
    to_remove = [
        sq
        for key, sq in credited_by_key.items()
        if key not in chosen_keys and (key in reported or key in released)
    ]
    to_add = [
        (open_by_key[str(c.cell)], c.reason) for c in chosen if str(c.cell) in open_by_key
    ]
    rejected = [c.reason for c in result.claims if not c.accepted]
    base_ctx.update(
        {
            "claims": [c.model_dump() for c in result.claims],
            "released": sorted(released),
            "activities": result.activities,
            "reasoning": result.reasoning[:1000],
        }
    )

    if not to_add and not to_remove:
        message = " ".join(rejected) or (
            "Re-checking the screenshots didn't support that change, so nothing changed."
        )
        outcome = CorrectionOutcome(
            "rejected" if rejected else "no_change", message,
            points_before=board_before["total"], points_after=board_before["total"],
        )
        _log(guild_id, user_id, outcome, base_ctx)
        return outcome

    try:
        removed_rows = store.swap_squares(
            event_id=event_id,
            user_id=user_id,
            remove=[
                {
                    "card_key": sq["card_key"],
                    "cell_index": sq["cell_index"],
                    "allowed_submission_ids": used_ids,
                }
                for sq in to_remove
            ],
            add=[
                {
                    "card_key": sq["card_key"],
                    "cell_index": sq["cell_index"],
                    "task_id": sq["task_id"],
                    "submission_id": anchor_id,
                    "reason": f"Member correction: {reason}",
                }
                for sq, reason in to_add
            ],
        )
    except store.SquareConflict as e:
        outcome = CorrectionOutcome(
            "error", f"Your board changed while I was checking ({e}). Nothing was changed."
        )
        _log(guild_id, user_id, outcome, base_ctx)
        return outcome

    anchor_stats = _stats(anchor)
    corrections = list(anchor_stats.get("corrections") or [])
    corrections.append(
        {
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "request": member_message[:500],
            "added": [
                {"card_key": sq["card_key"], "cell_index": sq["cell_index"],
                 "task_id": sq["task_id"]}
                for sq, _ in to_add
            ],
            "removed": removed_rows,
            "status_before": anchor["status"],
            "undone": False,
        }
    )
    _refresh_submission(
        anchor_id, guild_id, status="approved", extra={"corrections": corrections,
                                                       "clarification_open": False},
    )
    for sid in {int(r["submission_id"]) for r in removed_rows} - {anchor_id}:
        _refresh_submission(sid, guild_id)

    board_after = store.member_board_state(event_id, user_id, event.get("name") or "")
    outcome = CorrectionOutcome(
        "applied",
        "Done. If that isn't what you wanted, ask me to undo it."
        + (f" Not changed: {' '.join(rejected)}" if rejected else ""),
        added=[_label(sq["card_key"], sq["task"]) for sq, _ in to_add],
        removed=[_label(sq["card_key"], sq["task"]) for sq in to_remove],
        points_before=board_before["total"],
        points_after=board_after["total"],
    )
    _log(guild_id, user_id, outcome, base_ctx)
    return outcome


def undo_last_correction(
    *, guild_id: str, user_id: str, anchor_submission_id: int | None
) -> CorrectionOutcome:
    """Reverse the most recent correction on this check-in, restoring the prior squares."""
    anchor, event, refusal = _load_anchor(guild_id, user_id, anchor_submission_id)
    ctx: dict[str, Any] = {"anchor_submission_id": anchor_submission_id}
    if refusal or anchor is None or event is None:
        outcome = CorrectionOutcome("refused", refusal or "Can't change that check-in.")
        _log(guild_id, user_id, outcome, ctx, "bingo.member_correction_undone")
        return outcome
    anchor_id = int(anchor["id"])
    event_id = int(event["id"])
    stats = _stats(anchor)
    corrections = list(stats.get("corrections") or [])
    index = next((i for i in range(len(corrections) - 1, -1, -1)
                  if not corrections[i].get("undone")), None)
    if index is None:
        outcome = CorrectionOutcome("no_change", "There's no correction on that check-in to undo.")
        _log(guild_id, user_id, outcome, ctx, "bingo.member_correction_undone")
        return outcome
    record = corrections[index]
    board_before = store.member_board_state(event_id, user_id, event.get("name") or "")
    tasks = {
        (card["card_key"], cell["index"]): cell["text"]
        for card in board_before["cards"]
        if card["available"]
        for cell in card["cells"]
    }
    try:
        store.swap_squares(
            event_id=event_id,
            user_id=user_id,
            remove=[
                {"card_key": a["card_key"], "cell_index": a["cell_index"],
                 "allowed_submission_ids": [anchor_id]}
                for a in record["added"]
            ],
            add=[
                {
                    "card_key": r["card_key"],
                    "cell_index": r["cell_index"],
                    "task_id": r.get("task_id"),
                    "submission_id": r.get("submission_id"),
                    "reason": r.get("reason"),
                }
                for r in record["removed"]
            ],
        )
    except store.SquareConflict as e:
        outcome = CorrectionOutcome(
            "error", f"I can't undo that cleanly because your board has changed since ({e})."
        )
        _log(guild_id, user_id, outcome, ctx, "bingo.member_correction_undone")
        return outcome
    corrections[index] = {**record, "undone": True}
    _refresh_submission(
        anchor_id, guild_id, status=str(record.get("status_before") or anchor["status"]),
        extra={"corrections": corrections},
    )
    for sid in {int(r["submission_id"]) for r in record["removed"]
                if r.get("submission_id") is not None} - {anchor_id}:
        _refresh_submission(sid, guild_id)
    board_after = store.member_board_state(event_id, user_id, event.get("name") or "")
    outcome = CorrectionOutcome(
        "applied",
        "Undone: your squares are back to how they were before that correction.",
        added=[_label(r["card_key"], tasks.get((r["card_key"], int(r["cell_index"])), "?"))
               for r in record["removed"]],
        removed=[_label(a["card_key"], tasks.get((a["card_key"], int(a["cell_index"])), "?"))
                 for a in record["added"]],
        points_before=board_before["total"],
        points_after=board_after["total"],
    )
    _log(guild_id, user_id, outcome, ctx, "bingo.member_correction_undone")
    return outcome
