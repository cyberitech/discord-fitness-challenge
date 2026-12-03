"""How a bingo post's images are sorted before the check-in: copies of another member's
screenshot are turned away, the member's own reposts become a regrade, and near-matches
(similar-looking app screens) are let through."""

from __future__ import annotations

from typing import Any

from fcb.bot.client import _classify_image_matches

ME, THEM = "111", "222"


def _saved(*images: tuple[str, bytes]) -> list[dict[str, Any]]:
    return [{"hash": h, "bytes": b} for h, b in images]


def _match(h: str, user: str, path: str, *, sub: int = 1, status: str = "approved") -> dict:
    return {"hash": h, "discord_user_id": user, "image_path": path, "submission_id": sub,
            "status": status}


FILES = {"theirs.png": b"their screenshot", "mine.png": b"my screenshot"}


def _classify(saved: list[dict[str, Any]], matches: list[dict]) -> Any:
    return _classify_image_matches(ME, saved, matches, FILES.get)


def test_new_image_passes() -> None:
    assert _classify(_saved(("h1", b"new")), []) == ([], False, [])


def test_own_repost_is_a_regrade_even_if_rejected_before() -> None:
    blocked, repost, near = _classify(
        _saved(("h1", b"my screenshot")), [_match("h1", ME, "mine.png", status="rejected")]
    )
    assert (blocked, repost, near) == ([], True, [])


def test_exact_copy_of_someone_elses_screenshot_is_blocked() -> None:
    m = _match("h1", THEM, "theirs.png", sub=7)
    blocked, repost, near = _classify(_saved(("x", b"new"), ("h1", b"their screenshot")), [m])
    assert blocked == [(1, m)] and not repost and near == []


def test_lookalike_of_someone_elses_screenshot_is_allowed() -> None:
    m = _match("h1", THEM, "theirs.png")
    blocked, repost, near = _classify(_saved(("h1", b"a different workout, same app")), [m])
    assert blocked == [] and not repost and near == [(0, m)]


def test_someone_elses_unapproved_screenshot_is_not_a_duplicate() -> None:
    m = _match("h1", THEM, "theirs.png", status="rejected")
    assert _classify(_saved(("h1", b"their screenshot")), [m]) == ([], False, [])
