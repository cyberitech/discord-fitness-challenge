"""Member regrades (fcb.bingo.correction) on a throwaway database.

The matcher is replaced with a scripted result; everything else (window, solver,
transaction, undo, logging) is real.
"""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from fcb import config
from fcb.bingo import correction, matching, store
from fcb.bingo.matching import BingoMatch, BingoMatchResult, MemberClaim
from fcb.bingo.scoring import CARD_KEYS, CARD_TYPE_QUOTAS
from fcb.db import dao
from test_tool_policy import _copy_schema

GUILD = "300000000000000003"
MEMBER = "200000000000000002"
NOW = datetime.now(timezone.utc)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    db = tmp_path / "test.db"
    _copy_schema(db)
    monkeypatch.setattr(config, "FCB_DB_PATH", db)
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    audit: list[dict[str, Any]] = []
    monkeypatch.setattr(dao, "record_event", lambda **kw: audit.append(kw))
    event_id = dao.create_event(
        guild_id=GUILD, channel_id="c1", kind="challenge", name="Bingo", prompt="p",
        starts_at="2000-01-01 00:00:00", ends_at="2999-01-01 00:00:00",
        created_by="dev", primary_metric="submission_count",
    )
    store.replace_pool(
        event_id,
        {
            k: [
                {"text": f"{k} {kind} {i}", "type": kind}
                for kind, n in CARD_TYPE_QUOTAS[k].items()
                for i in range(n + 3)
            ]
            for k in CARD_KEYS
        },
    )
    board = store.member_board_state(event_id, MEMBER, "Bingo")
    arms = next(c for c in board["cards"] if c["card_key"] == "arms")["cells"]
    calls: list[dict[str, Any]] = []
    return {"event_id": event_id, "arms": arms, "audit": audit, "calls": calls,
            "tmp": tmp_path, "mp": monkeypatch}


def _checkin(env: dict[str, Any], *, ago: timedelta, msg: str, caption: str = "",
             image_hash: str | None = None) -> int:
    rel = f"shots/{msg}.png"
    path = env["tmp"] / rel
    path.parent.mkdir(exist_ok=True)
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (len(msg) * 20 % 255, 0, 0)).save(buf, format="PNG")
    path.write_bytes(buf.getvalue())
    sid = dao.insert_submission(
        guild_id=GUILD, event_id=env["event_id"], discord_user_id=MEMBER, message_id=msg,
        channel_id="c1", posted_at=(NOW - ago).isoformat(), image_path=rel,
        raw_text=caption or None, extracted_stats={"bingo": True, "crossed": []},
        status="approved",
    )
    dao.insert_submission_images(submission_id=sid, images=[(rel, image_hash or f"hash-{msg}")])
    return sid


def _cross(env: dict[str, Any], cell: int, sid: int | None) -> None:
    store.add_crossing(
        event_id=env["event_id"], user_id=MEMBER, card_key="arms", cell_index=cell,
        task_id=env["arms"][cell]["task_id"], submission_id=sid, reason="bot",
    )


def _script(env: dict[str, Any], result: BingoMatchResult) -> None:
    def fake(images: Any, opens: Any, caption: Any = None, **kw: Any) -> BingoMatchResult:
        env["calls"].append({"images": len(images), "caption": caption, **kw})
        return result
    env["mp"].setattr(matching, "match_bingo", fake)


def _crossed(env: dict[str, Any]) -> set[int]:
    return {i for c, i in store.get_crossings(env["event_id"], MEMBER) if c == "arms"}


def _run(env: dict[str, Any], anchor: int | None, words: str = "should be the combo") -> Any:
    return correction.correct_checkin(
        guild_id=GUILD, user_id=MEMBER, anchor_submission_id=anchor,
        member_message=words, interpretation=words,
    )


def _undo() -> Any:
    return correction.undo_last_correction(guild_id=GUILD, user_id=MEMBER)


# The scenario from the request: extension, pulldown, diamond pushups; the bot crossed
# "diamond pushups" (cell 3) but the member wanted the triceps combo (cell 7).
TRICEPS = ["tricep extension", "tricep pulldown", "diamond pushups"]


def _swap_result(*, accepted: bool = True) -> BingoMatchResult:
    return BingoMatchResult(
        activities=TRICEPS,
        matches=[
            BingoMatch(cell_key="arms:3", activity_indices=[2], confidence=1, reason="diamond"),
            BingoMatch(cell_key="arms:7", activity_indices=[0, 1, 2], confidence=1,
                       reason="combo", member_requested=accepted),
        ],
        claims=[MemberClaim(cell_key="arms:7", accepted=accepted,
                            reason="ok" if accepted else "Diamond pushups aren't shown.")],
    )


def test_valid_swap_applies_and_undo_restores(env: dict[str, Any]) -> None:
    anchor = _checkin(env, ago=timedelta(hours=1), msg="m1")
    _cross(env, 3, anchor)
    _script(env, _swap_result())
    out = _run(env, anchor)
    assert out.status == "applied", out.message
    assert _crossed(env) == {7}
    assert out.removed and out.added and out.points_after == out.points_before
    sub = dao.get_submission(anchor, guild_id=GUILD)
    assert sub is not None
    stats = json.loads(sub["extracted_stats"])
    assert stats["crossed"] == ["arms:7"] and len(stats["corrections"]) == 1
    assert env["audit"][-1]["category"] == "bingo.member_correction"
    assert env["audit"][-1]["context"]["result"] == "applied"

    back = _undo()
    assert back.status == "applied", back.message
    assert _crossed(env) == {3}
    assert env["audit"][-1]["category"] == "bingo.member_correction_undone"
    assert _undo().status == "no_change"


def test_invalid_claim_changes_nothing(env: dict[str, Any]) -> None:
    anchor = _checkin(env, ago=timedelta(hours=1), msg="m1")
    _cross(env, 3, anchor)
    _script(env, _swap_result(accepted=False))
    out = _run(env, anchor)
    assert out.status == "rejected"
    assert "aren't shown" in out.message
    assert _crossed(env) == {3}
    assert env["audit"][-1]["context"]["result"] == "rejected"


def test_add_missed_square(env: dict[str, Any]) -> None:
    anchor = _checkin(env, ago=timedelta(hours=1), msg="m1")
    _cross(env, 3, anchor)
    _script(env, BingoMatchResult(
        activities=["curls"],
        matches=[BingoMatch(cell_key="arms:9", activity_indices=[0], confidence=1,
                            reason="curls", member_requested=True)],
        claims=[MemberClaim(cell_key="arms:9", accepted=True, reason="ok")],
    ))
    out = _run(env, anchor, "you missed my curls")
    assert out.status == "applied"
    # The square the model didn't re-report has no activity on record, so it stays.
    assert _crossed(env) == {3, 9}


def test_regrade_also_crosses_squares_the_bot_missed(env: dict[str, Any]) -> None:
    anchor = _checkin(env, ago=timedelta(hours=1), msg="m1")
    _script(env, BingoMatchResult(
        activities=["curls"],
        matches=[BingoMatch(cell_key="arms:9", activity_indices=[0], confidence=1, reason="x")],
    ))
    assert _run(env, anchor, "you missed one").status == "applied"
    assert _crossed(env) == {9}


def test_regrade_sees_every_checkin_in_the_challenge(env: dict[str, Any]) -> None:
    """No time window: a check-in from two weeks ago is evidence, and its squares can move."""
    old = _checkin(env, ago=timedelta(days=14), msg="old", caption="bicep curls")
    earlier = _checkin(env, ago=timedelta(hours=7), msg="earlier", caption="pulldowns")
    anchor = _checkin(env, ago=timedelta(hours=1), msg="anchor", caption="extensions")
    _cross(env, 1, old)
    _cross(env, 3, earlier)
    _script(env, BingoMatchResult(
        activities=TRICEPS + ["curl"],
        matches=[
            BingoMatch(cell_key="arms:1", activity_indices=[3], confidence=1, reason="old"),
            BingoMatch(cell_key="arms:3", activity_indices=[2], confidence=1, reason="d"),
            BingoMatch(cell_key="arms:7", activity_indices=[0, 1, 2], confidence=1,
                       reason="combo", member_requested=True),
        ],
        claims=[MemberClaim(cell_key="arms:7", accepted=True, reason="ok")],
        released_squares=["arms:1"],
    ))
    out = _run(env, anchor)
    call = env["calls"][-1]
    assert call["images"] == 3
    assert {sq["cell_key"] for sq in call["credited_squares"]} == {"arms:1", "arms:3"}
    assert "bicep curls" in (call["caption"] or "")
    assert out.status == "applied"
    # arms:3 gave its diamond pushups to the requested combo; arms:1 was released.
    assert _crossed(env) == {7}


def test_regrade_without_a_linked_checkin_uses_the_newest(env: dict[str, Any]) -> None:
    older = _checkin(env, ago=timedelta(days=2), msg="older")
    newest = _checkin(env, ago=timedelta(hours=1), msg="newest")
    _script(env, BingoMatchResult(
        activities=["curls"],
        matches=[BingoMatch(cell_key="arms:9", activity_indices=[0], confidence=1,
                            reason="curls", member_requested=True)],
        claims=[MemberClaim(cell_key="arms:9", accepted=True, reason="ok")],
    ))
    out = _run(env, None, "you didn't count my curls")
    assert out.status == "applied"
    assert env["calls"][-1]["images"] == 2
    rows = store.crossings_for_submissions([older, newest])
    assert [(r["cell_index"], r["submission_id"]) for r in rows] == [(9, newest)]
    assert _undo().status == "applied" and _crossed(env) == set()


def test_reposted_image_is_sent_once_but_keeps_its_squares(env: dict[str, Any]) -> None:
    original = _checkin(env, ago=timedelta(days=1), msg="orig", image_hash="same")
    _cross(env, 3, original)
    repost = _checkin(env, ago=timedelta(minutes=1), msg="repost",
                      caption="these are single arm", image_hash="same")
    _script(env, _swap_result())
    out = _run(env, repost, "these are single arm")
    call = env["calls"][-1]
    assert call["images"] == 1, "the same screenshot must not be shown to the model twice"
    assert {sq["cell_key"] for sq in call["credited_squares"]} == {"arms:3"}
    assert out.status == "applied" and _crossed(env) == {7}


def test_someone_elses_checkin_is_refused(env: dict[str, Any]) -> None:
    sid = dao.insert_submission(
        guild_id=GUILD, event_id=env["event_id"], discord_user_id="someone-else",
        message_id="x1", channel_id="c1", posted_at=NOW.isoformat(), image_path="x.png",
        raw_text=None, extracted_stats={"bingo": True}, status="approved",
    )
    out = _run(env, sid)
    assert out.status == "refused" and "isn't one of yours" in out.message


def test_no_screenshots_yet_is_refused(env: dict[str, Any]) -> None:
    out = _run(env, None, "count my squat")
    assert out.status == "refused"
    assert not env["calls"]


def test_owner_set_squares_are_never_removed(env: dict[str, Any]) -> None:
    anchor = _checkin(env, ago=timedelta(hours=1), msg="m1")
    _cross(env, 3, None)  # owner-set: no submission
    _script(env, _swap_result())
    out = _run(env, anchor)
    assert out.status == "applied"
    assert _crossed(env) == {3, 7}, "the owner-set square must stay"


def test_inactive_event_refuses(env: dict[str, Any]) -> None:
    anchor = _checkin(env, ago=timedelta(hours=1), msg="m1")
    conn = dao.connect()
    conn.execute("UPDATE events SET ends_at = '2001-01-01 00:00:00' WHERE id = ?",
                 (env["event_id"],))
    conn.commit()
    conn.close()
    _script(env, _swap_result())
    assert _run(env, anchor).status == "refused"


def test_swap_is_all_or_nothing(env: dict[str, Any]) -> None:
    anchor = _checkin(env, ago=timedelta(hours=1), msg="m1")
    _cross(env, 3, anchor)
    _cross(env, 5, anchor)
    with pytest.raises(store.SquareConflict):
        store.swap_squares(
            event_id=env["event_id"], user_id=MEMBER,
            remove=[{"card_key": "arms", "cell_index": 3, "allowed_submission_ids": [anchor]}],
            add=[{"card_key": "arms", "cell_index": 5, "task_id": None,
                  "submission_id": anchor, "reason": "x"}],  # already crossed -> conflict
        )
    assert _crossed(env) == {3, 5}
