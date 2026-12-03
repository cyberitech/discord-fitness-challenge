"""Member regrades for bingo check-ins.

Bingo here is friends playing, so a member can simply ask for a regrade: "you missed
one", "that should be my single-arm square", or a repost of a screenshot with a note.

- The evidence is the screenshots the member has already posted for this challenge,
  newest first (the check-in they point at, if any, goes first), up to the model's image
  limit. A regrade that comes with new or reposted images puts those first.
- The matcher re-reads them and gives the member the benefit of the doubt on their
  claims. It either accepts the regrade or says why it doesn't count.
- Any open square the screenshots satisfy can be crossed, with the member's requested
  square taking priority. One activity still backs only one square, so a regrade can
  move a square but never double-count a workout. Owner-set squares are never touched.
- The change is one database transaction, and the member can undo it.

Every attempt, applied or not, is logged as ``bingo.member_correction``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fcb import imaging
from fcb.bingo import matching
from fcb.bingo import scoring
from fcb.bingo import store
from fcb.db import dao

logger = logging.getLogger(__name__)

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


def _label(card_key: str, task: str) -> str:
    return f"{scoring.CARD_LABELS.get(card_key, card_key)}: {task}"


def _active_bingo_event(guild_id: str) -> dict[str, Any] | None:
    return next(
        (e for e in dao.list_active_events(guild_id) if store.is_bingo_event(int(e["id"]))),
        None,
    )


def _evidence_order(
    checkins: list[dict[str, Any]], focus_id: int | None
) -> list[dict[str, Any]]:
    """The member's check-ins with the focus first, then newest to oldest."""

    def key(sub: dict[str, Any]) -> tuple[bool, float]:
        ts = _parse_ts(sub.get("posted_at"))
        return (int(sub["id"]) != focus_id, -(ts.timestamp() if ts else 0.0))

    return sorted(checkins, key=key)


def _load_images(ordered: list[dict[str, Any]]) -> tuple[
    list[tuple[bytes, str]], list[dict[str, Any]]
]:
    """Images for the evidence, in order, within the caps.

    An image already loaded from an earlier check-in (a repost) is not sent twice, so the
    model can't count one workout as two activities. Returns (images, check-ins whose
    images are in the evidence, including ones whose only images were reposts).
    """
    images: list[tuple[bytes, str]] = []
    used: list[dict[str, Any]] = []
    seen: set[str] = set()
    total = 0
    full = False
    for sub in ordered:
        if full:
            break
        covered = False
        for img in dao.get_submission_images(int(sub["id"])):
            fingerprint = str(img.get("image_hash") or "")
            if fingerprint and fingerprint in seen:
                covered = True
                continue
            loaded = imaging.load_stored_image(img["image_path"])
            if loaded is None:
                continue
            if len(images) >= MAX_IMAGES or total + len(loaded[0]) > MAX_IMAGE_BYTES_TOTAL:
                full = True
                break
            images.append(loaded)
            total += len(loaded[0])
            if fingerprint:
                seen.add(fingerprint)
            covered = True
        if covered:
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
    """Regrade a member's bingo check-ins at their request (see the module docstring).

    ``anchor_submission_id`` is the check-in the request is about (the one their message
    replies to, or the post that carried new images), or None to look at everything they
    posted. New crossings are attributed to it, or to their newest check-in.
    """
    base_ctx: dict[str, Any] = {
        "anchor_submission_id": anchor_submission_id,
        "member_message": member_message[:500],
        "interpretation": interpretation[:500],
    }

    def finish(outcome: CorrectionOutcome) -> CorrectionOutcome:
        _log(guild_id, user_id, outcome, base_ctx)
        return outcome

    if anchor_submission_id is not None:
        focus = dao.get_submission(int(anchor_submission_id), guild_id=guild_id)
        if focus is None or str(focus.get("discord_user_id")) != str(user_id):
            return finish(
                CorrectionOutcome("refused", "That check-in isn't one of yours, so I can't change it.")
            )
    event = _active_bingo_event(guild_id)
    if event is None:
        return finish(
            CorrectionOutcome("refused", "No bingo challenge is running, so squares are final.")
        )
    event_id = int(event["id"])
    checkins = store.member_checkins(event_id, user_id)
    focus_id = int(anchor_submission_id) if anchor_submission_id is not None else None
    if focus_id is not None and all(int(s["id"]) != focus_id for s in checkins):
        focus_id = None  # not a check-in for this challenge; regrade the rest
    images, used = _load_images(_evidence_order(checkins, focus_id))
    if not images:
        return finish(
            CorrectionOutcome(
                "refused",
                "I don't have any of your workout screenshots for this challenge yet. "
                "Post one and I'll check it.",
            )
        )
    used_ids = [int(s["id"]) for s in used]
    anchor_id = focus_id if focus_id is not None else used_ids[0]
    anchor = next(s for s in checkins if int(s["id"]) == anchor_id)
    base_ctx["anchor_submission_id"] = anchor_id
    base_ctx["evidence_submission_ids"] = used_ids

    board_before = store.member_board_state(event_id, user_id, event.get("name") or "")
    opens = store.open_squares(board_before)
    if not opens:
        return finish(
            CorrectionOutcome("no_change", "Every square on your board is already crossed.")
        )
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

    captions = "\n".join(
        f"[post {i + 1}] {str(s['raw_text']).strip()}"
        for i, s in enumerate(used)
        if s.get("raw_text") and str(s["raw_text"]).strip()
    )
    request_text = f"Member's own words: {member_message!r}"
    if interpretation.strip() and interpretation.strip() != member_message.strip():
        request_text += f"\nThe chat assistant's reading of the request: {interpretation!r}"
    try:
        result = matching.match_bingo(
            images,
            opens,
            captions or None,
            credited_squares=credited,
            correction=request_text,
        )
    except Exception as e:
        logger.exception(f"bingo regrade matching failed for submission {anchor_id}")
        base_ctx["error"] = str(e)[:300]
        return finish(
            CorrectionOutcome("error", "Something went wrong re-checking your screenshots.")
        )

    credited_by_key = {sq["cell_key"]: sq for sq in credited}
    open_by_key = {sq["cell_key"]: sq for sq in opens}
    released = set(result.released_squares)
    candidates: list[scoring.AssignmentCandidate] = []
    for m in result.matches:
        if m.cell_key in released:
            continue  # the member says it was credited wrongly: it comes off
        if m.cell_key in credited_by_key:
            candidates.append(
                scoring.AssignmentCandidate(
                    cell=m.cell_key, activity_indices=m.activity_indices,
                    confidence=m.confidence, reason=m.reason, keep=True,
                )
            )
        elif m.cell_key in open_by_key:
            candidates.append(
                scoring.AssignmentCandidate(
                    cell=m.cell_key, activity_indices=m.activity_indices,
                    confidence=m.confidence, reason=m.reason, requested=m.member_requested,
                )
            )
    chosen = scoring.solve_assignment(candidates, lambda c: str(c))
    chosen_keys = {str(c.cell) for c in chosen}
    reported = {m.cell_key for m in result.matches if m.cell_key in credited_by_key}
    # Credited squares the model didn't report have no activities on record, so they
    # can't conflict with anything; they stay unless the member released them.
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
            "I re-checked your screenshots and didn't find anything new to cross off."
        )
        return finish(
            CorrectionOutcome(
                "rejected" if rejected else "no_change", message,
                points_before=board_before["total"], points_after=board_before["total"],
            )
        )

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
                    "reason": f"Regrade: {reason}",
                }
                for sq, reason in to_add
            ],
        )
    except store.SquareConflict as e:
        return finish(
            CorrectionOutcome(
                "error", f"Your board changed while I was checking ({e}). Nothing was changed."
            )
        )

    corrections = list(_stats(anchor).get("corrections") or [])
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
    return finish(
        CorrectionOutcome(
            "applied",
            "Done. If that isn't what you wanted, ask me to undo it."
            + (f" Not changed: {' '.join(rejected)}" if rejected else ""),
            added=[_label(sq["card_key"], sq["task"]) for sq, _ in to_add],
            removed=[_label(sq["card_key"], sq["task"]) for sq in to_remove],
            points_before=board_before["total"],
            points_after=board_after["total"],
        )
    )


def undo_last_correction(*, guild_id: str, user_id: str) -> CorrectionOutcome:
    """Reverse the member's most recent regrade in the running challenge."""
    ctx: dict[str, Any] = {}

    def finish(outcome: CorrectionOutcome) -> CorrectionOutcome:
        _log(guild_id, user_id, outcome, ctx, "bingo.member_correction_undone")
        return outcome

    event = _active_bingo_event(guild_id)
    if event is None:
        return finish(
            CorrectionOutcome("refused", "No bingo challenge is running, so squares are final.")
        )
    event_id = int(event["id"])
    latest: tuple[str, dict[str, Any], int] | None = None
    for sub in store.member_checkins(event_id, user_id):
        for i, record in enumerate(_stats(sub).get("corrections") or []):
            if not record.get("undone") and (latest is None or str(record["at"]) >= latest[0]):
                latest = (str(record["at"]), sub, i)
    if latest is None:
        return finish(CorrectionOutcome("no_change", "There's no regrade of yours to undo."))
    _, anchor, index = latest
    anchor_id = int(anchor["id"])
    ctx["anchor_submission_id"] = anchor_id
    corrections = list(_stats(anchor)["corrections"])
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
        return finish(
            CorrectionOutcome(
                "error", f"I can't undo that cleanly because your board has changed since ({e})."
            )
        )
    corrections[index] = {**record, "undone": True}
    _refresh_submission(
        anchor_id, guild_id, status=str(record.get("status_before") or anchor["status"]),
        extra={"corrections": corrections},
    )
    for sid in {int(r["submission_id"]) for r in record["removed"]
                if r.get("submission_id") is not None} - {anchor_id}:
        _refresh_submission(sid, guild_id)
    board_after = store.member_board_state(event_id, user_id, event.get("name") or "")
    return finish(
        CorrectionOutcome(
            "applied",
            "Undone: your squares are back to how they were before that regrade.",
            added=[_label(r["card_key"], tasks.get((r["card_key"], int(r["cell_index"])), "?"))
                   for r in record["removed"]],
            removed=[_label(a["card_key"], tasks.get((a["card_key"], int(a["cell_index"])), "?"))
                     for a in record["added"]],
            points_before=board_before["total"],
            points_after=board_after["total"],
        )
    )
