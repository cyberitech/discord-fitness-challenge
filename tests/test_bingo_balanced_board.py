"""Version 2 (typed) bingo boards: exact type counts per card, Burnout one per column and
Max one per row, deterministic, and the version 1 generator left untouched."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from fcb import config
from fcb.bingo import store
from fcb.bingo.scoring import (
    BOARD_VERSION_BALANCED,
    BOARD_VERSION_SHUFFLE,
    CARD_KEYS,
    CARD_TYPE_QUOTAS,
    GRID_SIZE,
    col_of,
    derive_balanced_board,
    derive_board,
    row_of,
    rules_text,
)
from fcb.db import dao
from test_tool_policy import _copy_schema


def _pool(card_key: str, extra: int = 8) -> list[dict]:
    """A position-ordered pool with more than enough tasks of every type for the card."""
    pool: list[dict] = []
    for kind, count in CARD_TYPE_QUOTAS[card_key].items():
        for i in range(count + extra):
            pool.append({"id": len(pool), "text": f"{kind} {i}", "type": kind})
    return pool


def _board(card_key: str, user: str, event: int = 6) -> list[dict]:
    return derive_balanced_board(event, user, card_key, _pool(card_key), lambda t: t["type"])


def _cells(board: list[dict], kind: str) -> list[int]:
    return [i for i, task in enumerate(board) if task["type"] == kind]


USERS = [str(1000 + n) for n in range(300)]


@pytest.mark.parametrize("card_key", CARD_KEYS)
def test_each_card_has_exact_type_counts_and_no_repeats(card_key: str) -> None:
    for user in USERS:
        board = _board(card_key, user)
        assert len(board) == GRID_SIZE * GRID_SIZE
        assert Counter(t["type"] for t in board) == Counter(CARD_TYPE_QUOTAS[card_key])
        assert len({t["id"] for t in board}) == len(board)


@pytest.mark.parametrize("card_key", [k for k in CARD_KEYS if k != "cardio_conditioning"])
def test_muscle_cards_have_one_burnout_and_one_max_per_row_and_column(card_key: str) -> None:
    for user in USERS:
        board = _board(card_key, user)
        for kind in ("burnout", "max"):
            cells = _cells(board, kind)
            assert sorted(col_of(i) for i in cells) == list(range(GRID_SIZE))
            assert sorted(row_of(i) for i in cells) == list(range(GRID_SIZE))


def test_cardio_card_spreads_five_and_adds_one_extra_anywhere() -> None:
    for user in USERS:
        board = _board("cardio_conditioning", user)
        for kind in ("burnout", "max"):
            cells = _cells(board, kind)
            assert len(cells) == 6
            # Every row and every column has at least one; one line gets the extra.
            assert {col_of(i) for i in cells} == set(range(GRID_SIZE))
            assert {row_of(i) for i in cells} == set(range(GRID_SIZE))


def test_boards_are_deterministic_and_differ_by_event_and_player() -> None:
    assert _board("legs", "42") == _board("legs", "42")
    assert _board("legs", "42") != _board("legs", "43")
    assert _board("legs", "42", event=6) != _board("legs", "42", event=7)


def test_too_few_tasks_of_a_type_is_rejected() -> None:
    pool = [t for t in _pool("back", extra=0) if not (t["type"] == "max" and t["text"] == "max 0")]
    with pytest.raises(ValueError, match="max"):
        derive_balanced_board(6, "1", "back", pool, lambda t: t["type"])


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "test.db"
    _copy_schema(path)
    monkeypatch.setattr(config, "FCB_DB_PATH", path)


def _event(name: str = "Bingo") -> int:
    return dao.create_event(
        guild_id="g1", channel_id="c1", kind="challenge", name=name, prompt="p",
        starts_at="2000-01-01 00:00:00", ends_at="2999-01-01 00:00:00",
        created_by="dev", primary_metric="submission_count",
    )


def _typed_pools() -> dict[str, list[dict]]:
    return {k: [{"text": t["text"], "type": t["type"]} for t in _pool(k)] for k in CARD_KEYS}


def test_new_events_use_the_typed_generator_and_show_types(db: None) -> None:
    event_id = _event()
    store.replace_pool(event_id, _typed_pools())
    assert store.board_version(event_id) == BOARD_VERSION_BALANCED
    board = store.member_board_state(event_id, "42", "Bingo")
    for card in board["cards"]:
        assert card["available"]
        mix = Counter(c["type"] for c in card["cells"])
        assert mix == Counter(CARD_TYPE_QUOTAS[card["card_key"]])


def test_typed_event_rejects_untyped_or_short_pools(db: None) -> None:
    event_id = _event()
    with pytest.raises(ValueError, match="needs a type"):
        store.replace_pool(event_id, {k: [f"task {i}" for i in range(30)] for k in CARD_KEYS})
    pools = _typed_pools()
    pools["core"] = [t for t in pools["core"] if t["type"] != "burnout"]
    with pytest.raises(ValueError, match="burnout"):
        store.replace_pool(event_id, pools)
    with pytest.raises(ValueError, match="unknown task type"):
        store.replace_pool(event_id, {"core": [{"text": "x", "type": "cardio"}]})


def test_version_1_event_keeps_the_original_generator(db: None) -> None:
    event_id = _event()
    store.ensure_config(event_id)
    store.set_board_version(event_id, BOARD_VERSION_SHUFFLE)
    store.replace_pool(event_id, {k: [f"{k} task {i}" for i in range(30)] for k in CARD_KEYS})
    board = store.member_board_state(event_id, "42", "Bingo")
    legs = next(c for c in board["cards"] if c["card_key"] == "legs")
    pool = store.get_pool(event_id)["legs"]
    expected = derive_board(event_id, "42", "legs", pool)
    assert [c["task_id"] for c in legs["cells"]] == [t["id"] for t in expected]
    assert all(c["type"] is None for c in legs["cells"])


def test_board_version_is_locked_once_the_pool_is_frozen(db: None) -> None:
    event_id = _event()
    store.replace_pool(event_id, _typed_pools())
    store.freeze_pool(event_id)
    with pytest.raises(ValueError, match="locked"):
        store.set_board_version(event_id, BOARD_VERSION_SHUFFLE)


def test_rules_text_describes_square_types_only_for_typed_events() -> None:
    typed = rules_text(BOARD_VERSION_BALANCED)
    assert "10 Strength, 5 Finisher, 5 Max, 5 Burnout" in typed
    assert "13 Conditioning, 6 Max, 6 Burnout" in typed
    assert "Burnout" not in rules_text(BOARD_VERSION_SHUFFLE)


def test_version_1_boards_are_unchanged() -> None:
    # Recorded before the version 2 generator was added; November's crossings depend on it.
    assert derive_board(5, "123456789", "legs", list(range(40))) == [
        13, 30, 6, 9, 36, 2, 1, 32, 23, 8, 0, 31, 10, 12, 29, 7, 27, 14, 33, 26, 35, 5, 28, 3, 21,
    ]
    assert derive_board(6, "987654321", "cardio_conditioning", list(range(63))) == [
        41, 15, 2, 6, 55, 57, 51, 53, 40, 42, 49, 52, 62, 20, 46, 22, 11, 59, 33, 37, 60, 56, 3,
        44, 23,
    ]
