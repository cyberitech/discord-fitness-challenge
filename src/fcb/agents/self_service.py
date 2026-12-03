"""Chat tools that let a member regrade their OWN bingo check-ins.

These are the only member tools that write. Their reach is fixed in code when they are
built, not by anything the model passes:

- ``invoker_id`` is the Discord id of the person who sent the @-mention. Only their own
  check-ins and squares are re-checked and changed.
- ``anchor_submission_id`` is the check-in the bot found by walking that message's
  Discord reply chain (``FCBClient._linked_bingo_checkin``), or None. It only decides
  which check-in is looked at first; without one, all their check-ins are re-checked.
- ``member_message`` is the invoker's own words, passed to the matcher alongside the
  model's reading of them.

The regrade itself is judged against the screenshots by ``fcb.bingo.correction``.
"""

from __future__ import annotations

from typing import Any

from strands import tool

from fcb.agents.chat_effects import ChatEffects
from fcb.bingo import correction


def build_self_service_tools(
    guild_id: str,
    invoker_id: str,
    effects: ChatEffects,
    *,
    anchor_submission_id: int | None,
    member_message: str,
    invoker_display_name: str = "",
) -> list[Any]:
    """Create the self-service tools bound to this invoker (and their linked check-in)."""

    def _after(outcome: correction.CorrectionOutcome) -> str:
        if outcome.status == "applied":
            effects.add_card(invoker_id, invoker_display_name or "you")
        return outcome.for_agent()

    @tool
    def correct_bingo_checkin(request: str) -> str:
        """Regrade the asking member's OWN bingo check-ins: cross a square the bot missed,
        or move a square to the one they say it should be. Re-checks the screenshots they
        already posted for this challenge, gives them the benefit of the doubt, and either
        applies the change or explains why it doesn't count.

        Args:
            request: Your precise reading of what they want: the square to cross, the
                square to uncross (if any), and their reason, in their terms.
        """
        return _after(
            correction.correct_checkin(
                guild_id=guild_id,
                user_id=invoker_id,
                anchor_submission_id=anchor_submission_id,
                member_message=member_message,
                interpretation=request,
            )
        )

    @tool
    def undo_bingo_correction() -> str:
        """Undo the asking member's most recent regrade, restoring the squares they had
        before. Use when they say the change wasn't what they wanted."""
        return _after(correction.undo_last_correction(guild_id=guild_id, user_id=invoker_id))

    return [correct_bingo_checkin, undo_bingo_correction]
