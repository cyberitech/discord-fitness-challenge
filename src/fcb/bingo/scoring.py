"""Pure bingo board + scoring engine. No I/O, no database, no AI.

Every function here is deterministic and unit-testable in isolation. The check-in
pipeline, the card renderer, and the status surfaces all depend on this module so the
rules live in exactly one place.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Callable, Sequence, TypeVar

CARD_KEYS: tuple[str, ...] = (
    "chest_shoulders",
    "back",
    "legs",
    "arms",
    "core",
    "cardio_conditioning",
)

CARD_LABELS: dict[str, str] = {
    "chest_shoulders": "Chest & Shoulders",
    "back": "Back",
    "legs": "Legs",
    "arms": "Arms",
    "core": "Core",
    "cardio_conditioning": "Cardio & Conditioning",
}

GRID_SIZE = 5
CELL_COUNT = GRID_SIZE * GRID_SIZE  # 25
BOARD_TASK_COUNT = CELL_COUNT  # 25 drawn from the pool per card


def is_card_key(value: str) -> bool:
    return value in CARD_KEYS


def row_of(cell_index: int) -> int:
    return cell_index // GRID_SIZE


def col_of(cell_index: int) -> int:
    return cell_index % GRID_SIZE


# ---------------------------------------------------------------------------------------
# Deterministic board generation
# ---------------------------------------------------------------------------------------
#
# A player's board is never stored. It is derived at any time from the triple
# (event_id, discord_user_id, card_key) over the event's FROZEN, position-ordered task
# pool. The same inputs always yield the same 25-of-N selection and placement, which is
# why the pool must be locked when the event opens.


def board_seed(event_id: int | str, user_id: str, card_key: str) -> str:
    return f"fcb-bingo:{event_id}:{user_id}:{card_key}"


class _SeededRng:
    """Deterministic uint32 stream seeded by a string, independent of Python's random."""

    def __init__(self, seed: str) -> None:
        self._seed = seed
        self._counter = 0
        self._pool = b""
        self._offset = 0

    def _refill(self) -> None:
        self._pool = hashlib.sha256(f"{self._seed}:{self._counter}".encode()).digest()
        self._counter += 1
        self._offset = 0

    def next_u32(self) -> int:
        if self._offset + 4 > len(self._pool):
            self._refill()
        value = int.from_bytes(self._pool[self._offset : self._offset + 4], "big")
        self._offset += 4
        return value

    def bounded_int(self, bound: int) -> int:
        """Uniform integer in [0, bound) using rejection sampling to avoid modulo bias."""
        if bound <= 1:
            return 0
        limit = (0x1_0000_0000 // bound) * bound
        value = self.next_u32()
        while value >= limit:
            value = self.next_u32()
        return value % bound


T = TypeVar("T")


def derive_board(event_id: int | str, user_id: str, card_key: str, pool: Sequence[T]) -> list[T]:
    """Deterministically select and place BOARD_TASK_COUNT tasks for one card.

    `pool` MUST be ordered by its stable position and hold at least BOARD_TASK_COUNT
    entries. The returned list is indexed by cell (0..24, row = index // 5,
    col = index % 5). One Fisher-Yates shuffle supplies both selection and placement.
    """
    if len(pool) < BOARD_TASK_COUNT:
        raise ValueError(
            f"Bingo card {card_key} needs at least {BOARD_TASK_COUNT} pool tasks, "
            f"received {len(pool)}"
        )
    rng = _SeededRng(board_seed(event_id, user_id, card_key))
    shuffled = list(pool)
    for i in range(len(shuffled) - 1, 0, -1):
        j = rng.bounded_int(i + 1)
        shuffled[i], shuffled[j] = shuffled[j], shuffled[i]
    return shuffled[:BOARD_TASK_COUNT]


# ---------------------------------------------------------------------------------------
# Balanced board generation (board version 2)
# ---------------------------------------------------------------------------------------
#
# Every task in a version 2 pool carries a type. Each card draws a fixed number of
# squares of each type (CARD_TYPE_QUOTAS) and lays the hard ones out evenly:
#   - Burnout: one per column, each in a different row.
#   - Max: one per row, each in a different column, never on a Burnout square.
#   - Max/Burnout squares beyond the first GRID_SIZE (the cardio card has 6 of each)
#     go on random free squares, with no row or column rule.
#   - Every other type fills the remaining squares at random.
# Events created before task types existed stay on ``derive_board`` (version 1), so their
# boards, and the crossings recorded against them, never move.

TASK_TYPES: tuple[str, ...] = ("strength", "conditioning", "finisher", "max", "burnout")

TASK_TYPE_LABELS: dict[str, str] = {
    "strength": "Strength",
    "conditioning": "Conditioning",
    "finisher": "Finisher",
    "max": "Max",
    "burnout": "Burnout",
}


def _muscle_card_quota() -> dict[str, int]:
    return {"strength": 10, "finisher": 5, "max": 5, "burnout": 5}


# Squares of each type on one card. Dict order is the order tasks are drawn in.
CARD_TYPE_QUOTAS: dict[str, dict[str, int]] = {
    "chest_shoulders": _muscle_card_quota(),
    "back": _muscle_card_quota(),
    "legs": _muscle_card_quota(),
    "arms": _muscle_card_quota(),
    "core": _muscle_card_quota(),
    "cardio_conditioning": {"conditioning": 13, "max": 6, "burnout": 6},
}

for _card, _quota in CARD_TYPE_QUOTAS.items():
    if sum(_quota.values()) != CELL_COUNT or not set(_quota) <= set(TASK_TYPES):
        raise RuntimeError(f"bad bingo type quota for {_card}: {_quota}")

# What each type means, for the chat agent's rules text.
TASK_TYPE_DESCRIPTIONS: dict[str, str] = {
    "strength": "a standard sets/reps or volume task",
    "conditioning": "a cardio or conditioning task",
    "finisher": "an intensity technique: drop sets, rest-pause, AMRAP, EMOM, 21s, timed density",
    "max": (
        "heavy work: 7 sets of 3-5 reps at heavy working weight (on the cardio card, "
        "max-effort sprints and heavy carries)"
    ),
    "burnout": "start heavy, go to failure, drop the weight, and repeat until empty",
}

BOARD_VERSION_SHUFFLE = 1  # original generator: any 25 of the pool (``derive_board``)
BOARD_VERSION_BALANCED = 2  # typed generator (``derive_balanced_board``)
BOARD_VERSIONS: tuple[int, ...] = (BOARD_VERSION_SHUFFLE, BOARD_VERSION_BALANCED)


def quota_shortfall(card_key: str, task_types: Sequence[str | None]) -> dict[str, int]:
    """Types a card's pool doesn't have enough of for a version 2 board: {type: missing}.
    Empty when the pool can fill the card."""
    have = {kind: 0 for kind in CARD_TYPE_QUOTAS[card_key]}
    for kind in task_types:
        if kind in have:
            have[kind] += 1
    return {
        kind: count - have[kind]
        for kind, count in CARD_TYPE_QUOTAS[card_key].items()
        if have[kind] < count
    }

# Types spread one per line, placed in this order: (type, "column" | "row").
_SPREAD_TYPES: tuple[tuple[str, str], ...] = (("burnout", "column"), ("max", "row"))
_SPREAD_ATTEMPTS = 100


def _shuffle(rng: _SeededRng, items: list[T]) -> None:
    for i in range(len(items) - 1, 0, -1):
        j = rng.bounded_int(i + 1)
        items[i], items[j] = items[j], items[i]


def _pick(rng: _SeededRng, options: Sequence[int]) -> int:
    return options[rng.bounded_int(len(options))]


def _free_cells(layout: list[str | None]) -> list[int]:
    return [i for i, kind in enumerate(layout) if kind is None]


def _spread(rng: _SeededRng, layout: list[str | None], kind: str, count: int, along: str) -> int:
    """Place up to GRID_SIZE squares of ``kind``, one per column (or row), each in a
    different row (or column), on free squares. Returns how many were placed."""

    def cell(line: int, offset: int) -> int:
        return _cell(offset, line) if along == "column" else _cell(line, offset)

    lines = list(range(GRID_SIZE))
    _shuffle(rng, lines)
    lines = lines[: min(count, GRID_SIZE)]
    for _ in range(_SPREAD_ATTEMPTS):
        picks: list[int] = []
        used: set[int] = set()
        for line in lines:
            options = [
                o for o in range(GRID_SIZE) if o not in used and layout[cell(line, o)] is None
            ]
            if not options:
                break
            offset = _pick(rng, options)
            used.add(offset)
            picks.append(cell(line, offset))
        else:
            for index in picks:
                layout[index] = kind
            return len(picks)
    # Every attempt hit a dead end: keep one per line but drop the cross-line rule.
    for line in lines:
        options = [o for o in range(GRID_SIZE) if layout[cell(line, o)] is None]
        index = cell(line, _pick(rng, options)) if options else _pick(rng, _free_cells(layout))
        layout[index] = kind
    return len(lines)


def _type_layout(rng: _SeededRng, quota: dict[str, int]) -> list[str]:
    """The task type of every cell (0..24) for one card."""
    layout: list[str | None] = [None] * CELL_COUNT
    remaining = dict(quota)
    for kind, along in _SPREAD_TYPES:
        if remaining.get(kind):
            remaining[kind] -= _spread(rng, layout, kind, remaining[kind], along)
    for kind, count in remaining.items():
        for _ in range(count):
            layout[_pick(rng, _free_cells(layout))] = kind
    return [kind for kind in layout if kind is not None]


def derive_balanced_board(
    event_id: int | str,
    user_id: str,
    card_key: str,
    pool: Sequence[T],
    type_of: Callable[[T], str],
) -> list[T]:
    """Deterministically build one version 2 card (see the section comment above).

    ``pool`` MUST be ordered by its stable position. ``type_of`` returns a task's type;
    tasks whose type has no quota on this card are never drawn. The returned list is
    indexed by cell, like ``derive_board``.
    """
    quota = CARD_TYPE_QUOTAS[card_key]
    short = quota_shortfall(card_key, [type_of(item) for item in pool])
    if short:
        raise ValueError(f"Bingo card {card_key} is short of task types: {short} missing")
    by_type: dict[str, list[T]] = {kind: [] for kind in quota}
    for item in pool:
        kind = type_of(item)
        if kind in by_type:
            by_type[kind].append(item)
    rng = _SeededRng(board_seed(event_id, user_id, card_key))
    layout = _type_layout(rng, quota)
    drawn: dict[str, list[T]] = {}
    for kind, count in quota.items():
        tasks = list(by_type[kind])
        _shuffle(rng, tasks)
        drawn[kind] = tasks[:count]
    return [drawn[kind].pop() for kind in layout]


# ---------------------------------------------------------------------------------------
# Pattern geometry + scoring
# ---------------------------------------------------------------------------------------

SQUARE_POINTS = 1  # every crossed square, before any pattern bonus

PATTERN_KEYS: tuple[str, ...] = ("four_corners", "line", "cross", "around_the_world", "blackout")

PATTERN_POINTS: dict[str, int] = {
    "four_corners": 5,
    "line": 10,
    "cross": 20,
    "around_the_world": 35,
    "blackout": 50,
}

PATTERN_LABELS: dict[str, str] = {
    "four_corners": "Four Corners",
    "line": "Line",
    "cross": "Cross",
    "around_the_world": "Around the World",
    "blackout": "Blackout",
}


def _cell(row: int, col: int) -> int:
    return row * GRID_SIZE + col


FOUR_CORNERS = [
    _cell(0, 0),
    _cell(0, GRID_SIZE - 1),
    _cell(GRID_SIZE - 1, 0),
    _cell(GRID_SIZE - 1, GRID_SIZE - 1),
]
_ROWS = [[_cell(r, c) for c in range(GRID_SIZE)] for r in range(GRID_SIZE)]
_COLS = [[_cell(r, c) for r in range(GRID_SIZE)] for c in range(GRID_SIZE)]
_DIAG_MAIN = [_cell(i, i) for i in range(GRID_SIZE)]
_DIAG_ANTI = [_cell(i, GRID_SIZE - 1 - i) for i in range(GRID_SIZE)]
# All straight lines: every row, every column, and both diagonals count as a "line".
LINES = [*_ROWS, *_COLS, _DIAG_MAIN, _DIAG_ANTI]

_CENTER = GRID_SIZE // 2
PLUS = sorted(set(_ROWS[_CENTER]) | set(_COLS[_CENTER]))
X_SHAPE = sorted(set(_DIAG_MAIN) | set(_DIAG_ANTI))
AROUND_THE_WORLD = [
    i
    for i in range(CELL_COUNT)
    if row_of(i) in (0, GRID_SIZE - 1) or col_of(i) in (0, GRID_SIZE - 1)
]
BLACKOUT = list(range(CELL_COUNT))

# Plain-language shape of each pattern, for rules text shown to members and the chat agent.
PATTERN_DESCRIPTIONS: dict[str, str] = {
    "four_corners": "the four corner squares",
    "line": "any full row, column, or diagonal",
    "cross": (
        "the full center row and center column (a plus), or both full diagonals (an X)"
    ),
    "around_the_world": f"all {len(AROUND_THE_WORLD)} squares on the outer edge",
    "blackout": f"all {CELL_COUNT} squares",
}


def _covers(completed: set[int], group: Sequence[int]) -> bool:
    return all(cell in completed for cell in group)


@dataclass
class CardScore:
    pattern: str | None
    points: int  # squares crossed + pattern bonus
    bonus: int = 0  # largest completed pattern bonus (0 if none)
    highlight_cells: list[int] = field(default_factory=list)
    completed_count: int = 0


def score_card(completed: set[int]) -> CardScore:
    """Score one card.

    Every crossed square is worth +1 point. On top of that, the single highest-value
    completed pattern adds a bonus (patterns never stack — only the largest bonus is
    awarded per card). So ``points = squares_crossed + best_pattern_bonus``.
    """
    candidates: list[tuple[str, list[int]]] = []

    if _covers(completed, FOUR_CORNERS):
        candidates.append(("four_corners", list(FOUR_CORNERS)))
    line = next((group for group in LINES if _covers(completed, group)), None)
    if line is not None:
        candidates.append(("line", list(line)))
    # A cross is satisfied by EITHER a plus (center row + center column) OR an X (both
    # diagonals); whichever is complete provides the highlight.
    if _covers(completed, PLUS):
        candidates.append(("cross", list(PLUS)))
    elif _covers(completed, X_SHAPE):
        candidates.append(("cross", list(X_SHAPE)))
    if _covers(completed, AROUND_THE_WORLD):
        candidates.append(("around_the_world", list(AROUND_THE_WORLD)))
    if _covers(completed, BLACKOUT):
        candidates.append(("blackout", list(BLACKOUT)))

    best_pattern: str | None = None
    best_bonus = 0
    best_cells: list[int] = []
    for pattern, cells in candidates:
        bonus = PATTERN_POINTS[pattern]
        if bonus > best_bonus:
            best_pattern, best_bonus, best_cells = pattern, bonus, list(cells)

    return CardScore(
        pattern=best_pattern,
        points=len(completed) * SQUARE_POINTS + best_bonus,
        bonus=best_bonus,
        highlight_cells=best_cells,
        completed_count=len(completed),
    )


@dataclass
class EventScore:
    cards: dict[str, CardScore]
    total: int


def score_event(completed_by_card: dict[str, set[int]]) -> EventScore:
    cards: dict[str, CardScore] = {}
    total = 0
    for key in CARD_KEYS:
        card = score_card(completed_by_card.get(key, set()))
        cards[key] = card
        total += card.points
    return EventScore(cards=cards, total=total)


def card_composition_text() -> str:
    """How many squares of each type a version 2 card has, in plain language."""

    def mix(card_key: str) -> str:
        return ", ".join(
            f"{count} {TASK_TYPE_LABELS[kind]}" for kind, count in CARD_TYPE_QUOTAS[card_key].items()
        )

    muscle = [k for k in CARD_KEYS if CARD_TYPE_QUOTAS[k] == CARD_TYPE_QUOTAS[CARD_KEYS[0]]]
    others = [k for k in CARD_KEYS if k not in muscle]
    parts = [f"{', '.join(CARD_LABELS[k] for k in muscle)}: {mix(muscle[0])} squares each"]
    parts += [f"{CARD_LABELS[k]}: {mix(k)} squares" for k in others]
    return "; ".join(parts)


def rules_text(board_version: int = BOARD_VERSION_SHUFFLE) -> str:
    """The scoring rules in plain language, generated from the constants above.

    Fed to the chat agent so its knowledge of the scoring follows the code: change a
    point value here and the bot's explanation changes with it, no prompt edit needed.
    ``board_version`` is the active event's; version 2 adds the square types.
    """
    types_text = ""
    if board_version == BOARD_VERSION_BALANCED:
        type_lines = "\n".join(
            f"  - {TASK_TYPE_LABELS[kind]}: {TASK_TYPE_DESCRIPTIONS[kind]}."
            for kind in TASK_TYPES
        )
        types_text = (
            "- Every square has a type, shown as a colored label in its corner "
            "(Conditioning squares are labeled CONDITION):\n"
            f"{type_lines}\n"
            f"- Every member's cards have the same mix of types ({card_composition_text()}). "
            "Each card has one Burnout in every column and one Max in every row; the cardio "
            "card's extra Max and Burnout go anywhere.\n"
            "- A square's type does not change its value or how it is checked: every square "
            "scores the same point and is crossed off the same way.\n"
        )
    max_bonus = max(PATTERN_POINTS.values())
    card_max = CELL_COUNT * SQUARE_POINTS + max_bonus
    square_word = "point" if SQUARE_POINTS == 1 else "points"
    pattern_lines = "\n".join(
        f"  - {PATTERN_LABELS[key]} (+{PATTERN_POINTS[key]}): {PATTERN_DESCRIPTIONS[key]}."
        for key in sorted(PATTERN_KEYS, key=lambda k: PATTERN_POINTS[k])
    )
    return (
        "Fitness Bingo scoring rules (authoritative, generated from the scoring code; "
        "they override any scoring wording in the event description):\n"
        f"- Each member has {len(CARD_KEYS)} cards ({', '.join(CARD_LABELS[k] for k in CARD_KEYS)}), "
        f"each a {GRID_SIZE}x{GRID_SIZE} grid of {CELL_COUNT} tasks. Boards differ per member.\n"
        f"{types_text}"
        f"- Every crossed square is worth {SQUARE_POINTS} {square_word}.\n"
        "- Each card also earns a bonus for the single highest-value pattern completed on "
        "it. Bonuses do not stack: only the largest one per card counts.\n"
        f"{pattern_lines}\n"
        f"- Card score = squares crossed x {SQUARE_POINTS} + best pattern bonus "
        f"(max {card_max} per card). Total = sum of all {len(CARD_KEYS)} cards "
        f"(max {card_max * len(CARD_KEYS)}).\n"
        "- One activity in a check-in can cross off only one square.\n"
        "- If a member says which square a workout is for (in the caption, a note in the "
        "screenshot, or a reply) and the reason holds up, that square takes priority, even "
        "if a different choice would cross more squares.\n"
        "- Leaderboard ranks by total points; tied totals share a rank."
    )


# ---------------------------------------------------------------------------------------
# Max-disjoint-assignment solver (check-in resolution)
# ---------------------------------------------------------------------------------------
#
# A single check-in can satisfy several squares, but one specific activity may back at
# most one crossing. Given candidate (square -> justifying activity indices) options,
# choose pairwise-disjoint activity subsets, ranked lexicographically by:
#   1. squares the member validly asked for (``requested``): the player's stated choice
#      wins, even if it means fewer squares overall;
#   2. squares already crossed that a re-check should not take away (``keep``);
#   3. total squares crossed;
#   4. fewest activities consumed, then candidate order, for determinism.

C = TypeVar("C")

MAX_ACTIVITY_INDEX = 255


@dataclass
class AssignmentCandidate:
    cell: object
    activity_indices: list[int]
    confidence: float
    reason: str
    requested: bool = False  # the member asked for this square and the claim was valid
    keep: bool = False  # already crossed; only displaced by a requested square


def _popcount(mask: int) -> int:
    return bin(mask).count("1")


def solve_assignment(
    candidates: Sequence[AssignmentCandidate],
    cell_key: Callable[[object], str],
) -> list[AssignmentCandidate]:
    """Solve the disjoint assignment described above. Several options may target the
    same cell; at most one option per distinct cell is chosen."""
    order: list[str] = []
    by_cell: dict[str, list[tuple[AssignmentCandidate, int]]] = {}
    for candidate in candidates:
        if not candidate.activity_indices:
            continue
        mask = 0
        for index in candidate.activity_indices:
            if index < 0 or index > MAX_ACTIVITY_INDEX:
                raise ValueError(f"Bingo assignment activity index {index} out of range")
            mask |= 1 << index
        key = cell_key(candidate.cell)
        if key not in by_cell:
            by_cell[key] = []
            order.append(key)
        by_cell[key].append((candidate, mask))

    cells = [(key, by_cell[key]) for key in order]
    best_score: tuple[int, int, int] = (-1, -1, -1)
    best_activities = 1 << 62
    best_choices: list[AssignmentCandidate] = []
    chosen: list[AssignmentCandidate] = []

    def dfs(position: int, used: int, score: tuple[int, int, int], activities: int) -> None:
        nonlocal best_score, best_activities, best_choices
        remaining = len(cells) - position
        # Each remaining cell adds at most 1 to every component, so this bounds anything
        # reachable from here; prune when even that can't reach the best found.
        if tuple(v + remaining for v in score) < best_score:
            return
        if position == len(cells):
            if score > best_score or (score == best_score and activities < best_activities):
                best_score, best_activities, best_choices = score, activities, list(chosen)
            return
        _key, options = cells[position]
        for candidate, mask in options:
            if mask & used:
                continue
            chosen.append(candidate)
            dfs(
                position + 1,
                used | mask,
                (
                    score[0] + int(candidate.requested),
                    score[1] + int(candidate.keep),
                    score[2] + 1,
                ),
                activities + _popcount(mask),
            )
            chosen.pop()
        dfs(position + 1, used, score, activities)

    dfs(0, 0, (0, 0, 0), 0)
    return best_choices
