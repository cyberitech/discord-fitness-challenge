"""Seed a fitness-bingo challenge: create (or reuse) a challenge event, mark it bingo,
and load its six card task pools from an activities JSON file.

Usage:
    uv run python scripts/seed_bingo.py \
        --guild 1541521807511912528 --channel 1542005976389910619 \
        --name "December Fitness BINGO!" --starts "2026-12-01 08:00:00" \
        --ends "2027-01-01 07:59:59" --activities data/bingo_activities.json

Times are UTC (08:00 UTC is midnight in Los Angeles during standard time).

The activities file is a list of ``{"theme": ..., "routines": [{"name", "type"}, ...]}``,
one entry per card theme. Every task needs a type from ``scoring.TASK_TYPES``, and each
card needs enough tasks of each type for its quota (``scoring.CARD_TYPE_QUOTAS``).
The event uses the typed, balanced board generator (board version 2).

Idempotent: re-running with the same guild+name reuses the existing bingo event and
replaces its pools (allowed until the pool is frozen on first check-in).
"""

from __future__ import annotations

import argparse
import json
import sys

sys.path.insert(0, "src")

from fcb import config  # noqa: E402
from fcb.bingo import store as bingo_store  # noqa: E402
from fcb.bingo.scoring import (  # noqa: E402
    BOARD_VERSION_BALANCED,
    CARD_KEYS,
    TASK_TYPES,
    card_composition_text,
    quota_shortfall,
)
from fcb.db import dao  # noqa: E402

THEME_TO_CARD = {
    "upper body push": "chest_shoulders",
    "back": "back",
    "lower body": "legs",
    "arms": "arms",
    "core": "core",
    "cardio and conditioning": "cardio_conditioning",
}

BINGO_PROMPT = (
    "Fitness Bingo: a six-card board of single-session tasks across Chest & Shoulders, "
    "Back, Legs, Arms, Core, and Cardio & Conditioning. Every player's cards have the same "
    f"mix of square types ({card_composition_text()}), with the hardest squares spread "
    "across every row and column. Post workout screenshots to cross off matching squares. "
    "Every square scores 1 point, and patterns earn bonuses."
)


def load_activities(path: str) -> dict[str, list[dict[str, str]]]:
    """Read and validate an activities file into ``{card_key: [{"text", "type"}]}``."""
    with open(path) as f:
        groups = json.load(f)
    tasks_by_card: dict[str, list[dict[str, str]]] = {card: [] for card in CARD_KEYS}
    problems: list[str] = []
    for group in groups:
        card = THEME_TO_CARD.get(str(group["theme"]).strip().lower())
        if not card:
            raise SystemExit(f"Unmapped theme: {group['theme']!r}")
        for routine in group["routines"]:
            if not isinstance(routine, dict):
                problems.append(f"{group['theme']}: {routine!r} needs a name and a type")
                continue
            text = str(routine.get("name", "")).strip()
            kind = str(routine.get("type", "")).strip().lower()
            if not text:
                continue
            if kind not in TASK_TYPES:
                problems.append(f"{group['theme']}: {text!r} has unknown type {kind!r}")
                continue
            tasks_by_card[card].append({"text": text, "type": kind})
    for card, tasks in tasks_by_card.items():
        short = quota_shortfall(card, [t["type"] for t in tasks])
        if short:
            problems.append(f"Card {card} is short of task types: {short} missing")
    if problems:
        raise SystemExit("Activities file problems:\n  " + "\n  ".join(problems))
    return tasks_by_card


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--guild", required=True)
    parser.add_argument("--channel", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--starts", required=True)
    parser.add_argument("--ends", required=True)
    parser.add_argument("--activities", required=True)
    args = parser.parse_args()

    dao.apply_migrations()
    tasks_by_card = load_activities(args.activities)

    # Reuse an existing bingo event with the same guild+name, else create one.
    conn = dao.connect()
    try:
        row = conn.execute(
            "SELECT e.id FROM events e JOIN bingo_config bc ON bc.event_id = e.id "
            "WHERE e.guild_id = ? AND e.name = ?",
            (args.guild, args.name),
        ).fetchone()
        event_id = int(row["id"]) if row else None
    finally:
        conn.close()

    if event_id is None:
        event_id = dao.create_event(
            guild_id=args.guild,
            channel_id=args.channel,
            kind="challenge",
            name=args.name,
            prompt=BINGO_PROMPT,
            starts_at=args.starts,
            ends_at=args.ends,
            created_by=config.FCB_DEVELOPER_USER_ID,
            primary_metric="submission_count",
        )
        bingo_store.ensure_config(event_id)
        print(f"created bingo event id={event_id}")
    else:
        print(f"reusing bingo event id={event_id} (dates and description left as they are)")

    if bingo_store.pool_frozen_at(event_id):
        raise SystemExit(f"event {event_id} pool is frozen; cannot reseed")
    bingo_store.set_board_version(event_id, BOARD_VERSION_BALANCED)
    counts = bingo_store.replace_pool(event_id, tasks_by_card)
    print("pools:", counts)
    print("done")


if __name__ == "__main__":
    main()
