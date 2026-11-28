"""Bingo assignment solver: one activity backs one square, and the member's valid
request wins over a choice that would cross more squares."""

from __future__ import annotations

from fcb.bingo.scoring import AssignmentCandidate, solve_assignment


def _c(
    cell: str, acts: list[int], *, requested: bool = False, keep: bool = False
) -> AssignmentCandidate:
    return AssignmentCandidate(cell, acts, 1.0, "", requested=requested, keep=keep)


def _solve(*cands: AssignmentCandidate) -> set[str]:
    return {str(c.cell) for c in solve_assignment(cands, lambda c: str(c))}


def test_most_squares_without_a_request() -> None:
    # extension(0), pulldown(1), diamond pushups(2); combo needs all three.
    assert _solve(_c("combo", [0, 1, 2]), _c("ext", [0]), _c("diamond", [2])) == {"ext", "diamond"}


def test_fewest_activities_breaks_a_tie() -> None:
    assert _solve(_c("combo", [0, 1, 2]), _c("diamond", [2])) == {"diamond"}


def test_valid_request_beats_more_squares() -> None:
    got = _solve(_c("combo", [0, 1, 2], requested=True), _c("ext", [0]), _c("diamond", [2]))
    assert got == {"combo"}


def test_request_still_fills_remaining_activities() -> None:
    got = _solve(_c("combo", [0, 1], requested=True), _c("ext", [0]), _c("run", [3]))
    assert got == {"combo", "run"}


def test_keep_beats_a_rearrangement_for_more_squares() -> None:
    # The already-crossed square stays unless a requested square needs its activity.
    got = _solve(_c("old", [0, 1], keep=True), _c("a", [0]), _c("b", [1]))
    assert got == {"old"}


def test_request_displaces_a_kept_square() -> None:
    got = _solve(_c("old", [2], keep=True), _c("combo", [0, 1, 2], requested=True))
    assert got == {"combo"}


def test_activities_never_shared() -> None:
    got = solve_assignment(
        [_c("a", [0, 1]), _c("b", [1, 2]), _c("c", [2, 3]), _c("d", [3])], lambda c: str(c)
    )
    used = [i for c in got for i in c.activity_indices]
    assert len(used) == len(set(used))
    # Two squares is the most possible; a+d and b+d both use 3 activities, and the
    # first in candidate order wins the tie.
    assert {str(c.cell) for c in got} == {"a", "d"}


def test_large_activity_indices_are_allowed() -> None:
    # Multi-post evidence windows can list more than 31 activities.
    assert _solve(_c("x", [40]), _c("y", [100])) == {"x", "y"}
