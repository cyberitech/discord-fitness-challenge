"""discord.py client for FCB.

Owns the gateway connection. The bot is multi-guild: it processes
messages from every guild it's a member of. Per-guild settings —
channel binding, announce roles, voice persona, behavior toggles — are
read through ``runtime_config`` scoped by ``message.guild.id``.
"""

import asyncio
import hashlib
import io
import json
import logging
import re
import time
import traceback
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import discord
import imagehash
from discord import app_commands
from discord.ext import tasks
from PIL import Image
from strands.types.exceptions import MaxTokensReachedException

from fcb import config, imaging, runtime_config
from fcb.agents import owner as owner_agent
from fcb.agents import router, vision, voice
from fcb.agents.chat_effects import ChatEffects, ProposedChange
from fcb.agents.vision import WorkoutStats
from fcb.bingo import card_image as bingo_card
from fcb.bingo import correction
from fcb.bingo import matching as bingo_matching
from fcb.bingo import scoring as bingo_scoring
from fcb.bingo import store as bingo_store
from fcb.db import dao

logger = logging.getLogger(__name__)


def _intents() -> discord.Intents:
    """Return the exact set of intents declared in steering/discord.md."""
    intents = discord.Intents.none()
    intents.guilds = True
    intents.guild_messages = True
    intents.message_content = True
    intents.members = True
    return intents


def _serialize_attachment(a: discord.Attachment) -> dict[str, object]:
    return {
        "filename": a.filename,
        "content_type": a.content_type,
        "size": a.size,
    }


def _image_format(attachment: discord.Attachment) -> str | None:
    """Map a Discord attachment to a Strands image format, or None if not an image."""
    ct = (attachment.content_type or "").lower()
    if ct == "image/png":
        return "png"
    if ct in ("image/jpeg", "image/jpg"):
        return "jpeg"
    if ct == "image/gif":
        return "gif"
    if ct == "image/webp":
        return "webp"
    ext = attachment.filename.rsplit(".", 1)[-1].lower() if "." in attachment.filename else ""
    if ext == "png":
        return "png"
    if ext in ("jpg", "jpeg"):
        return "jpeg"
    if ext == "gif":
        return "gif"
    if ext == "webp":
        return "webp"
    return None


# Image helpers live in fcb.imaging; these aliases keep the existing call sites.
_MAX_IMAGE_BYTES = imaging.MAX_IMAGE_BYTES
_sniff_image_format = imaging.sniff_image_format
_STORED_IMAGE_FORMATS = imaging.STORED_IMAGE_FORMATS
_downsize_image = imaging.downsize_image


def _phash(image_bytes: bytes) -> str:
    """Compute a perceptual hash of an image.

    Uses ``imagehash.phash`` (16x16 DCT hash by default). Two visually
    similar images produce the same or near-identical hashes even across
    re-encoding — good for catching a user re-uploading the same
    screenshot at a different quality.

    Returns the hex string form so it can be stored as-is in SQLite.
    """
    img = Image.open(io.BytesIO(image_bytes))
    return str(imagehash.phash(img))


_METRIC_LABELS = {
    "submission_count": "workouts logged",
    "duration_seconds": "total time",
    "distance_miles": "total distance",
    "elevation_gain_feet": "total elevation gain",
    "calories": "total calories",
    "reps": "total reps",
    "volume_lb": "total volume (lb-reps)",
}


class _UserCooldowns:
    """Per-(guild, user) in-memory cooldown. Restart-safe.

    ``cooldown_supplier`` receives the guild_id on every check so per-
    guild cooldown settings take effect on the next invocation without
    a restart.
    """

    def __init__(self, cooldown_supplier: "Callable[[str], float]") -> None:
        self._cooldown_supplier = cooldown_supplier
        self._last: dict[tuple[str, str], float] = {}

    def check_and_stamp(self, guild_id: str, user_id: str) -> float | None:
        """Return seconds remaining if rate-limited; else stamp and return None."""
        cooldown = float(self._cooldown_supplier(guild_id))
        now = time.monotonic()
        key = (guild_id, user_id)
        last = self._last.get(key)
        if last is not None and now - last < cooldown:
            return cooldown - (now - last)
        self._last[key] = now
        return None


def _format_metric_label(metric: str) -> str:
    return _METRIC_LABELS.get(metric, metric)


def _format_metric_value(metric: str, value: float) -> str:
    if metric == "submission_count":
        return f"{int(value)} workouts"
    if metric == "duration_seconds":
        return f"{int(round(value / 60))} min"
    if metric == "distance_miles":
        return f"{value:.2f} mi"
    if metric == "elevation_gain_feet":
        return f"{int(round(value)):,} ft"
    if metric in ("calories", "reps"):
        return f"{int(value):,} {metric}"
    if metric == "volume_lb":
        return f"{int(round(value)):,} lb-reps"
    return f"{value:g}"


def _announce_role_prefix(guild_id: str) -> str:
    """Space-terminated role-mention prefix for this guild, or empty when none."""
    role_ids = runtime_config.announce_role_ids(guild_id)
    if not role_ids:
        return ""
    return " ".join(f"<@&{r}>" for r in role_ids) + " "


async def _notify_rate_limited_privately(
    message: discord.Message, remaining_seconds: float
) -> None:
    """Tell the user they hit the cooldown without cluttering the channel.

    Prefers a DM (fully private). Falls back to a ⏱️ reaction on their
    message if their DMs are closed to the bot. Silent no-op if both
    fail — we'd rather the user notice nothing than post publicly.
    """
    text = (
        f"Slow down — try again in {int(remaining_seconds) + 1}s. "
        "Rate limit for the fitness bot."
    )
    try:
        await message.author.send(text)
        return
    except discord.Forbidden:
        pass
    except discord.HTTPException as e:
        logger.warning(f"DM rate-limit notice failed for {message.author}: {e}")

    try:
        await message.add_reaction("⏱️")
    except (discord.Forbidden, discord.HTTPException):
        pass


def _parse_ts(value: str | None) -> datetime | None:
    """Parse a stored timestamp string into an aware UTC datetime.

    Accepts both SQLite's 'YYYY-MM-DD HH:MM:SS' and ISO-format
    'YYYY-MM-DDTHH:MM:SS...' strings that our tables mix.
    """
    if not value:
        return None
    normalized = value.replace("T", " ")[:19]
    try:
        return datetime.strptime(normalized, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _humanize_ago(iso_ts: str) -> str:
    """Turn a stored ISO timestamp into 'X hours ago' / 'X days ago'."""
    try:
        # Stored timestamps may be either 'YYYY-MM-DD HH:MM:SS' (CURRENT_TIMESTAMP)
        # or 'YYYY-MM-DDTHH:MM:SS...' (message.created_at.isoformat()).
        normalized = iso_ts.replace("T", " ")[:19]
        posted = datetime.strptime(normalized, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return iso_ts
    delta = datetime.now(timezone.utc) - posted
    seconds = int(delta.total_seconds())
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    days = seconds // 86400
    return f"{days}d ago"


def _summarize_totals(totals: dict[str, object]) -> str:
    """Render aggregated totals into a single one-liner."""
    parts: list[str] = []
    if "duration_seconds" in totals:
        minutes = int(round(float(totals["duration_seconds"]) / 60))
        parts.append(f"{minutes} min")
    if "distance_miles" in totals:
        parts.append(f"{float(totals['distance_miles']):.2f} mi")
    if "elevation_gain_feet" in totals:
        parts.append(f"{int(round(float(totals['elevation_gain_feet']))):,} ft")
    if "calories" in totals:
        parts.append(f"{int(totals['calories'])} cal")
    if "reps" in totals:
        parts.append(f"{int(totals['reps'])} reps")
    if "sets" in totals:
        parts.append(f"{int(totals['sets'])} sets")
    if "heart_rate_avg_bpm" in totals:
        parts.append(f"avg HR {int(totals['heart_rate_avg_bpm'])}")
    if "weight_lb_max" in totals:
        parts.append(f"max {float(totals['weight_lb_max']):g} lb")
    return " · ".join(parts) if parts else "no stats yet"


def _summarize_stats(stats: WorkoutStats) -> str:
    """Build a short human line like 'treadmill · 42 min · 3.10 mi · 1,240 ft elevation'."""
    parts: list[str] = []
    if stats.workout_type:
        parts.append(stats.workout_type)
    if stats.duration_seconds is not None:
        minutes = int(round(stats.duration_seconds / 60))
        parts.append(f"{minutes} min")
    if stats.distance_miles is not None:
        parts.append(f"{stats.distance_miles:.2f} mi")
    if stats.elevation_gain_feet is not None:
        parts.append(f"{int(round(stats.elevation_gain_feet)):,} ft elevation")
    if stats.calories is not None:
        parts.append(f"{stats.calories} cal")
    if stats.heart_rate_avg_bpm is not None:
        parts.append(f"HR {stats.heart_rate_avg_bpm}")
    if stats.reps is not None:
        parts.append(f"{stats.reps} reps")
    if stats.weight_lb is not None:
        parts.append(f"{stats.weight_lb:g} lb")
    if stats.sets is not None:
        parts.append(f"{stats.sets} sets")
    for k, v in (stats.extras or {}).items():
        parts.append(f"{k}: {v}")
    if not parts:
        return "no stats extracted"
    return " · ".join(parts)


def _summarize_event_credits(
    approved: list[dict[str, Any]], events_by_id: dict[int, dict[str, Any]]
) -> str:
    """Render every credited event deterministically for a Discord footer."""

    def event_names(record: dict[str, Any]) -> str:
        names: list[str] = []
        event_ids = record["matched_event_ids"]
        for index, event_id in enumerate(event_ids):
            event = events_by_id.get(event_id)
            raw_name = str(event["name"]) if event else f"event #{event_id}"
            safe_name = discord.utils.escape_mentions(discord.utils.escape_markdown(raw_name))
            if len(event_ids) > 1 and index == 0:
                safe_name += " (primary)"
            names.append(safe_name)
        return ", ".join(names)

    if len(approved) == 1:
        return f"Counts toward: {event_names(approved[0])}"
    return " · ".join(f"#{record['submission_id']}: {event_names(record)}" for record in approved)


_DISCORD_MESSAGE_LIMIT = 2000  # Discord's per-message content cap for bots


def _split_for_discord(text: str, limit: int = _DISCORD_MESSAGE_LIMIT) -> list[str]:
    """Split text into chunks that each fit in one Discord message.

    Breaks on newlines where possible, falls back to the last space (or a
    hard cut) for single lines longer than the limit, and closes/reopens
    ``` code fences across chunk boundaries so each message renders cleanly.
    """
    if len(text) <= limit:
        return [text]
    # Reserve room for a closing "\n```" and a reopening "```\n".
    budget = limit - 8
    lines: list[str] = []
    for line in text.split("\n"):
        while len(line) > budget:
            cut = line.rfind(" ", 0, budget)
            if cut <= 0:
                cut = budget
            lines.append(line[:cut])
            line = line[cut:].lstrip(" ")
        lines.append(line)

    chunks: list[str] = []
    current: list[str] = []
    size = 0
    in_fence = False
    for line in lines:
        added = len(line) + (1 if current else 0)
        if current and size + added > budget:
            body = "\n".join(current)
            if in_fence:
                body += "\n```"
            chunks.append(body)
            current = ["```"] if in_fence else []
            size = 3 if in_fence else 0
            added = len(line) + (1 if current else 0)
        current.append(line)
        size += added
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
    if current:
        chunks.append("\n".join(current))
    return [c for c in chunks if c.strip()]


def _bingo_checkin_outcome(
    needs_clarification: bool, clarification_question: str | None, any_matched: bool
) -> tuple[str | None, str]:
    """Decide whether a bingo check-in asks the member a question, and its status.

    Returns ``(question_to_ask, status)``. A question is only asked when nothing was
    matched: if the check-in already earns squares, asking reads as if those points were
    in doubt, and the answer can't change them. ``pending`` is used only while a question
    is actually open, so a check-in never sits pending with nothing to answer.
    """
    question = (clarification_question or "").strip()
    if any_matched:
        return None, "approved"
    if needs_clarification and question:
        return question, "pending"
    return None, "rejected"


def _bingo_claim_note(result: Any, open_by_key: dict[str, dict[str, Any]]) -> str:
    """Footer explaining squares the member asked for that weren't counted, or ''."""
    lines = []
    for claim in getattr(result, "claims", []):
        if claim.accepted:
            continue
        square = open_by_key.get(claim.cell_key or "")
        target = (
            f"{bingo_scoring.CARD_LABELS[square['card_key']]} \u2014 {square['task']}"
            if square
            else "the square you asked for"
        )
        lines.append(f"\n-# Didn\u2019t count {target}: {claim.reason}")
    if lines:
        lines.append(
            "\n-# If you think that\u2019s wrong, reply to this message, mention me, and "
            "tell me why."
        )
    return "".join(lines)


def _read_stored_bytes(rel_path: str) -> bytes | None:
    """Raw bytes of a saved screenshot (repo-relative path), or None if it's gone."""
    path = config.REPO_ROOT / rel_path
    try:
        return path.read_bytes()
    except OSError:
        return None


def _classify_image_matches(
    author_id: str,
    saved: list[dict[str, Any]],
    matches: list[dict[str, Any]],
    read_bytes: Callable[[str], bytes | None],
) -> tuple[list[tuple[int, dict[str, Any]]], bool, list[tuple[int, dict[str, Any]]]]:
    """Sort a bingo post's images by what they match (see ``dao.find_image_matches``).

    Returns ``(blocked, repost, near)``:
    - ``blocked``: images that are byte-for-byte copies of another member's approved
      screenshot, as ``(image index, match)``.
    - ``repost``: True if any image matches one of the author's own earlier screenshots.
    - ``near``: images whose fingerprint matches another member's screenshot but whose
      file differs (often just a similar-looking app screen); these are allowed.
    """
    blocked: list[tuple[int, dict[str, Any]]] = []
    near: list[tuple[int, dict[str, Any]]] = []
    repost = False
    for i, image in enumerate(saved):
        same = [m for m in matches if m["hash"] == image["hash"]]
        if any(str(m["discord_user_id"]) == author_id for m in same):
            repost = True
            continue
        others = [m for m in same if m.get("status") == "approved"]
        if not others:
            continue
        digest = hashlib.sha256(image["bytes"]).digest()
        copy = next(
            (
                m
                for m in others
                if (data := read_bytes(str(m["image_path"]))) is not None
                and hashlib.sha256(data).digest() == digest
            ),
            None,
        )
        if copy is not None:
            blocked.append((i, copy))
        else:
            near.append((i, others[0]))
    return blocked, repost, near


def _submission_link(row: dict[str, Any]) -> str:
    """Discord link to a submission's message, or its dashboard page as a fallback."""
    if row.get("guild_id") and row.get("channel_id") and row.get("message_id"):
        message_id = str(row["message_id"]).split("_", 1)[0]
        return f"https://discord.com/channels/{row['guild_id']}/{row['channel_id']}/{message_id}"
    return f"{config.FCB_PUBLIC_BASE_URL}/submissions/{row['submission_id']}"


def _new_patterns(board_before: dict[str, Any], board_after: dict[str, Any]) -> list[str]:
    """Cards whose pattern bonus went up between two board states, as display text."""
    before_bonus = {c["card_key"]: c.get("bonus", 0) for c in board_before["cards"]}
    return [
        f"{c['label']}: {bingo_scoring.PATTERN_LABELS[c['pattern']]} (+{c.get('bonus', 0)})"
        for c in board_after["cards"]
        if c["pattern"] and c.get("bonus", 0) > before_bonus.get(c["card_key"], 0)
    ]


def _format_bingo_leaderboard(event_name: str, rows: list[dict[str, Any]]) -> str:
    lines = [f"**{event_name} \u2014 leaderboard**", "-# ranked by bingo points"]
    if not rows:
        lines.append("_No points scored yet._")
    medals = {1: "\U0001f947", 2: "\U0001f948", 3: "\U0001f949"}
    for r in rows[:10]:
        mark = medals.get(r["rank"], f"`{r['rank']:>2}.`")
        lines.append(f"{mark} **{r['name']}** \u2014 {r['total']} pts")
    return "\n".join(lines)


_CONFIRM_TIMEOUT_SECONDS = 15 * 60

# How far up a Discord reply chain to look for the member's check-in.
_REPLY_CHAIN_MAX_HOPS = 8


class _OwnerConfirmView(discord.ui.View):
    """Confirm/Cancel buttons for owner changes proposed in chat.

    Changes are applied only when the owner (by Discord id, from the button
    interaction) presses Confirm. Anyone else pressing a button is refused privately.
    State is in memory, so pending confirmations expire on timeout or bot restart.
    """

    def __init__(self, *, guild_id: str, owner_id: str, changes: list[ProposedChange]) -> None:
        super().__init__(timeout=_CONFIRM_TIMEOUT_SECONDS)
        self.guild_id = guild_id
        self.owner_id = owner_id
        self.changes = list(changes)
        self.message: discord.Message | None = None
        self._done = False
        self._lock = asyncio.Lock()

    def prompt_text(self) -> str:
        lines = ["**Pending changes \u2014 Mochi, confirm to apply:**"]
        lines += [f"{i}. {c.summary}" for i, c in enumerate(self.changes, 1)]
        lines.append("-# Expires in 15 minutes. Only Mochi can confirm.")
        return "\n".join(lines)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        uid = str(interaction.user.id)
        if uid == self.owner_id and owner_agent.is_owner(uid):
            return True
        await interaction.response.send_message("Only Mochi can confirm this.", ephemeral=True)
        await asyncio.to_thread(
            dao.record_event,
            level="WARNING",
            category="tool.denied",
            message="non-owner pressed an owner confirm button",
            actor=uid,
            guild_id=self.guild_id,
            context={"proposals": [c.summary for c in self.changes]},
        )
        return False

    async def _finish(self, interaction: discord.Interaction, body: str) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        if interaction.response.is_done():
            await interaction.edit_original_response(
                content=body, view=self, allowed_mentions=discord.AllowedMentions.none()
            )
        else:
            await interaction.response.edit_message(
                content=body, view=self, allowed_mentions=discord.AllowedMentions.none()
            )
        self.stop()

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.success)
    async def confirm(
        self, interaction: discord.Interaction, button: discord.ui.Button["_OwnerConfirmView"]
    ) -> None:
        async with self._lock:
            if self._done:
                return
            self._done = True
            await interaction.response.defer()
            actor_id = str(interaction.user.id)
            results: list[str] = []
            for change in self.changes:
                try:
                    results.append(
                        await asyncio.to_thread(
                            owner_agent.apply_change,
                            change,
                            guild_id=self.guild_id,
                            actor_id=actor_id,
                        )
                    )
                except Exception as e:
                    logger.error(traceback.format_exc())
                    results.append(f"Failed: {change.summary} ({e})")
            body = "**Applied:**\n" + "\n".join(f"{i}. {r}" for i, r in enumerate(results, 1))
            await self._finish(interaction, body)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(
        self, interaction: discord.Interaction, button: discord.ui.Button["_OwnerConfirmView"]
    ) -> None:
        async with self._lock:
            if self._done:
                return
            self._done = True
            await self._finish(interaction, "~~" + self.prompt_text() + "~~\nCancelled.")

    async def on_timeout(self) -> None:
        if self._done or self.message is None:
            return
        self._done = True
        try:
            await self.message.edit(
                content="~~" + self.prompt_text() + "~~\nExpired, nothing was changed.",
                view=None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            logger.warning("could not mark owner confirm prompt as expired")


class FCBClient(discord.Client):
    """Gateway client bound to one guild and one channel."""

    def __init__(self, *, intents: discord.Intents) -> None:
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        # Shared cooldown for LLM-invoking commands (/describe, /debug).
        # Reads runtime_config on every check so admin edits apply live.
        self._llm_cooldown = _UserCooldowns(runtime_config.command_cooldown_seconds)
        self._register_commands()

    async def _guild_id_or_reject(
        self, interaction: discord.Interaction, ephemeral: bool = True
    ) -> str | None:
        """Return interaction.guild_id as str, or reject with an ephemeral message.

        DMs (guild_id is None) get told the bot only works in servers.
        Guilds where the bot isn't registered yet also get rejected so we
        don't accidentally serve stale state before on_ready finishes.
        """
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "This bot only works inside a server.", ephemeral=ephemeral
            )
            return None
        return str(interaction.guild_id)

    async def _wrong_channel_reject(self, interaction: discord.Interaction, guild_id: str) -> bool:
        """Reject if interaction isn't in the guild's bound channel.

        Returns True when rejection was sent (caller should return
        immediately). False means the channel matches and the caller
        should proceed.
        """
        bound = runtime_config.channel_id(guild_id)
        if bound is None:
            await interaction.response.send_message(
                "This server hasn't picked a bot channel yet. An admin can "
                "set one on the dashboard.",
                ephemeral=True,
            )
            return True
        if str(interaction.channel_id) != bound:
            await interaction.response.send_message(
                f"This bot only responds in <#{bound}>.", ephemeral=True
            )
            return True
        return False

    def _register_commands(self) -> None:
        """Attach globally-synced slash commands to the tree.

        Commands are synced globally (see setup_hook) so any guild the
        bot joins gets them without a per-guild round-trip. Each
        handler derives the guild it's serving from interaction.guild_id
        and reads per-guild settings from that context.
        """

        @self.tree.command(
            name="ping",
            description="Health check — replies with a status message.",
        )
        async def ping(interaction: discord.Interaction) -> None:
            guild_id = await self._guild_id_or_reject(interaction)
            if guild_id is None:
                return
            if await self._wrong_channel_reject(interaction, guild_id):
                return
            logger.info(f"/ping from {interaction.user}")
            await asyncio.to_thread(
                dao.record_event,
                level="INFO",
                category="command.ping",
                message=f"/ping from {interaction.user}",
                actor=str(interaction.user.id),
            )
            await interaction.response.send_message("FitnessBot up and healthy!")

        @self.tree.command(
            name="bingo",
            description="Show your fitness bingo card.",
        )
        async def bingo(interaction: discord.Interaction) -> None:
            guild_id = await self._guild_id_or_reject(interaction)
            if guild_id is None:
                return
            if await self._wrong_channel_reject(interaction, guild_id):
                return
            active = await asyncio.to_thread(dao.list_active_events, guild_id)
            bingo_ids = await asyncio.to_thread(bingo_store.get_bingo_event_ids, guild_id)
            event = next((e for e in active if int(e["id"]) in bingo_ids), None)
            if event is None:
                await interaction.response.send_message(
                    "No bingo challenge is active right now.", ephemeral=True
                )
                return
            await interaction.response.defer(thinking=True)
            uid = str(interaction.user.id)
            name = event.get("name") or "Fitness Bingo"
            board = await asyncio.to_thread(bingo_store.member_board_state, int(event["id"]), uid, name)
            rank = await asyncio.to_thread(bingo_store.member_rank, int(event["id"]), uid)
            images = await asyncio.to_thread(
                bingo_card.render_board_images, board, interaction.user.display_name
            )
            files = [discord.File(io.BytesIO(b), filename=n) for n, b in images]
            total = board["total"]
            summary = f"{total} pts total" + (f", rank #{rank}" if rank else "")
            logger.info(f"/bingo for {interaction.user} on event {event['id']}")
            await interaction.followup.send(
                content=f"Here\u2019s your bingo card \u2014 {summary}:",
                files=files,
            )

        @self.tree.command(
            name="status",
            description="Show your progress across the active challenges (or someone else's).",
        )
        @app_commands.describe(user="Optional: show another user's status")
        async def status(
            interaction: discord.Interaction,
            user: discord.User | None = None,
        ) -> None:
            guild_id = await self._guild_id_or_reject(interaction)
            if guild_id is None:
                return
            if await self._wrong_channel_reject(interaction, guild_id):
                return

            target = user or interaction.user
            target_id = str(target.id)
            invoker_id = str(interaction.user.id)

            active_events = await asyncio.to_thread(
                dao.list_active_events,
                guild_id,
            )
            if not active_events:
                await interaction.response.send_message(
                    "No active challenge right now. Ask an admin to set one up."
                )
                return

            remaining = self._llm_cooldown.check_and_stamp(guild_id, invoker_id)
            if remaining is not None:
                await interaction.response.send_message(
                    f"Slow down — try again in {int(remaining) + 1}s.",
                    ephemeral=True,
                )
                return

            await interaction.response.defer(ephemeral=False, thinking=True)
            logger.info(f"/status invoked by {interaction.user} target={target}")

            # Build progress data for each active event.
            event_progress: list[dict[str, object]] = []
            footer_lines: list[str] = []
            for event in active_events:
                progress = await asyncio.to_thread(
                    dao.get_user_event_progress,
                    event_id=event["id"],
                    discord_user_id=target_id,
                )
                metric = event["primary_metric"]
                participated = progress["submission_count"] > 0
                if participated:
                    primary_value = (
                        progress["submission_count"]
                        if metric == "submission_count"
                        else float(progress["totals"].get(metric, 0.0))
                    )
                    primary_formatted = _format_metric_value(metric, primary_value)
                    last_ago = _humanize_ago(progress["last_submission_at"])
                    footer_lines.append(
                        f"-# **{event['name']}** — "
                        f"{progress['submission_count']} workout"
                        f"{'s' if progress['submission_count'] != 1 else ''} · "
                        f"{primary_formatted} ({_format_metric_label(metric)}) · "
                        f"last {last_ago}"
                    )
                    event_progress.append(
                        {
                            "name": event["name"],
                            "participated": True,
                            "submission_count": progress["submission_count"],
                            "primary_value_formatted": primary_formatted,
                            "primary_metric_label": _format_metric_label(metric),
                            "last_ago": last_ago,
                        }
                    )
                else:
                    footer_lines.append(f"-# **{event['name']}** — no submissions yet")
                    event_progress.append(
                        {
                            "name": event["name"],
                            "participated": False,
                            "primary_metric_label": _format_metric_label(metric),
                        }
                    )

            try:
                voice_line = await asyncio.to_thread(
                    voice.status_report,
                    guild_id=guild_id,
                    user_display_name=target.display_name,
                    event_progress=event_progress,
                )
            except Exception as e:
                logger.error(traceback.format_exc())
                logger.error(f"/status voice failed: {e}")
                voice_line = f"Here's where {target.display_name} stands."

            await asyncio.to_thread(
                dao.record_event,
                level="INFO",
                category="command.status",
                message=f"/status from {interaction.user} for {target}",
                actor=invoker_id,
                context={
                    "target_user_id": target_id,
                    "active_event_ids": [int(e["id"]) for e in active_events],
                },
            )

            body = voice_line + "\n" + "\n".join(footer_lines)
            await interaction.followup.send(
                body,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        @self.tree.command(
            name="list",
            description="Show the challenges currently running.",
        )
        async def list_challenges_cmd(interaction: discord.Interaction) -> None:
            guild_id = await self._guild_id_or_reject(interaction)
            if guild_id is None:
                return
            if await self._wrong_channel_reject(interaction, guild_id):
                return

            invoker_id = str(interaction.user.id)

            active_events = await asyncio.to_thread(
                dao.list_active_events,
                guild_id,
            )
            if not active_events:
                await interaction.response.send_message(
                    "No challenges are running right now. Check back soon."
                )
                return

            remaining = self._llm_cooldown.check_and_stamp(guild_id, invoker_id)
            if remaining is not None:
                await interaction.response.send_message(
                    f"Slow down — try again in {int(remaining) + 1}s.",
                    ephemeral=True,
                )
                return

            await interaction.response.defer(ephemeral=False, thinking=True)
            logger.info(f"/list invoked by {interaction.user}")

            # Build compact per-event context for the voice call and a footer.
            events_data: list[dict[str, object]] = []
            footer_lines: list[str] = []
            for event in active_events:
                summary = await asyncio.to_thread(dao.get_event_summary, event["id"])
                participant_count = summary["participant_count"] if summary else 0
                submission_count = summary["submission_count"] if summary else 0
                metric_label = _format_metric_label(event["primary_metric"])

                ends_at = _parse_ts(event["ends_at"])
                days_left = (
                    max(0, (ends_at - datetime.now(timezone.utc)).days)
                    if ends_at is not None
                    else None
                )
                days_left_str = f"{days_left}d left" if days_left is not None else "no end date"

                events_data.append(
                    {
                        "name": event["name"],
                        "kind": event["kind"],
                        "prompt": event["prompt"][:200],
                        "primary_metric_label": metric_label,
                        "participant_count": participant_count,
                        "submission_count": submission_count,
                        "days_remaining": days_left,
                    }
                )
                footer_lines.append(
                    f"-# **{event['name']}** — ranked by {metric_label} · "
                    f"{participant_count} participant"
                    f"{'s' if participant_count != 1 else ''} · "
                    f"{submission_count} workout"
                    f"{'s' if submission_count != 1 else ''} · "
                    f"{days_left_str}"
                )

            try:
                voice_line = await asyncio.to_thread(
                    voice.list_challenges, guild_id=guild_id, events=events_data
                )
            except Exception as e:
                logger.error(traceback.format_exc())
                logger.error(f"/list voice failed: {e}")
                voice_line = (
                    f"{len(active_events)} challenge"
                    f"{'s' if len(active_events) != 1 else ''} running."
                )

            await asyncio.to_thread(
                dao.record_event,
                level="INFO",
                category="command.list",
                message=f"/list from {interaction.user}",
                actor=invoker_id,
                context={
                    "active_event_ids": [int(e["id"]) for e in active_events],
                },
            )

            body = voice_line + "\n" + "\n".join(footer_lines)
            await interaction.followup.send(
                body,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        @self.tree.command(
            name="leaderboard",
            description="Show the top participants in the active challenges.",
        )
        async def leaderboard(interaction: discord.Interaction) -> None:
            guild_id = await self._guild_id_or_reject(interaction)
            if guild_id is None:
                return
            if await self._wrong_channel_reject(interaction, guild_id):
                return

            active_events = await asyncio.to_thread(
                dao.list_active_events,
                guild_id,
            )
            if not active_events:
                await interaction.response.send_message("No active challenge right now.")
                return

            per_event_limit = 10 if len(active_events) == 1 else 5
            bingo_ids = await asyncio.to_thread(bingo_store.get_bingo_event_ids, guild_id)
            sections: list[str] = []
            total_entries = 0
            for event in active_events:
                # Bingo challenges are ranked by points, not submission count.
                if int(event["id"]) in bingo_ids:
                    rows = await asyncio.to_thread(bingo_store.leaderboard_rows, int(event["id"]))
                    blines = [f"**Leaderboard — {event['name']}**", "-# ranked by bingo points"]
                    if not rows:
                        blines.append("_No points scored yet._")
                    else:
                        medals = {1: "\U0001f947", 2: "\U0001f948", 3: "\U0001f949"}
                        for r in rows[:per_event_limit]:
                            mark = medals.get(r["rank"], f"`{r['rank']:>2}.`")
                            blines.append(f"{mark} **{r['name']}** \u2014 {r['total']} pts")
                    sections.append("\n".join(blines))
                    total_entries += len(rows)
                    continue
                board = await asyncio.to_thread(
                    dao.get_event_leaderboard, event["id"], per_event_limit
                )
                total_entries += len(board)
                metric = event["primary_metric"]
                lines = [
                    f"**Leaderboard — {event['name']}**",
                    f"-# ranked by {_format_metric_label(metric)}",
                ]
                if not board:
                    lines.append("_No approved submissions yet._")
                else:
                    medals = {0: "🥇", 1: "🥈", 2: "🥉"}
                    for i, entry in enumerate(board):
                        rank_mark = medals.get(i, f"`{i + 1:>2}.`")
                        name = (
                            entry["user_display_name"]
                            or entry["user_username"]
                            or f"id {entry['discord_user_id']}"
                        )
                        value = _format_metric_value(metric, entry["primary_value"])
                        lines.append(f"{rank_mark} **{name}** — {value}")
                sections.append("\n".join(lines))

            await asyncio.to_thread(
                dao.record_event,
                level="INFO",
                category="command.leaderboard",
                message=f"/leaderboard from {interaction.user}",
                actor=str(interaction.user.id),
                context={
                    "active_event_ids": [int(e["id"]) for e in active_events],
                    "entries": total_entries,
                },
            )
            await interaction.response.send_message(
                "\n\n".join(sections),
                allowed_mentions=discord.AllowedMentions.none(),
            )

        @self.tree.command(
            name="debug",
            description="Admin-only: run vision on an image and privately show the raw extraction.",
        )
        @app_commands.describe(
            image="The screenshot to analyze",
            prompt="Optional prompt override (default: active event's prompt)",
        )
        async def debug(
            interaction: discord.Interaction,
            image: discord.Attachment,
            prompt: str | None = None,
        ) -> None:
            user_id = str(interaction.user.id)

            guild_id = await self._guild_id_or_reject(interaction)
            if guild_id is None:
                return
            if await self._wrong_channel_reject(interaction, guild_id):
                return

            if not await asyncio.to_thread(dao.is_admin, user_id):
                logger.warning(f"/debug denied for non-admin {interaction.user} ({user_id})")
                await interaction.response.send_message(
                    "This is an admin-only debug command.", ephemeral=True
                )
                return

            remaining = self._llm_cooldown.check_and_stamp(guild_id, user_id)
            if remaining is not None:
                await interaction.response.send_message(
                    f"Cool your jets — try again in {int(remaining) + 1}s.",
                    ephemeral=True,
                )
                return

            image_format = _image_format(image)
            if image_format is None:
                await interaction.response.send_message(
                    f"Unsupported image format. content_type={image.content_type!r}, "
                    f"filename={image.filename!r}. Supported: png, jpeg, gif, webp.",
                    ephemeral=True,
                )
                return

            # Bedrock takes several seconds; defer so we don't hit the 3s ACK window.
            await interaction.response.defer(ephemeral=True, thinking=True)

            if prompt is None:
                event = await asyncio.to_thread(
                    dao.get_active_event,
                    guild_id,
                )
                if event is not None:
                    resolved_prompt = event["prompt"]
                    prompt_source = f"active event #{event['id']} ({event['name']})"
                else:
                    resolved_prompt = (
                        "Extract any fitness workout statistics you can see in the image."
                    )
                    prompt_source = "generic fallback (no active event)"
            else:
                resolved_prompt = prompt
                prompt_source = "user override"

            logger.info(
                f"/debug from {interaction.user} format={image_format} "
                f"size={image.size} prompt_source={prompt_source}"
            )
            await asyncio.to_thread(
                dao.record_event,
                level="INFO",
                category="command.debug",
                message=f"/debug from {interaction.user} ({prompt_source})",
                actor=user_id,
                context={
                    "filename": image.filename,
                    "content_type": image.content_type,
                    "size": image.size,
                    "prompt_source": prompt_source,
                },
            )

            image_bytes = await image.read()

            try:
                stats = await asyncio.to_thread(
                    vision.extract, image_bytes, image_format, resolved_prompt
                )
            except Exception as e:
                logger.error(traceback.format_exc())
                logger.error(f"/debug vision failed for {interaction.user}: {e}")
                await asyncio.to_thread(
                    dao.record_event,
                    level="ERROR",
                    category="command.debug.failed",
                    message=f"/debug vision failed: {e}",
                    actor=user_id,
                    context={"filename": image.filename},
                )
                await interaction.followup.send(f"Vision failed: `{e}`", ephemeral=True)
                raise

            summary = _summarize_stats(stats)
            detail_json = stats.model_dump_json(indent=2)
            body = (
                f"**Summary:** {summary}\n"
                f"**Prompt source:** {prompt_source}\n"
                f"**Confidence:** {stats.confidence:.2f}\n"
                f"**Workout screenshot:** {stats.is_workout_screenshot}\n"
                f"**Notes:** {stats.notes or '_(none)_'}\n"
                f"```json\n{detail_json}\n```"
            )
            if len(body) > 1900:
                body = body[:1897] + "..."
            await interaction.followup.send(body, ephemeral=True)

        # -- Message context menu: "Describe" (right-click a message → Apps) --
        async def describe_message_impl(
            interaction: discord.Interaction, message: discord.Message
        ) -> None:
            invoker_id = str(interaction.user.id)

            guild_id = await self._guild_id_or_reject(interaction)
            if guild_id is None:
                return
            if await self._wrong_channel_reject(interaction, guild_id):
                return

            image_atts = [a for a in message.attachments if _image_format(a) is not None]
            if not image_atts:
                await interaction.response.send_message(
                    "That message doesn't have an image I can describe.",
                    ephemeral=True,
                )
                return

            remaining = self._llm_cooldown.check_and_stamp(guild_id, invoker_id)
            if remaining is not None:
                await interaction.response.send_message(
                    f"Cool your jets — try again in {int(remaining) + 1}s.",
                    ephemeral=True,
                )
                return

            attachment = image_atts[0]
            image_format = _image_format(attachment)
            assert image_format is not None

            # Defer publicly so the follow-up reply is visible to the channel.
            await interaction.response.defer(ephemeral=False, thinking=True)

            image_bytes = await attachment.read()
            # Correct the format label from the actual bytes and downsize
            # if needed. Bedrock rejects the call outright when the
            # declared format disagrees with the magic bytes.
            image_bytes, image_format = _downsize_image(image_bytes, image_format)
            event = await asyncio.to_thread(
                dao.get_active_event,
                guild_id,
            )

            logger.info(
                f"describe context-menu invoked by {interaction.user} "
                f"on message {message.id} from {message.author}"
            )
            await asyncio.to_thread(
                dao.record_event,
                level="INFO",
                category="command.describe",
                message=(
                    f"{interaction.user} asked for a description of " f"{message.author}'s message"
                ),
                actor=invoker_id,
                context={
                    "target_message_id": str(message.id),
                    "target_author_id": str(message.author.id),
                    "event_id": event["id"] if event else None,
                },
            )

            try:
                voice_line = await asyncio.to_thread(
                    voice.describe_publicly,
                    guild_id=guild_id,
                    user_display_name=message.author.display_name,
                    image_bytes=image_bytes,
                    image_format=image_format,
                )
            except Exception as e:
                logger.error(traceback.format_exc())
                logger.error(f"describe failed for message {message.id}: {e}")
                await asyncio.to_thread(
                    dao.record_event,
                    level="ERROR",
                    category="command.describe.failed",
                    message=f"describe context-menu failed: {e}",
                    actor=invoker_id,
                    context={"target_message_id": str(message.id)},
                )
                await interaction.followup.send(
                    "I couldn't come up with anything for that image.",
                    ephemeral=True,
                )
                raise

            await interaction.followup.send(
                f"About [{message.author.display_name}'s post]({message.jump_url}): "
                f"{voice_line}",
                allowed_mentions=discord.AllowedMentions.none(),
            )

        self.tree.add_command(
            app_commands.ContextMenu(
                name="Describe",
                callback=describe_message_impl,
                type=discord.AppCommandType.message,
            ),
        )

    async def setup_hook(self) -> None:
        # Multi-guild: sync commands globally so every guild the bot joins
        # gets them without a per-guild sync round-trip. Global syncs take
        # a few minutes to propagate; that's acceptable for install-time.
        logger.info("syncing app commands globally")
        synced = await self.tree.sync()
        logger.info(f"synced {len(synced)} app command(s): {[c.name for c in synced]}")

        # Both schedulers always start. Per-guild toggles (nag_enabled,
        # reminders_enabled, etc.) are re-read at each scan and per each
        # guild, so an admin toggling a setting takes effect on the next
        # cycle without a restart. Scheduler intervals themselves are
        # process-wide and captured at class-definition time — those are
        # restart-required.
        logger.info(
            f"starting lifecycle scheduler: "
            f"interval={config.FCB_LIFECYCLE_INTERVAL_MINUTES}m (per-guild)"
        )
        self.lifecycle_scheduler.start()
        logger.info(
            f"starting nag scheduler: " f"interval={config.FCB_NAG_INTERVAL_HOURS}h (per-guild)"
        )
        self.nag_scheduler.start()

    @tasks.loop(seconds=int(config.FCB_LIFECYCLE_INTERVAL_MINUTES * 60))
    async def lifecycle_scheduler(self) -> None:
        try:
            await self._run_lifecycle_scan()
        except Exception as e:
            logger.error(traceback.format_exc())
            logger.error(f"lifecycle scan failed: {e}")
            await asyncio.to_thread(
                dao.record_event,
                level="ERROR",
                category="lifecycle.scan_failed",
                message=f"lifecycle scan failed: {e}",
                actor="bot",
            )

    @lifecycle_scheduler.before_loop
    async def _before_lifecycle_scheduler(self) -> None:
        await self.wait_until_ready()

    async def _run_lifecycle_scan(self) -> None:
        """Iterate every registered guild and run its lifecycle scan.

        Empty channel bindings and empty event lists are cheap no-ops so
        idle guilds don't cost anything.
        """
        guilds = await asyncio.to_thread(dao.list_bot_guilds)
        for row in guilds:
            await self._run_lifecycle_scan_for_guild(row["guild_id"])

    async def _run_lifecycle_scan_for_guild(self, guild_id: str) -> None:
        channel_id_str = runtime_config.channel_id(guild_id)
        if channel_id_str is None:
            return  # guild hasn't picked a channel yet; scan is a no-op
        channel = self.get_channel(int(channel_id_str))
        if channel is None:
            logger.error(
                f"lifecycle scan: cannot resolve channel {channel_id_str} for guild {guild_id}"
            )
            return

        lead_hours = runtime_config.upcoming_lead_hours(guild_id)
        if lead_hours > 0:
            upcoming = await asyncio.to_thread(
                dao.list_events_awaiting_upcoming_announcement,
                guild_id,
                lead_hours,
            )
        else:
            upcoming = []
        starts = await asyncio.to_thread(
            dao.list_events_awaiting_start_announcement,
            guild_id,
        )
        ends = await asyncio.to_thread(
            dao.list_events_awaiting_end_announcement,
            guild_id,
        )

        grace_seconds = runtime_config.lifecycle_grace_hours(guild_id) * 3600
        now = datetime.now(timezone.utc)

        # Upcoming pre-announcements fire when starts_at is within
        # bot.upcoming_lead_hours from now AND the event hasn't started yet.
        # The dao query already applies both filters, so no extra guard here
        # beyond re-checking starts_at for None (defensive).
        for event in upcoming:
            starts_at = _parse_ts(event["starts_at"])
            if starts_at is None:
                await asyncio.to_thread(dao.mark_event_announced_upcoming, event["id"])
                continue
            hours_until_start = (starts_at - now).total_seconds() / 3600.0
            if hours_until_start <= 0:
                # Race between dao query and now(); let the start-announce
                # path handle it. Do not stamp announced_upcoming_at so a
                # later admin who moves starts_at forward can still catch
                # the pre-announcement window if we want that behavior; for
                # now the start block fires immediately anyway.
                continue

            try:
                line = await asyncio.to_thread(
                    voice.announce_event_upcoming,
                    guild_id=guild_id,
                    event_name=event["name"],
                    event_prompt=event["prompt"],
                    primary_metric_label=_format_metric_label(event["primary_metric"]),
                    hours_until_start=hours_until_start,
                )
            except Exception as e:
                logger.error(traceback.format_exc())
                logger.error(f"upcoming announcement voice failed for #{event['id']}: {e}")
                continue
            role_prefix = _announce_role_prefix(guild_id)
            await channel.send(
                f"{role_prefix}📣 **{event['name']}** — {line}",
                allowed_mentions=discord.AllowedMentions(everyone=False, users=False, roles=True),
            )
            await asyncio.to_thread(dao.mark_event_announced_upcoming, event["id"])
            await asyncio.to_thread(
                dao.record_event,
                level="INFO",
                category="lifecycle.announced_upcoming",
                message=(
                    f"announced upcoming event #{event['id']}: {event['name']} "
                    f"({hours_until_start:.1f}h out)"
                ),
                actor="bot",
                context={
                    "event_id": event["id"],
                    "hours_until_start": round(hours_until_start, 1),
                    "text": line,
                },
            )

        # Start announcements fire regardless of how long ago starts_at was.
        # An event created in the dashboard with a past start date announces
        # on the next scan — that's the intended "immediate" behavior.
        for event in starts:
            starts_at = _parse_ts(event["starts_at"])
            if starts_at is None:
                await asyncio.to_thread(dao.mark_event_announced_start, event["id"])
                continue

            try:
                line = await asyncio.to_thread(
                    voice.announce_event_start,
                    guild_id=guild_id,
                    event_name=event["name"],
                    event_prompt=event["prompt"],
                    primary_metric_label=_format_metric_label(event["primary_metric"]),
                )
            except Exception as e:
                logger.error(traceback.format_exc())
                logger.error(f"start announcement voice failed for #{event['id']}: {e}")
                continue
            role_prefix = _announce_role_prefix(guild_id)
            await channel.send(
                f"{role_prefix}🎬 **{event['name']}** — {line}",
                allowed_mentions=discord.AllowedMentions(everyone=False, users=False, roles=True),
            )
            await asyncio.to_thread(dao.mark_event_announced_start, event["id"])
            await asyncio.to_thread(
                dao.record_event,
                level="INFO",
                category="lifecycle.announced_start",
                message=f"announced start of event #{event['id']}: {event['name']}",
                actor="bot",
                context={"event_id": event["id"], "text": line},
            )

        for event in ends:
            ends_at = _parse_ts(event["ends_at"])
            if ends_at is None:
                await asyncio.to_thread(dao.mark_event_announced_end, event["id"])
                continue
            if (now - ends_at).total_seconds() > grace_seconds:
                logger.info(f"lifecycle: skipping stale end announcement for event #{event['id']}")
                await asyncio.to_thread(dao.mark_event_announced_end, event["id"])
                await asyncio.to_thread(
                    dao.record_event,
                    level="INFO",
                    category="lifecycle.end_skipped_stale",
                    message=f"end announcement for #{event['id']} skipped (past grace window)",
                    actor="bot",
                    context={"event_id": event["id"], "ends_at": event["ends_at"]},
                )
                continue

            board = await asyncio.to_thread(dao.get_event_leaderboard, event["id"], 3)
            metric = event["primary_metric"]
            if board:
                winner_name = (
                    board[0]["user_display_name"]
                    or board[0]["user_username"]
                    or f"id {board[0]['discord_user_id']}"
                )
                winner_value = _format_metric_value(metric, board[0]["primary_value"])
                runner_ups: list[tuple[str, str]] = []
                for entry in board[1:]:
                    n = entry["user_display_name"] or entry["user_username"] or "?"
                    v = _format_metric_value(metric, entry["primary_value"])
                    runner_ups.append((n, v))
            else:
                winner_name = None
                winner_value = None
                runner_ups = []

            try:
                line = await asyncio.to_thread(
                    voice.announce_event_end,
                    guild_id=guild_id,
                    event_name=event["name"],
                    event_prompt=event["prompt"],
                    primary_metric_label=_format_metric_label(metric),
                    winner_name=winner_name,
                    winner_value_formatted=winner_value,
                    runner_ups=runner_ups,
                )
            except Exception as e:
                logger.error(traceback.format_exc())
                logger.error(f"end announcement voice failed for #{event['id']}: {e}")
                continue
            role_prefix = _announce_role_prefix(guild_id)
            await channel.send(
                f"{role_prefix}🏁 **{event['name']}** — {line}",
                allowed_mentions=discord.AllowedMentions(everyone=False, users=False, roles=True),
            )
            await asyncio.to_thread(dao.mark_event_announced_end, event["id"])
            await asyncio.to_thread(
                dao.record_event,
                level="INFO",
                category="lifecycle.announced_end",
                message=(
                    f"announced end of event #{event['id']}: {event['name']} "
                    f"(winner={winner_name})"
                ),
                actor="bot",
                context={
                    "event_id": event["id"],
                    "winner": winner_name,
                    "winner_value": winner_value,
                    "text": line,
                },
            )

        reminders_posted = 0
        reminders_skipped = 0
        if runtime_config.reminders_enabled(guild_id):
            open_events = await asyncio.to_thread(
                dao.list_currently_open_events,
                guild_id,
            )
            for event in open_events:
                posted, skipped = await self._maybe_send_reminder(
                    guild_id=guild_id, event=event, now=now, channel=channel
                )
                reminders_posted += posted
                reminders_skipped += skipped

        if upcoming or starts or ends or reminders_posted or reminders_skipped:
            logger.info(
                f"lifecycle scan: upcoming={len(upcoming)} started={len(starts)} "
                f"ended={len(ends)} reminders_posted={reminders_posted} "
                f"reminders_skipped={reminders_skipped}"
            )

    async def _maybe_send_reminder(
        self,
        *,
        guild_id: str,
        event: dict,
        now: datetime,
        channel: discord.abc.Messageable,
    ) -> tuple[int, int]:
        """Post the freshest unsent ending-soon reminder for one open event.

        Returns (posted_count, skipped_count) — the outer scan aggregates
        these for the summary log line. At most one reminder ever posts
        per event per scan; earlier passed milestones that we bypass are
        recorded as silently-skipped so they never re-fire.
        """
        starts_at = _parse_ts(event["starts_at"])
        ends_at = _parse_ts(event["ends_at"])
        if starts_at is None or ends_at is None:
            return 0, 0

        halfway_at = starts_at + (ends_at - starts_at) / 2
        milestones: list[tuple[str, datetime]] = [
            ("halfway", halfway_at),
            ("one_week", ends_at - timedelta(days=7)),
            ("three_day", ends_at - timedelta(days=3)),
            ("one_day", ends_at - timedelta(days=1)),
        ]
        # Drop milestones whose trigger is before the event even starts —
        # short events won't hit every checkpoint.
        milestones = [(k, t) for k, t in milestones if t >= starts_at]
        milestones.sort(key=lambda kt: kt[1])

        passed = [(k, t) for k, t in milestones if t <= now]
        if not passed:
            return 0, 0

        latest_kind, _latest_trigger = passed[-1]

        # Mark earlier passed milestones as silently skipped so future scans
        # never revisit them. This is what implements the "only the freshest
        # reminder fires" rule from steering/architecture.md.
        skipped_count = 0
        for k, _t in passed[:-1]:
            already = await asyncio.to_thread(
                dao.has_reminder_been_sent, event_id=event["id"], kind=k
            )
            if already:
                continue
            await asyncio.to_thread(
                dao.mark_reminder_sent,
                event_id=event["id"],
                kind=k,
                posted=False,
            )
            await asyncio.to_thread(
                dao.record_event,
                level="INFO",
                category=f"lifecycle.reminder_{k}_skipped",
                message=(
                    f"skipped {k} reminder for event #{event['id']} — "
                    f"superseded by {latest_kind}"
                ),
                actor="bot",
                context={
                    "event_id": event["id"],
                    "kind": k,
                    "superseded_by": latest_kind,
                },
            )
            skipped_count += 1

        # Bail if the freshest milestone already fired.
        already_sent = await asyncio.to_thread(
            dao.has_reminder_been_sent, event_id=event["id"], kind=latest_kind
        )
        if already_sent:
            return 0, skipped_count

        remaining_seconds = int((ends_at - now).total_seconds())
        if remaining_seconds >= 86400:
            days = remaining_seconds // 86400
            time_remaining_label = f"{days} day{'s' if days != 1 else ''}"
        elif remaining_seconds >= 3600:
            hours = remaining_seconds // 3600
            time_remaining_label = f"{hours} hour{'s' if hours != 1 else ''}"
        else:
            time_remaining_label = "under an hour"

        board = await asyncio.to_thread(dao.get_event_leaderboard, event["id"], 1)
        summary = await asyncio.to_thread(dao.get_event_summary, event["id"])
        metric = event["primary_metric"]
        if board:
            leader_name: str | None = (
                board[0]["user_display_name"]
                or board[0]["user_username"]
                or f"id {board[0]['discord_user_id']}"
            )
            leader_value: str | None = _format_metric_value(metric, board[0]["primary_value"])
        else:
            leader_name = None
            leader_value = None

        try:
            line = await asyncio.to_thread(
                voice.remind_event_ending,
                guild_id=guild_id,
                event_name=event["name"],
                event_prompt=event["prompt"],
                primary_metric_label=_format_metric_label(metric),
                reminder_kind=latest_kind,
                time_remaining_label=time_remaining_label,
                leader_name=leader_name,
                leader_value_formatted=leader_value,
                participant_count=summary["participant_count"] if summary else 0,
                submission_count=summary["submission_count"] if summary else 0,
            )
        except Exception as e:
            logger.error(traceback.format_exc())
            logger.error(f"reminder voice failed for #{event['id']}/{latest_kind}: {e}")
            return 0, skipped_count

        emoji_map = {
            "halfway": "⏳",
            "one_week": "📅",
            "three_day": "⏰",
            "one_day": "🚨",
        }
        emoji = emoji_map.get(latest_kind, "⏳")
        role_prefix = _announce_role_prefix(guild_id)
        await channel.send(
            f"{role_prefix}{emoji} **{event['name']}** — {line}",
            allowed_mentions=discord.AllowedMentions(everyone=False, users=False, roles=True),
        )
        await asyncio.to_thread(
            dao.mark_reminder_sent,
            event_id=event["id"],
            kind=latest_kind,
            posted=True,
        )
        await asyncio.to_thread(
            dao.record_event,
            level="INFO",
            category=f"lifecycle.reminder_{latest_kind}",
            message=(
                f"posted {latest_kind} reminder for event #{event['id']}: " f"{event['name']}"
            ),
            actor="bot",
            context={
                "event_id": event["id"],
                "kind": latest_kind,
                "time_remaining": time_remaining_label,
                "text": line,
            },
        )
        return 1, skipped_count

    @tasks.loop(seconds=int(config.FCB_NAG_INTERVAL_HOURS * 3600))
    async def nag_scheduler(self) -> None:
        try:
            await self._run_nag_scan()
        except Exception as e:
            logger.error(traceback.format_exc())
            logger.error(f"nag scheduler scan failed: {e}")
            await asyncio.to_thread(
                dao.record_event,
                level="ERROR",
                category="nag.scan_failed",
                message=f"nag scan failed: {e}",
                actor="bot",
            )

    @nag_scheduler.before_loop
    async def _before_nag_scheduler(self) -> None:
        await self.wait_until_ready()

    async def _run_nag_scan(self) -> None:
        """Iterate every registered guild and run its nag scan."""
        guilds = await asyncio.to_thread(dao.list_bot_guilds)
        for row in guilds:
            await self._run_nag_scan_for_guild(row["guild_id"])

    async def _run_nag_scan_for_guild(self, guild_id: str) -> None:
        if not runtime_config.nag_enabled(guild_id):
            logger.debug(f"nag scan: disabled for guild {guild_id}")
            return

        event = await asyncio.to_thread(dao.get_active_event, guild_id)
        if event is None:
            return  # no active event; scan is a no-op for this guild

        threshold_days = int(event.get("nag_threshold_days") or 0)
        if threshold_days <= 0:
            return  # this event has nagging disabled

        participants = await asyncio.to_thread(
            dao.list_event_participants_from_submissions, event["id"]
        )
        if not participants:
            return

        channel_id_str = runtime_config.channel_id(guild_id)
        if channel_id_str is None:
            return
        channel = self.get_channel(int(channel_id_str))
        if channel is None:
            logger.error(f"nag scan: cannot resolve channel {channel_id_str} for guild {guild_id}")
            return

        now = datetime.now(timezone.utc)
        cooldown = runtime_config.nag_cooldown_hours(guild_id)
        nagged = 0
        skipped_uptodate = 0
        skipped_cooldown = 0

        for p in participants:
            uid = p["discord_user_id"]
            last_post = _parse_ts(p["last_submission_at"])
            if last_post is None:
                skipped_uptodate += 1
                continue
            days_since = (now - last_post).total_seconds() / 86400.0
            if days_since < threshold_days:
                skipped_uptodate += 1
                continue

            last_nag_ts = await asyncio.to_thread(
                dao.get_last_nag_time, event_id=event["id"], discord_user_id=uid
            )
            last_nag = _parse_ts(last_nag_ts) if last_nag_ts else None
            if last_nag is not None and (now - last_nag).total_seconds() < cooldown * 3600:
                skipped_cooldown += 1
                continue

            user_row = await asyncio.to_thread(dao.get_user, uid)
            display_name = (
                (user_row.get("display_name") if user_row else None)
                or (user_row.get("username") if user_row else None)
                or "there"
            )

            try:
                nag_line = await asyncio.to_thread(
                    voice.nag_slacker,
                    guild_id=guild_id,
                    user_display_name=display_name,
                    event_name=event["name"],
                    event_prompt=event["prompt"],
                    days_since_last_post=int(round(days_since)),
                )
            except Exception as e:
                logger.error(traceback.format_exc())
                logger.error(f"nag voice call failed for {uid}: {e}")
                await asyncio.to_thread(
                    dao.record_event,
                    level="ERROR",
                    category="nag.voice_failed",
                    message=f"nag voice generation failed for {display_name}: {e}",
                    actor="bot",
                    context={"event_id": event["id"], "user_id": uid},
                )
                continue

            await channel.send(
                f"<@{uid}> {nag_line}",
                allowed_mentions=discord.AllowedMentions(users=True),
            )
            await asyncio.to_thread(
                dao.record_event,
                level="INFO",
                category="nag.sent",
                message=(
                    f"nagged {display_name} ({uid}) — " f"{int(round(days_since))}d since last post"
                ),
                actor="bot",
                context={
                    "event_id": event["id"],
                    "user_id": uid,
                    "days_since": int(round(days_since)),
                    "nag_text": nag_line,
                },
            )
            nagged += 1

        logger.info(
            f"nag scan complete: event=#{event['id']} participants={len(participants)} "
            f"nagged={nagged} skipped_uptodate={skipped_uptodate} "
            f"skipped_cooldown={skipped_cooldown}"
        )
        await asyncio.to_thread(
            dao.record_event,
            level="INFO",
            category="nag.scan",
            message=(
                f"nag scan: nagged={nagged}, skipped_uptodate={skipped_uptodate}, "
                f"skipped_cooldown={skipped_cooldown}"
            ),
            actor="bot",
            context={
                "event_id": event["id"],
                "participants": len(participants),
                "nagged": nagged,
                "skipped_uptodate": skipped_uptodate,
                "skipped_cooldown": skipped_cooldown,
            },
        )

    async def on_ready(self) -> None:
        assert self.user is not None
        logger.info(f"gateway ready as {self.user} (id={self.user.id})")

        # Multi-guild: register every guild the bot is a member of into
        # bot_guilds so the dashboard's server picker sees them, then
        # refresh each guild's channel + role cache from the gateway
        # payload.
        guild_count = len(self.guilds)
        if guild_count == 0:
            invite_url = (
                f"https://discord.com/oauth2/authorize"
                f"?client_id={config.DISCORD_OAUTH_CLIENT_ID}"
                f"&permissions={config.FCB_BOT_PERMISSIONS}"
                f"&scope=bot%20applications.commands"
            )
            logger.warning(f"bot is not a member of any guild; invite it with: {invite_url}")
            await asyncio.to_thread(
                dao.record_event,
                level="WARNING",
                category="bot.ready.no_guilds",
                message="bot connected but is not a member of any guild",
                actor="bot",
                context={"invite_url": invite_url},
            )
            return

        for guild in self.guilds:
            await self._refresh_guild_cache(guild)

        logger.info(f"gateway ready in {guild_count} guild(s)")
        await asyncio.to_thread(
            dao.record_event,
            level="INFO",
            category="bot.ready",
            message=f"connected to gateway; serving {guild_count} guild(s)",
            actor="bot",
            context={
                "guild_count": guild_count,
                "bot_user_id": str(self.user.id),
                "guilds": [{"id": str(g.id), "name": g.name} for g in self.guilds],
            },
        )

    async def _refresh_guild_cache(self, guild: discord.Guild) -> None:
        """Register a guild and push its channels + roles into the DB caches.

        Called on on_ready (for every currently-known guild), on
        on_guild_join (for a newly-added guild), and on channel / role
        change events. The dashboard reads bot_guilds to render the
        server picker and guild_cache to render channel + role
        dropdowns.
        """
        guild_id = str(guild.id)
        icon_hash = str(guild.icon.key) if guild.icon else None
        await asyncio.to_thread(
            dao.upsert_bot_guild, guild_id=guild_id, name=guild.name, icon_hash=icon_hash
        )
        channels = [
            {"id": str(c.id), "name": c.name, "position": int(c.position)}
            for c in guild.channels
            if isinstance(c, discord.TextChannel)
        ]
        roles = [
            {"id": str(r.id), "name": r.name, "position": int(r.position)}
            for r in guild.roles
            if r.name != "@everyone"
        ]
        ch_upserted, ch_pruned = await asyncio.to_thread(
            dao.refresh_guild_cache, guild_id, "channel", channels
        )
        rl_upserted, rl_pruned = await asyncio.to_thread(
            dao.refresh_guild_cache, guild_id, "role", roles
        )
        logger.info(
            f"guild cache refreshed for {guild.name} (id={guild_id}): "
            f"channels(+{ch_upserted}/-{ch_pruned}) "
            f"roles(+{rl_upserted}/-{rl_pruned})"
        )
        await asyncio.to_thread(
            dao.record_event,
            level="INFO",
            category="guild_cache.refreshed",
            message=(
                f"guild cache refreshed for {guild.name}: "
                f"{ch_upserted} channels, {rl_upserted} roles"
            ),
            actor="bot",
            guild_id=guild_id,
            context={
                "guild_name": guild.name,
                "channels_upserted": ch_upserted,
                "channels_pruned": ch_pruned,
                "roles_upserted": rl_upserted,
                "roles_pruned": rl_pruned,
            },
        )

    async def on_guild_join(self, guild: discord.Guild) -> None:
        """A new guild added the bot — register and cache it."""
        logger.info(f"joined guild {guild.name} (id={guild.id})")
        await asyncio.to_thread(
            dao.record_event,
            level="INFO",
            category="bot.guild.joined",
            message=f"bot joined guild {guild.name}",
            actor="bot",
            guild_id=str(guild.id),
            context={"guild_name": guild.name, "member_count": guild.member_count},
        )
        await self._refresh_guild_cache(guild)

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        """The bot was kicked or the guild was deleted — deregister it."""
        logger.info(f"removed from guild {guild.name} (id={guild.id})")
        await asyncio.to_thread(
            dao.record_event,
            level="WARNING",
            category="bot.guild.removed",
            message=f"bot removed from guild {guild.name}",
            actor="bot",
            guild_id=str(guild.id),
            context={"guild_name": guild.name},
        )
        # CASCADE clears guild_cache and guild_settings for this guild.
        await asyncio.to_thread(dao.delete_bot_guild, str(guild.id))

    def _is_known_guild(self, guild: discord.Guild | None) -> bool:
        """True if we should be reacting to events in this guild."""
        if guild is None:
            return False
        return dao.get_bot_guild(str(guild.id)) is not None

    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        if self._is_known_guild(channel.guild):
            await self._refresh_guild_cache(channel.guild)

    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        if self._is_known_guild(channel.guild):
            await self._refresh_guild_cache(channel.guild)

    async def on_guild_channel_update(
        self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel
    ) -> None:
        if self._is_known_guild(after.guild) and before.name != after.name:
            await self._refresh_guild_cache(after.guild)

    async def on_guild_role_create(self, role: discord.Role) -> None:
        if self._is_known_guild(role.guild):
            await self._refresh_guild_cache(role.guild)

    async def on_guild_role_delete(self, role: discord.Role) -> None:
        if self._is_known_guild(role.guild):
            await self._refresh_guild_cache(role.guild)

    async def on_guild_role_update(self, before: discord.Role, after: discord.Role) -> None:
        if self._is_known_guild(after.guild) and before.name != after.name:
            await self._refresh_guild_cache(after.guild)

    async def on_message(self, message: discord.Message) -> None:
        # Ignore self and other bots.
        if message.author.bot:
            return

        # Only process messages from guilds the bot is registered in
        # (excludes DMs and stale-state races before on_ready finishes).
        if not self._is_known_guild(message.guild):
            return
        assert message.guild is not None  # narrowed by _is_known_guild
        guild_id = str(message.guild.id)

        # Per-guild channel binding — if the guild hasn't picked a bot
        # channel yet or the message isn't in it, ignore silently.
        bound = runtime_config.channel_id(guild_id)
        if bound is None or str(message.channel.id) != bound:
            return

        author_id = str(message.author.id)
        attachments = [_serialize_attachment(a) for a in message.attachments]
        image_attachments = [a for a in message.attachments if _image_format(a) is not None]
        has_image = bool(image_attachments)

        logger.info(
            f"observed message id={message.id} author={message.author} "
            f"len={len(message.content)} attachments={len(attachments)} image={has_image}"
        )

        # Cache the author's identity so the dashboard can show avatars/names.
        await asyncio.to_thread(
            dao.upsert_user,
            discord_user_id=author_id,
            username=message.author.name,
            display_name=message.author.display_name,
            avatar_url=str(message.author.display_avatar.url),
        )

        await asyncio.to_thread(
            dao.record_event,
            level="INFO",
            category="message.seen",
            message=f"message from {message.author.display_name} ({author_id})",
            actor=author_id,
            guild_id=guild_id,
            context={
                "message_id": str(message.id),
                "author_name": str(message.author),
                "content_length": len(message.content),
                "attachments": attachments,
                "has_image": has_image,
            },
        )

        if has_image:
            await self._process_workout_images(guild_id, message, image_attachments)
            return

        # Reply to a bot clarification question?
        if message.reference and message.reference.message_id:
            # Bingo questions first: a bingo check-in can be approved (some squares
            # crossed) with a question still open, so the pending-only lookup below
            # would miss it, and its re-check is bingo matching, not vision.
            bingo_sub = await asyncio.to_thread(
                bingo_store.find_open_clarification, str(message.reference.message_id)
            )
            if bingo_sub is not None and bingo_sub["discord_user_id"] == author_id:
                await self._handle_bingo_clarification_reply(guild_id, message, bingo_sub)
                return
            pending_subs = await asyncio.to_thread(
                dao.get_submissions_by_clarification_message,
                str(message.reference.message_id),
            )
            if pending_subs and pending_subs[0]["discord_user_id"] == author_id:
                await self._handle_clarification_reply(guild_id, message, pending_subs)
                return

        if self.user is not None and self._is_bot_addressed(message):
            await self._handle_mention(guild_id, message)
            return

    def _bot_names_lower(self, message: discord.Message) -> list[str]:
        """Names the bot goes by, for text-fallback mention detection."""
        assert self.user is not None
        names = {self.user.name.lower()}
        me = message.guild.me if message.guild is not None else None
        if me is not None and me.display_name:
            names.add(me.display_name.lower())
        return list(names)

    def _is_bot_addressed(self, message: discord.Message) -> bool:
        """True if the message @-mentions the bot OR types the bot's name with @.

        Discord only produces a formal mention (i.e. inserts <@ID> into the
        content) when the sender selects the bot from the autocomplete popup.
        People who type "@FitnessChallengeBot" as plain text produce no
        mention. The name-fallback below catches that.
        """
        assert self.user is not None
        if self.user.mentioned_in(message):
            return True
        text_lower = message.content.lower()
        return any(f"@{name}" in text_lower for name in self._bot_names_lower(message))

    async def _handle_mention(self, guild_id: str, message: discord.Message) -> None:
        """Reply to an @-mention (or reply-to-bot) with persona-flavored context."""
        invoker_id = str(message.author.id)
        assert self.user is not None

        is_owner = owner_agent.is_owner(invoker_id)
        if not is_owner:  # the owner is exempt from the LLM cooldown
            remaining = self._llm_cooldown.check_and_stamp(guild_id, invoker_id)
            if remaining is not None:
                await _notify_rate_limited_privately(message, remaining)
                return

        # Strip both the formal mention (<@ID>) and text-fallback @BotName so
        # the LLM only sees the actual question.
        question = re.sub(rf"<@!?{self.user.id}>", "", message.content)
        for name in self._bot_names_lower(message):
            question = re.sub(rf"@{re.escape(name)}", "", question, flags=re.IGNORECASE)
        question = question.strip()

        if not question:
            question = "(no question, just a hello)"

        # Resolve a referenced image from either:
        # 1. The message being replied to (has image attachments)
        # 2. A Discord message link in the text (https://discord.com/channels/G/C/M)
        referenced_image_bytes: bytes | None = None
        referenced_image_format: str | None = None

        # Check reply reference first
        if message.reference and message.reference.message_id:
            try:
                ref_msg = await message.channel.fetch_message(message.reference.message_id)
                for att in ref_msg.attachments:
                    fmt = _image_format(att)
                    if fmt:
                        referenced_image_bytes = await att.read()
                        referenced_image_format = fmt
                        break
            except (discord.NotFound, discord.HTTPException):
                pass

        # Check for Discord message link in text
        if referenced_image_bytes is None:
            link_match = re.search(
                r"https://(?:ptb\.|canary\.)?discord\.com/channels/(\d+)/(\d+)/(\d+)",
                message.content,
            )
            if link_match:
                link_channel_id = int(link_match.group(2))
                link_message_id = int(link_match.group(3))
                try:
                    link_channel = self.get_channel(link_channel_id)
                    if link_channel:
                        link_msg = await link_channel.fetch_message(  # type: ignore[union-attr]
                            link_message_id
                        )
                        for att in link_msg.attachments:
                            fmt = _image_format(att)
                            if fmt:
                                referenced_image_bytes = await att.read()
                                referenced_image_format = fmt
                                break
                except (discord.NotFound, discord.HTTPException, discord.Forbidden):
                    pass

        # Check for a raw message ID (bare snowflake number) in the text
        if referenced_image_bytes is None:
            # Match a standalone 17-20 digit number that looks like a Discord snowflake
            id_match = re.search(r"\b(\d{17,20})\b", question)
            if id_match:
                raw_msg_id = int(id_match.group(1))
                try:
                    ref_msg = await message.channel.fetch_message(raw_msg_id)
                    for att in ref_msg.attachments:
                        fmt = _image_format(att)
                        if fmt:
                            referenced_image_bytes = await att.read()
                            referenced_image_format = fmt
                            break
                except (discord.NotFound, discord.HTTPException, discord.Forbidden):
                    pass

        # Downsize referenced image if over Bedrock's limit
        if referenced_image_bytes and referenced_image_format:
            referenced_image_bytes, referenced_image_format = _downsize_image(
                referenced_image_bytes, referenced_image_format
            )

        async with message.channel.typing():
            active_events = await asyncio.to_thread(
                dao.list_active_events,
                guild_id,
            )

            # Pull recent channel history so the bot can reference what's been
            # happening. Excludes the mention message itself. Oldest → newest.
            history_limit = runtime_config.chat_history_messages(guild_id)
            history_fetch: list[discord.Message] = [
                m
                async for m in message.channel.history(limit=history_limit + 1)
                if m.id != message.id
            ][:history_limit]
            history_fetch.reverse()
            channel_history: list[dict[str, str]] = []
            for m in history_fetch:
                content = m.clean_content or ""
                if m.attachments:
                    content = (
                        f"{content} [+{len(m.attachments)} attachment(s)]"
                        if content
                        else f"[+{len(m.attachments)} attachment(s)]"
                    )
                if not content:
                    continue
                channel_history.append(
                    {
                        "time_ago": _humanize_ago(m.created_at.isoformat()),
                        "author": m.author.display_name,
                        "content": content[:400],
                    }
                )

            # Progress snapshots for the invoker plus every OTHER user
            # @-mentioned in the question. This is what makes queries like
            # "how is @El Jefe doing" answerable.
            target_users: list[discord.abc.User] = [message.author]
            seen_ids: set[int] = {message.author.id}
            for u in message.mentions:
                if u.id == self.user.id or u.bot or u.id in seen_ids:
                    continue
                seen_ids.add(u.id)
                target_users.append(u)

            # Bingo challenges are scored in points from board patterns, so their
            # snapshot and leaderboard rows carry points instead of submission counts.
            chat_bingo_ids = await asyncio.to_thread(bingo_store.get_bingo_event_ids, guild_id)
            user_snapshots: list[dict[str, object]] = []
            for u in target_users:
                per_event: list[dict[str, object]] = []
                for event in active_events:
                    if int(event["id"]) in chat_bingo_ids:
                        bingo_board = await asyncio.to_thread(
                            bingo_store.member_board_state,
                            int(event["id"]),
                            str(u.id),
                            event["name"],
                        )
                        per_event.append(
                            {
                                "event_name": event["name"],
                                "primary_metric_label": "bingo points",
                                "primary_value": f"{bingo_board['total']} pts",
                                "bingo": bingo_store.board_summary(bingo_board),
                            }
                        )
                        continue
                    progress = await asyncio.to_thread(
                        dao.get_user_event_progress,
                        event_id=event["id"],
                        discord_user_id=str(u.id),
                    )
                    metric = event["primary_metric"]
                    if progress["submission_count"] > 0:
                        primary_value = (
                            progress["submission_count"]
                            if metric == "submission_count"
                            else float(progress["totals"].get(metric, 0.0))
                        )
                        primary_formatted = _format_metric_value(metric, primary_value)
                        last_ago = _humanize_ago(progress["last_submission_at"])
                    else:
                        primary_formatted = "none"
                        last_ago = "never"
                    per_event.append(
                        {
                            "event_name": event["name"],
                            "primary_metric_label": _format_metric_label(metric),
                            "primary_value": primary_formatted,
                            "submission_count": progress["submission_count"],
                            "last_ago": last_ago,
                        }
                    )
                user_snapshots.append(
                    {
                        "display_name": u.display_name,
                        "username": u.name,
                        "is_invoker": u.id == message.author.id,
                        "per_event": per_event,
                    }
                )

            # Top-10 leaderboard per active event so "who's winning" and
            # "what's the leaderboard" queries have real data to reference.
            leaderboards: list[dict[str, object]] = []
            for event in active_events:
                if int(event["id"]) in chat_bingo_ids:
                    bingo_rows = await asyncio.to_thread(
                        bingo_store.leaderboard_rows, int(event["id"])
                    )
                    leaderboards.append(
                        {
                            "event_name": event["name"],
                            "primary_metric_label": "bingo points",
                            "entries": [
                                {
                                    "rank": r["rank"],
                                    "display_name": r["name"],
                                    "value": f"{r['total']} pts",
                                }
                                for r in bingo_rows[:10]
                            ],
                        }
                    )
                    continue
                board = await asyncio.to_thread(dao.get_event_leaderboard, event["id"], 10)
                metric = event["primary_metric"]
                entries = [
                    {
                        "rank": i + 1,
                        "display_name": (
                            entry.get("user_display_name")
                            or entry.get("user_username")
                            or f"id {entry['discord_user_id']}"
                        ),
                        "value": _format_metric_value(metric, entry["primary_value"]),
                        "submission_count": entry["submission_count"],
                    }
                    for i, entry in enumerate(board)
                ]
                leaderboards.append(
                    {
                        "event_name": event["name"],
                        "primary_metric_label": _format_metric_label(metric),
                        "entries": entries,
                    }
                )

            events_summary = [
                {
                    "name": e["name"],
                    "kind": e["kind"],
                    "prompt": e["prompt"][:200],
                    "primary_metric_label": _format_metric_label(e["primary_metric"]),
                }
                for e in active_events
            ]

            # Pull the invoker's last few image posts so the bot can answer
            # "why didn't you count my post?" questions with real reasons
            # from the extracted_stats notes/confidence and the submission
            # status (approved / rejected).
            raw_recent = await asyncio.to_thread(
                dao.list_recent_submissions_by_user,
                discord_user_id=invoker_id,
                limit=3,
            )
            invoker_recent_submissions: list[dict[str, object]] = []
            for r in raw_recent:
                stats_json = r.get("extracted_stats")
                try:
                    stats_dict = (
                        json.loads(stats_json) if isinstance(stats_json, str) and stats_json else {}
                    )
                except json.JSONDecodeError:
                    stats_dict = {}
                invoker_recent_submissions.append(
                    {
                        "submission_id": r["id"],
                        "status": r["status"],
                        "event_name": r.get("event_name"),
                        "is_workout_screenshot": stats_dict.get("is_workout_screenshot"),
                        "workout_type": stats_dict.get("workout_type"),
                        "confidence": stats_dict.get("confidence"),
                        "vision_notes": stats_dict.get("notes"),
                        "posted_ago": _humanize_ago(r["created_at"]),
                    }
                )

            # The member's own check-in this message replies to (directly or through the
            # bot's reply); binds the self-service correction tools.
            linked_checkin: dict[str, object] | None = None
            bingo_rules: str | None = None
            active_bingo = next(
                (e for e in active_events if int(e["id"]) in chat_bingo_ids), None
            )
            if active_bingo is not None:
                bingo_rules = bingo_scoring.rules_text(
                    await asyncio.to_thread(bingo_store.board_version, int(active_bingo["id"]))
                )
                linked_sub = await self._linked_bingo_checkin(message)
                if linked_sub is not None:
                    try:
                        linked_stats = json.loads(linked_sub.get("extracted_stats") or "{}")
                    except json.JSONDecodeError:
                        linked_stats = {}
                    linked_checkin = {
                        "submission_id": int(linked_sub["id"]),
                        "posted_ago": _humanize_ago(str(linked_sub["posted_at"])),
                        "caption": (linked_sub.get("raw_text") or "")[:300],
                        "activities_seen": linked_stats.get("activities") or [],
                        "crossed": linked_stats.get("crossed") or [],
                        "corrections": len(linked_stats.get("corrections") or []),
                    }

            effects = ChatEffects()
            try:
                reply_text = await asyncio.to_thread(
                    voice.chat_reply,
                    guild_id=guild_id,
                    invoker_display_name=message.author.display_name,
                    question=question,
                    active_events=events_summary,
                    user_snapshots=user_snapshots,
                    leaderboards=leaderboards,
                    channel_history=channel_history,
                    invoker_recent_submissions=invoker_recent_submissions,
                    image_bytes=referenced_image_bytes,
                    image_format=referenced_image_format,
                    invoker_id=invoker_id,
                    bingo_rules=bingo_rules,
                    effects=effects,
                    linked_checkin=linked_checkin,
                )
            except Exception as e:
                logger.error(traceback.format_exc())
                logger.error(f"chat_reply failed for message {message.id}: {e}")
                await asyncio.to_thread(
                    dao.record_event,
                    level="ERROR",
                    category="chat.failed",
                    message=f"chat reply failed: {e}",
                    actor=invoker_id,
                    context={"message_id": str(message.id)},
                )
                if isinstance(e, MaxTokensReachedException):
                    failure_reply = (
                        "You made me think too hard and my head is hurting... "
                        "ask me to do more simple things im not that smart"
                    )
                else:
                    failure_reply = "Ran into an error answering that. Try again in a moment."
                await message.reply(
                    failure_reply,
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            # A reply too long for one Discord message gets rewritten into a
            # short version in the same voice. If that fails or is still too
            # long, the original is posted split across messages instead.
            original_reply: str | None = None
            if len(reply_text) > _DISCORD_MESSAGE_LIMIT:
                condensed = ""
                try:
                    condensed = await asyncio.to_thread(
                        voice.condense_reply,
                        guild_id=guild_id,
                        question=question,
                        reply=reply_text,
                        channel_history=channel_history,
                    )
                except Exception as e:
                    logger.error(traceback.format_exc())
                    logger.error(f"condense_reply failed for message {message.id}: {e}")
                if condensed and len(condensed) <= _DISCORD_MESSAGE_LIMIT:
                    original_reply, reply_text = reply_text, condensed
                else:
                    logger.warning(
                        f"condense_reply unusable for message {message.id} "
                        f"(len={len(condensed)}); posting original split"
                    )
                    await asyncio.to_thread(
                        dao.record_event,
                        level="WARNING",
                        category="chat.condense_failed",
                        message="long chat reply could not be condensed; posted split",
                        actor=invoker_id,
                        context={
                            "message_id": str(message.id),
                            "original_len": len(reply_text),
                            "condensed_len": len(condensed),
                        },
                    )

        await asyncio.to_thread(
            dao.record_event,
            level="INFO",
            category="chat.replied",
            message=f"@-mention reply to {message.author} ({invoker_id})",
            actor=invoker_id,
            context={
                "message_id": str(message.id),
                "question": question[:500],
                "reply": reply_text[:500],
                "active_event_ids": [int(e["id"]) for e in active_events],
                "history_messages": len(channel_history),
                # Full pre-condense answer, kept so admins can see the detail.
                "original_reply": original_reply,
            },
        )

        # Reply as a Discord reply so the author gets pinged naturally. Long
        # answers are split across messages to stay under Discord's length cap;
        # only the first chunk pings.
        # Empty text means a tool already queued the whole answer (see voice.chat_reply).
        chunks = _split_for_discord(reply_text) if reply_text else []
        if chunks:
            await message.reply(
                chunks[0],
                allowed_mentions=discord.AllowedMentions(
                    everyone=False, users=False, roles=False, replied_user=True
                ),
            )
        for chunk in chunks[1:]:
            await message.channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())
        await self._post_chat_effects(guild_id, message, effects)

    async def _linked_bingo_checkin(self, message: discord.Message) -> dict[str, Any] | None:
        """The author's own bingo check-in that this message's reply chain leads back to.

        Walks up the Discord reply chain through the author's own messages and the bot's
        messages (e.g. check-in -> bot's card reply -> "that should be X" -> bot's answer
        -> "undo that"), and stops at anyone else's message. This is what ties a
        self-service correction to a real check-in; it never comes from the model.
        """
        author_id = str(message.author.id)
        bot_id = self.user.id if self.user is not None else None
        ref = message.reference
        for _hop in range(_REPLY_CHAIN_MAX_HOPS):
            if ref is None or ref.message_id is None:
                return None
            sub = await asyncio.to_thread(
                bingo_store.find_member_checkin_by_message, str(ref.message_id), author_id
            )
            if sub is not None:
                return sub
            parent = ref.resolved if isinstance(ref.resolved, discord.Message) else None
            if parent is None:
                try:
                    parent = await message.channel.fetch_message(ref.message_id)
                except (discord.NotFound, discord.HTTPException, discord.Forbidden):
                    return None
            if parent.author.id not in (message.author.id, bot_id):
                return None
            ref = parent.reference
        return None

    async def _post_chat_effects(
        self, guild_id: str, message: discord.Message, effects: ChatEffects
    ) -> None:
        """Post what the chat tools queued: card images, leaderboard, owner proposals."""
        invoker_id = str(message.author.id)
        if effects.cards or effects.leaderboard:
            active = await asyncio.to_thread(dao.list_active_events, guild_id)
            bingo_ids = await asyncio.to_thread(bingo_store.get_bingo_event_ids, guild_id)
            event = next((e for e in active if int(e["id"]) in bingo_ids), None)
            if event is not None:
                event_name = event.get("name") or "Fitness Bingo"
                for user_id, display_name in effects.cards:
                    board = await asyncio.to_thread(
                        bingo_store.member_board_state, int(event["id"]), user_id, event_name
                    )
                    own = user_id == invoker_id
                    lead = (
                        "here\u2019s your bingo card:"
                        if own
                        else f"here\u2019s {discord.utils.escape_markdown(display_name)}\u2019s "
                        "bingo card:"
                    )
                    await self._send_bingo_card(
                        message, board, user_id, display_name, lead, ping=own
                    )
                if effects.leaderboard:
                    rows = await asyncio.to_thread(bingo_store.leaderboard_rows, int(event["id"]))
                    await message.reply(
                        _format_bingo_leaderboard(event_name, rows),
                        mention_author=False,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
        if not effects.proposals:
            return
        if not owner_agent.is_owner(invoker_id):
            # Owner tools are never built for non-owners, so this means a bug upstream.
            logger.error(f"dropping {len(effects.proposals)} owner proposals for {invoker_id}")
            await asyncio.to_thread(
                dao.record_event,
                level="ERROR",
                category="tool.denied",
                message="owner proposals produced for a non-owner were dropped",
                actor=invoker_id,
                guild_id=guild_id,
                context={"proposals": [p.summary for p in effects.proposals]},
            )
            return
        view = _OwnerConfirmView(guild_id=guild_id, owner_id=invoker_id, changes=effects.proposals)
        view.message = await message.channel.send(
            view.prompt_text(), view=view, allowed_mentions=discord.AllowedMentions.none()
        )

    async def _post_hardcore_riff(
        self,
        *,
        guild_id: str,
        message: discord.Message,
        image_bytes: bytes,
        image_format: str,
        submission_id: int,
        reason: str,
    ) -> None:
        """Post the reactive riff reply for a non-recognized image.

        Called only when ``bot.reply_only_on_challenge_match`` is false.
        Sends the raw image to Bedrock through voice.hardcore_riff so the
        model can reference specifics visible in the image, then replies
        in-channel and records a ``submission.riff.<reason>`` event.

        Intentionally passes no active-event context to voice — the riff
        reacts to the image on its own terms, without redirecting to
        whatever challenge happens to be running.
        """
        try:
            line = await asyncio.to_thread(
                voice.hardcore_riff,
                guild_id=guild_id,
                user_display_name=message.author.display_name,
                image_bytes=image_bytes,
                image_format=image_format,
            )
        except Exception as e:
            logger.error(traceback.format_exc())
            logger.error(f"hardcore_riff voice failed for message {message.id}: {e}")
            await asyncio.to_thread(
                dao.record_event,
                level="ERROR",
                category="submission.riff.voice_failed",
                message=f"hardcore_riff voice failed: {e}",
                actor=str(message.author.id),
                context={
                    "message_id": str(message.id),
                    "submission_id": submission_id,
                    "reason": reason,
                },
            )
            return

        await message.reply(f"<@{message.author.id}> {line}")
        await asyncio.to_thread(
            dao.record_event,
            level="INFO",
            category=f"submission.riff.{reason}",
            message=(f"posted hardcore riff for submission #{submission_id} " f"({reason})"),
            actor=str(message.author.id),
            context={
                "message_id": str(message.id),
                "submission_id": submission_id,
                "reason": reason,
                "text": line,
            },
        )

    async def _send_bingo_card(
        self,
        message: discord.Message,
        board_state: dict,
        user_id: str,
        display_name: str,
        lead: str,
        footer: str = "",
        ping: bool = True,
    ) -> discord.Message:
        """Render the member's board and reply with it as an image attachment.

        ``footer`` is appended after the points summary (used for a clarification
        question). ``ping=False`` leaves out the card owner's mention, used when someone
        asks to see another member's card. Returns the sent message.
        """
        event_id = int(board_state["event_id"])
        rank = await asyncio.to_thread(bingo_store.member_rank, event_id, user_id)
        images = await asyncio.to_thread(bingo_card.render_board_images, board_state, display_name)
        files = [discord.File(io.BytesIO(b), filename=n) for n, b in images]
        total = board_state["total"]
        summary = f" ({total} pts total" + (f", rank #{rank}" if rank else "") + ")"
        prefix = f"<@{user_id}> " if ping else ""
        mentions = discord.AllowedMentions(
            everyone=False, roles=False, users=ping, replied_user=True
        )
        if files:
            return await message.reply(
                content=f"{prefix}{lead}{summary}{footer}", files=files, allowed_mentions=mentions
            )
        return await message.reply(content=f"{prefix}{lead}{footer}", allowed_mentions=mentions)

    @staticmethod
    def _bingo_crossed_lead(board_before: dict, board_after: dict, crossed: list[dict]) -> str:
        """Describe newly crossed squares and any pattern bonus they unlocked."""
        new_patterns = _new_patterns(board_before, board_after)
        crossed_desc = "; ".join(
            f"{bingo_scoring.CARD_LABELS[sq['card_key']]} \u2014 {sq['task']}" for sq in crossed
        )
        lead = f"crossed off {len(crossed)} square{'' if len(crossed) == 1 else 's'}! {crossed_desc}"
        if new_patterns:
            lead += "\n\U0001f389 **BINGO!** " + "; ".join(new_patterns)
        return lead

    async def _route_bingo_images(
        self,
        guild_id: str,
        message: discord.Message,
        saved: list[dict[str, Any]],
        event: dict[str, Any],
        author_id: str,
    ) -> None:
        """Apply the relaxed bingo duplicate rules, then handle the check-in."""
        matches = await asyncio.to_thread(dao.find_image_matches, [s["hash"] for s in saved])
        blocked, repost, near = _classify_image_matches(
            author_id, saved, matches, _read_stored_bytes
        )
        if blocked:
            lines = [
                f"image {i + 1} is a copy of a screenshot already posted in "
                f"[#{m['submission_id']}]({_submission_link(m)})"
                for i, m in blocked
            ]
            logger.info(f"copied screenshot rejected for message {message.id}: {lines}")
            await asyncio.to_thread(
                dao.record_event,
                level="INFO",
                category="submission.duplicate_rejected",
                message=(
                    f"rejected copied images from {message.author.display_name}: "
                    f"{'; '.join(lines)}"
                ),
                actor=author_id,
                guild_id=guild_id,
                context={
                    "message_id": str(message.id),
                    "duplicate_of": {saved[i]["hash"]: m["submission_id"] for i, m in blocked},
                },
            )
            await message.reply(
                f"<@{author_id}> " + "\n".join(lines)
                + "\n-# Post a screenshot of your own workout and I\u2019ll count it."
            )
            return
        if near:
            await asyncio.to_thread(
                dao.record_event,
                level="INFO",
                category="submission.near_duplicate",
                message=(
                    f"{message.author.display_name} posted image(s) that look like another "
                    "member's screenshot; allowed: "
                    + "; ".join(f"image {i + 1} ~ #{m['submission_id']}" for i, m in near)
                ),
                actor=author_id,
                guild_id=guild_id,
                context={
                    "message_id": str(message.id),
                    "looks_like": {str(i + 1): m["submission_id"] for i, m in near},
                },
            )
        await self._process_bingo_checkin(
            guild_id, message, saved, event, author_id, repost=repost
        )

    async def _record_bingo_submission(
        self,
        guild_id: str,
        message: discord.Message,
        saved: list[dict[str, Any]],
        event_id: int,
        author_id: str,
        *,
        stats: dict[str, Any],
        status: str,
    ) -> int:
        """Store one bingo check-in with its images and event link; return its id."""
        submission_id = await asyncio.to_thread(
            dao.insert_submission,
            guild_id=guild_id,
            event_id=event_id,
            discord_user_id=author_id,
            message_id=str(message.id),
            channel_id=str(message.channel.id),
            posted_at=message.created_at.isoformat(),
            image_path=saved[0]["path"],
            raw_text=message.content or None,
            extracted_stats=stats,
            status=status,
        )
        await asyncio.to_thread(
            dao.insert_submission_images,
            submission_id=submission_id,
            images=[(s["path"], s["hash"]) for s in saved],
        )
        await asyncio.to_thread(
            dao.link_submission_to_event,
            submission_id=submission_id,
            event_id=event_id,
            is_primary=True,
        )
        return int(submission_id)

    async def _run_bingo_regrade(
        self,
        guild_id: str,
        message: discord.Message,
        event: dict[str, Any],
        author_id: str,
        submission_id: int,
        board_before: dict[str, Any],
    ) -> None:
        """Regrade the member's check-ins for this post (a repost, or a check-in that
        crossed nothing but came with a note) and reply with the result."""
        event_name = event.get("name") or "Fitness Bingo"
        display_name = message.author.display_name
        words = (message.content or "").strip()
        if self.user is not None:
            words = re.sub(rf"<@!?{self.user.id}>", "", words).strip()
        async with message.channel.typing():
            outcome = await asyncio.to_thread(
                correction.correct_checkin,
                guild_id=guild_id,
                user_id=author_id,
                anchor_submission_id=submission_id,
                member_message=words or "(reposted these screenshots to have them re-checked)",
                interpretation="",
            )
        if outcome.status == "error":
            await message.reply(f"<@{author_id}> {outcome.message}")
            return
        if outcome.status == "applied":
            board_after = await asyncio.to_thread(
                bingo_store.member_board_state, int(event["id"]), author_id, event_name
            )
            lead = "re-checked your screenshots and "
            if outcome.added:
                lead += (
                    f"crossed off {len(outcome.added)} "
                    f"square{'' if len(outcome.added) == 1 else 's'}! "
                    + "; ".join(outcome.added)
                )
            if outcome.removed:
                lead += ("\nMoved off: " if outcome.added else "moved off: ") + "; ".join(
                    outcome.removed
                )
            patterns = _new_patterns(board_before, board_after)
            if patterns:
                lead += "\n\U0001f389 **BINGO!** " + "; ".join(patterns)
            await self._send_bingo_card(
                message, board_after, author_id, display_name, lead,
                footer="\n-# Not what you wanted? Mention me and ask me to undo it.",
            )
            return
        lead = (
            f"I re-checked your screenshots but can\u2019t count that: {outcome.message}"
            if outcome.status == "rejected"
            else outcome.message
        )
        await self._send_bingo_card(
            message, board_before, author_id, display_name, lead,
            footer="\n-# Think I got it wrong? Mention me and tell me why.",
        )

    async def _process_bingo_checkin(
        self,
        guild_id: str,
        message: discord.Message,
        saved: list[dict],
        event: dict,
        author_id: str,
        repost: bool = False,
    ) -> None:
        """Match a check-in against the member's open bingo squares and cross them off.

        Bingo scores by board patterns, so this bypasses the summed-metric vision/router
        path. It still records one submission (with the image hashes) so duplicate
        detection and the dashboard evidence view keep working.

        A ``repost`` (the member re-posting their own screenshot) is a regrade request,
        and so is a check-in that crosses nothing but comes with a note: both re-check
        everything the member posted, with this post's images first.
        """
        event_id = int(event["id"])
        event_name = event.get("name") or "Fitness Bingo"
        display_name = message.author.display_name

        # The deterministic boards depend on a stable pool ordering, so freeze the pool on
        # the first check-in (FCB events have no explicit "open" action).
        await asyncio.to_thread(bingo_store.freeze_pool, event_id)

        board_before = await asyncio.to_thread(
            bingo_store.member_board_state, event_id, author_id, event_name
        )
        opens = bingo_store.open_squares(board_before)
        if not opens:
            await self._send_bingo_card(
                message, board_before, author_id, display_name,
                "every square on your board is already crossed — total blackout! \U0001f3c6",
            )
            return

        if repost:
            submission_id = await self._record_bingo_submission(
                guild_id, message, saved, event_id, author_id,
                stats={"bingo": True, "activities": [], "crossed": [], "repost": True},
                status="rejected",
            )
            await self._run_bingo_regrade(
                guild_id, message, event, author_id, submission_id, board_before
            )
            return

        caption = (message.content or "").strip() or None
        # What the member wrote, without the bot mention: if the check-in crosses nothing
        # and they said something, it's treated as a regrade request.
        note = caption or ""
        if self.user is not None:
            note = re.sub(rf"<@!?{self.user.id}>", "", note).strip()
        downsized = [_downsize_image(s["bytes"], s["format"]) for s in saved]
        async with message.channel.typing():
            try:
                result = await asyncio.to_thread(
                    bingo_matching.match_bingo, downsized, opens, caption
                )
            except Exception as e:
                logger.error(traceback.format_exc())
                logger.error(f"bingo matching failed for message {message.id}: {e}")
                await asyncio.to_thread(
                    dao.record_event,
                    level="ERROR",
                    category="bingo.match_failed",
                    message=f"bingo matching failed for message {message.id}: {e}",
                    actor=author_id,
                    guild_id=guild_id,
                    context={"message_id": str(message.id)},
                )
                await message.reply(
                    f"<@{author_id}> I couldn\u2019t read that check-in clearly. "
                    "Try again, or ping an admin to review it."
                )
                return

        open_by_key = {sq["cell_key"]: sq for sq in opens}
        # A square the member named (caption or a note in a screenshot) with a valid
        # reason takes priority over a choice that would cross more squares.
        candidates = [
            bingo_scoring.AssignmentCandidate(
                cell=m.cell_key,
                activity_indices=m.activity_indices,
                confidence=m.confidence,
                reason=m.reason,
                requested=m.member_requested,
            )
            for m in result.matches
            if m.cell_key in open_by_key
        ]
        chosen = bingo_scoring.solve_assignment(candidates, lambda c: str(c))
        claim_note = _bingo_claim_note(result, open_by_key)

        # Only ask when nothing matched (see _bingo_checkin_outcome). A question the model
        # wanted to ask on a check-in that earned squares is dropped, but kept in the
        # bingo.checkin log so an admin can still see which square might have been missed.
        # Nothing crossed but the member said something: regrade instead of asking.
        regrade = not chosen and bool(note)
        ask, status = _bingo_checkin_outcome(
            result.needs_clarification and not regrade,
            result.clarification_question,
            bool(chosen),
        )
        asking = ask is not None
        question = ask or ""
        dropped_question = (
            (result.clarification_question or "").strip() or None
            if chosen and result.needs_clarification
            else None
        )
        submission_id = await self._record_bingo_submission(
            guild_id, message, saved, event_id, author_id,
            stats={
                "bingo": True,
                "activities": result.activities,
                "crossed": [str(c.cell) for c in chosen],
                "needs_clarification": result.needs_clarification,
                "clarification_question": question if asking else None,
                "clarification_open": asking,
            },
            status=status,
        )

        crossed: list[dict] = []
        for c in chosen:
            sq = open_by_key[str(c.cell)]
            newly = await asyncio.to_thread(
                bingo_store.add_crossing,
                event_id=event_id,
                user_id=author_id,
                card_key=sq["card_key"],
                cell_index=sq["cell_index"],
                task_id=sq["task_id"],
                submission_id=submission_id,
                reason=c.reason,
            )
            if newly:
                crossed.append(sq)

        await asyncio.to_thread(
            dao.record_event,
            level="INFO",
            category="bingo.checkin",
            message=(
                f"{display_name} crossed {len(crossed)} square(s) on {event_name}"
                if crossed
                else f"{display_name} check-in matched no open squares on {event_name}"
            ),
            actor=author_id,
            guild_id=guild_id,
            context={
                "message_id": str(message.id),
                "event_id": event_id,
                "crossed": [f"{sq['card_key']}:{sq['cell_index']}" for sq in crossed],
                "needs_clarification": result.needs_clarification,
                "dropped_question": dropped_question,
                "claims": [c.model_dump() for c in result.claims],
            },
        )

        reply_hint = (
            "\n-# Reply to this message to answer and I\u2019ll re-check those images."
        )
        if crossed:
            board_after = await asyncio.to_thread(
                bingo_store.member_board_state, event_id, author_id, event_name
            )
            lead = self._bingo_crossed_lead(board_before, board_after, crossed)
            await self._send_bingo_card(
                message, board_after, author_id, display_name, lead, footer=claim_note
            )
            return
        if regrade:
            await self._run_bingo_regrade(
                guild_id, message, event, author_id, submission_id, board_before
            )
            return
        if not asking:
            await self._send_bingo_card(
                message, board_before, author_id, display_name,
                "I logged that, but it didn\u2019t match any open square on your cards yet. "
                "Here\u2019s where you stand:",
                footer=claim_note,
            )
            return
        sent = await message.reply(f"<@{author_id}> {question}{reply_hint}")

        await asyncio.to_thread(dao.set_clarification_message_id, submission_id, str(sent.id))
        await asyncio.to_thread(
            dao.record_event,
            level="INFO",
            category="bingo.needs_clarification",
            message=f"bingo check-in needs clarification: {question}",
            actor=author_id,
            guild_id=guild_id,
            context={
                "message_id": str(message.id),
                "submission_id": submission_id,
                "question": question,
                "crossed": [f"{sq['card_key']}:{sq['cell_index']}" for sq in crossed],
                "reasoning": result.reasoning,
            },
        )

    async def _handle_bingo_clarification_reply(
        self, guild_id: str, message: discord.Message, sub: dict
    ) -> None:
        """Re-check a bingo check-in after the member answers its clarification question.

        Re-runs matching on the stored images with the question and answer. Squares the
        check-in already crossed stay crossed, and the activities backing them can't be
        reused, so the re-check can only add squares. One answer closes the question.
        """
        author_id = str(message.author.id)
        display_name = message.author.display_name
        answer = (message.content or "").strip()
        if not answer:
            return
        submission_id = int(sub["id"])
        event_id = int(sub["event_id"])
        try:
            stats = json.loads(sub["extracted_stats"]) if sub.get("extracted_stats") else {}
        except json.JSONDecodeError:
            stats = {}
        question = str(stats.get("clarification_question") or "")

        active = await asyncio.to_thread(dao.list_active_events, guild_id)
        event = next((e for e in active if int(e["id"]) == event_id), None)
        if event is None:
            await message.reply(
                f"<@{author_id}> that bingo challenge isn\u2019t running anymore, so I can\u2019t "
                "re-check it. An admin can review it from the dashboard."
            )
            return
        event_name = event.get("name") or "Fitness Bingo"

        images: list[tuple[bytes, str]] = []
        for img in await asyncio.to_thread(dao.get_submission_images, submission_id):
            full_path = config.REPO_ROOT / img["image_path"]
            if not full_path.exists():
                await message.reply(
                    f"<@{author_id}> one of the original screenshots is missing, so I can\u2019t "
                    "re-check it. An admin can review it from the dashboard."
                )
                return
            fmt = _STORED_IMAGE_FORMATS.get(full_path.suffix.lower(), "jpeg")
            images.append(_downsize_image(full_path.read_bytes(), fmt))
        if not images:
            await message.reply(
                f"<@{author_id}> I couldn\u2019t find the original images for that check-in. "
                "An admin can review it from the dashboard."
            )
            return

        board_before = await asyncio.to_thread(
            bingo_store.member_board_state, event_id, author_id, event_name
        )
        opens = bingo_store.open_squares(board_before)
        cells = {
            (card["card_key"], cell["index"]): cell
            for card in board_before["cards"]
            if card["available"]
            for cell in card["cells"]
        }
        credited = [
            {
                "cell_key": f"{p['card_key']}:{p['cell_index']}",
                "card_key": p["card_key"],
                "cell_index": int(p["cell_index"]),
                "task": cells[(p["card_key"], int(p["cell_index"]))]["text"],
            }
            for p in await asyncio.to_thread(bingo_store.crossings_for_submission, submission_id)
            if (p["card_key"], int(p["cell_index"])) in cells
        ]

        result: bingo_matching.BingoMatchResult | None = None
        if opens:
            async with message.channel.typing():
                try:
                    result = await asyncio.to_thread(
                        bingo_matching.match_bingo,
                        images,
                        opens,
                        sub.get("raw_text"),
                        credited_squares=credited,
                        clarification=(question, answer),
                    )
                except Exception as e:
                    logger.error(traceback.format_exc())
                    logger.error(f"bingo clarification re-check failed for {submission_id}: {e}")
                    await asyncio.to_thread(
                        dao.record_event,
                        level="ERROR",
                        category="bingo.match_failed",
                        message=f"bingo clarification re-check failed for #{submission_id}: {e}",
                        actor=author_id,
                        guild_id=guild_id,
                        context={"message_id": str(message.id), "submission_id": submission_id},
                    )
                    # The question stays open, so the member can reply again.
                    await message.reply(
                        f"<@{author_id}> something went wrong re-checking that. "
                        "Reply to my question again, or ping an admin to review it."
                    )
                    return

        # Squares this check-in already earned claim their activities first, so a new
        # square can't be backed by an activity that already crossed one.
        crossed: list[dict] = []
        if result is not None:
            credited_keys = {sq["cell_key"] for sq in credited}
            open_by_key = {sq["cell_key"]: sq for sq in opens}

            def _candidate(m: bingo_matching.BingoMatch) -> bingo_scoring.AssignmentCandidate:
                return bingo_scoring.AssignmentCandidate(
                    cell=m.cell_key,
                    activity_indices=m.activity_indices,
                    confidence=m.confidence,
                    reason=m.reason,
                    requested=m.member_requested,
                )

            pinned = bingo_scoring.solve_assignment(
                [_candidate(m) for m in result.matches if m.cell_key in credited_keys],
                lambda c: str(c),
            )
            used = {i for c in pinned for i in c.activity_indices}
            chosen = bingo_scoring.solve_assignment(
                [
                    _candidate(m)
                    for m in result.matches
                    if m.cell_key in open_by_key and not used.intersection(m.activity_indices)
                ],
                lambda c: str(c),
            )
            for c in chosen:
                sq = open_by_key[str(c.cell)]
                newly = await asyncio.to_thread(
                    bingo_store.add_crossing,
                    event_id=event_id,
                    user_id=author_id,
                    card_key=sq["card_key"],
                    cell_index=sq["cell_index"],
                    task_id=sq["task_id"],
                    submission_id=submission_id,
                    reason=c.reason,
                )
                if newly:
                    crossed.append(sq)

        all_crossed = [sq["cell_key"] for sq in credited] + [
            f"{sq['card_key']}:{sq['cell_index']}" for sq in crossed
        ]
        stats.update(
            {
                "crossed": all_crossed,
                "clarification_open": False,
                "clarification_answer": answer[:500],
                "clarification_activities": result.activities if result else [],
                "clarification_crossed": [
                    f"{sq['card_key']}:{sq['cell_index']}" for sq in crossed
                ],
            }
        )
        await asyncio.to_thread(
            bingo_store.update_submission_result,
            submission_id,
            status="approved" if all_crossed else "rejected",
            extracted_stats=stats,
        )
        await asyncio.to_thread(
            dao.record_event,
            level="INFO",
            category="bingo.clarification_resolved",
            message=(
                f"{display_name} answered a bingo question; crossed {len(crossed)} more "
                f"square(s) on {event_name}"
            ),
            actor=author_id,
            guild_id=guild_id,
            context={
                "message_id": str(message.id),
                "submission_id": submission_id,
                "answer": answer[:200],
                "crossed": [f"{sq['card_key']}:{sq['cell_index']}" for sq in crossed],
                "reasoning": result.reasoning if result else None,
            },
        )

        if not crossed:
            if not opens:
                lead = "thanks! Your board is fully crossed already."
            elif credited:
                # Questions asked before the ask-only-when-nothing-matched rule may sit on
                # check-ins that already earned squares; say those still count.
                n = len(credited)
                lead = (
                    f"thanks! The {n} square{'s' if n != 1 else ''} from this check-in still "
                    "count, and that answer didn\u2019t add any more. Here\u2019s where you stand:"
                )
            else:
                lead = (
                    "thanks! Even with that, it doesn\u2019t match an open square, so "
                    "nothing was crossed for this one. Here\u2019s where you stand:"
                )
            await self._send_bingo_card(message, board_before, author_id, display_name, lead)
            return
        board_after = await asyncio.to_thread(
            bingo_store.member_board_state, event_id, author_id, event_name
        )
        lead = "thanks! " + self._bingo_crossed_lead(board_before, board_after, crossed)
        await self._send_bingo_card(message, board_after, author_id, display_name, lead)

    async def _process_workout_images(
        self,
        guild_id: str,
        message: discord.Message,
        attachments: list[discord.Attachment],
    ) -> None:
        """Process all image attachments in a message as ONE vision batch.

        Steps:
        1. Save every image to disk and compute its perceptual hash.
        2. Reject any image whose hash already exists on an APPROVED submission.
           When a hash matches, tell the user and stop — do not partially
           process the batch.
        3. If no active events, insert rejected placeholder rows and stay
           silent (or riff, per ``bot.reply_only_on_challenge_match``).
        4. Otherwise, run vision once over ALL images. Vision returns a
           SessionBatch describing how many sessions are in the batch and
           which images belong to which session.
        5. For each session in the batch, insert one submission (approved
           if a router match, rejected otherwise) plus one submission_images
           row per contributing image. If the batch needs clarification,
           insert all sessions as pending and post the clarification
           question instead of the acknowledgement.
        6. Post one consolidated voice acknowledgement covering the batch.
        """
        author_id = str(message.author.id)

        # Step 1 — save + hash every image
        saved: list[dict] = []  # per-attachment: image_bytes, format, path, hash
        for attachment in attachments:
            fmt = _image_format(attachment)
            if fmt is None:
                continue
            image_bytes = await attachment.read()
            safe_name = re.sub(r"[^\w.\-]", "_", attachment.filename)
            screenshot_path = config.FCB_SCREENSHOTS_DIR / f"{message.id}_{safe_name}"
            screenshot_path.parent.mkdir(parents=True, exist_ok=True)
            screenshot_path.write_bytes(image_bytes)
            rel_image_path = str(screenshot_path.relative_to(config.REPO_ROOT))
            image_hash = await asyncio.to_thread(_phash, image_bytes)
            logger.info(
                f"saved screenshot to {screenshot_path} ({len(image_bytes)} bytes, "
                f"phash={image_hash})"
            )
            saved.append(
                {
                    "bytes": image_bytes,
                    "format": fmt,
                    "path": rel_image_path,
                    "hash": image_hash,
                }
            )

        if not saved:
            return

        # Bingo challenges score by board patterns, not summed metrics, so they take a
        # dedicated path. A bingo square can't be crossed twice, so duplicates are relaxed
        # there: reposting your own screenshot asks for a regrade, a near-match of someone
        # else's screenshot is allowed (and logged), and only an exact copy of someone
        # else's screenshot is turned away.
        active_events = await asyncio.to_thread(dao.list_active_events, guild_id)
        bingo_event_ids = await asyncio.to_thread(bingo_store.get_bingo_event_ids, guild_id)
        bingo_active = [e for e in active_events if int(e["id"]) in bingo_event_ids]
        if bingo_active:
            await self._route_bingo_images(guild_id, message, saved, bingo_active[0], author_id)
            return

        # Step 2 — duplicate check
        dup_map = await asyncio.to_thread(dao.find_duplicate_hashes, [s["hash"] for s in saved])
        if dup_map:
            # Build a human-readable list of dup references. The link
            # points at the original Discord message so anyone in the
            # channel can jump to it. The dashboard link is a fallback
            # for historical rows that lack the guild/channel scope
            # (pre-migration-012 submissions).
            dup_lines: list[str] = []
            for i, s in enumerate(saved):
                if s["hash"] not in dup_map:
                    continue
                original_id = dup_map[s["hash"]]
                orig = await asyncio.to_thread(dao.get_submission, original_id, guild_id=guild_id)
                if (
                    orig is not None
                    and orig.get("guild_id")
                    and orig.get("channel_id")
                    and orig.get("message_id")
                ):
                    # message_id carries a per-image suffix like "_0"
                    # for multi-image submissions; strip it for the URL.
                    orig_msg_id = str(orig["message_id"]).split("_", 1)[0]
                    link = (
                        f"https://discord.com/channels/"
                        f"{orig['guild_id']}/{orig['channel_id']}/{orig_msg_id}"
                    )
                else:
                    link = f"{config.FCB_PUBLIC_BASE_URL}/submissions/{original_id}"
                dup_lines.append(f"image {i + 1} matches submission [#{original_id}]({link})")
            logger.info(f"duplicate detected for message {message.id}: {dup_lines}")
            await asyncio.to_thread(
                dao.record_event,
                level="INFO",
                category="submission.duplicate_rejected",
                message=(
                    f"rejected duplicate images from {message.author.display_name}: "
                    f"{'; '.join(dup_lines)}"
                ),
                actor=author_id,
                guild_id=guild_id,
                context={
                    "message_id": str(message.id),
                    "duplicate_of": dup_map,
                },
            )
            await message.reply(
                f"<@{author_id}> that\u2019s a duplicate. "
                + "\n".join(dup_lines)
                + "\n-# If this is genuinely a different session, an admin "
                "can override from the dashboard."
            )
            return

        # Step 3 — no active events -> insert rejected placeholders, stay silent or riff
        if not active_events:
            for i, s in enumerate(saved):
                suffix = f"_{i}" if len(saved) > 1 else ""
                submission_id = await asyncio.to_thread(
                    dao.insert_submission,
                    guild_id=guild_id,
                    event_id=None,
                    discord_user_id=author_id,
                    message_id=str(message.id) + suffix,
                    channel_id=str(message.channel.id),
                    posted_at=message.created_at.isoformat(),
                    image_path=s["path"],
                    raw_text=message.content or None,
                    extracted_stats=None,
                    status="rejected",
                )
                await asyncio.to_thread(
                    dao.insert_submission_images,
                    submission_id=submission_id,
                    images=[(s["path"], s["hash"])],
                )
            if runtime_config.reply_only_on_challenge_match(guild_id):
                logger.info(f"silent: no active event for message {message.id}")
                await asyncio.to_thread(
                    dao.record_event,
                    level="INFO",
                    category="submission.silent.no_event",
                    message=(
                        f"image(s) from {message.author.display_name} received "
                        f"but no active event; no reply"
                    ),
                    actor=author_id,
                    guild_id=guild_id,
                    context={"message_id": str(message.id)},
                )
                return
            # Fallback: hardcore riff on the first image
            async with message.channel.typing():
                riff_bytes, riff_fmt = _downsize_image(saved[0]["bytes"], saved[0]["format"])
                await self._post_hardcore_riff(
                    guild_id=guild_id,
                    message=message,
                    image_bytes=riff_bytes,
                    image_format=riff_fmt,
                    submission_id=0,
                    reason="no_event",
                )
            return

        primary_hint = active_events[0]

        # Step 4 — one vision call for the whole batch
        async with message.channel.typing():
            downsized: list[tuple[bytes, str]] = [
                _downsize_image(s["bytes"], s["format"]) for s in saved
            ]
            caption = (message.content or "").strip() or None
            try:
                batch = await asyncio.to_thread(
                    vision.extract,
                    downsized,
                    primary_hint["prompt"],
                    caption,
                )
            except Exception as e:
                logger.error(traceback.format_exc())
                logger.error(f"vision extraction failed for message {message.id}: {e}")
                # One placeholder submission per image, all rejected
                for i, s in enumerate(saved):
                    suffix = f"_{i}" if len(saved) > 1 else ""
                    sid = await asyncio.to_thread(
                        dao.insert_submission,
                        guild_id=guild_id,
                        event_id=None,
                        discord_user_id=author_id,
                        message_id=str(message.id) + suffix,
                        channel_id=str(message.channel.id),
                        posted_at=message.created_at.isoformat(),
                        image_path=s["path"],
                        raw_text=message.content or None,
                        extracted_stats={
                            "is_workout_screenshot": False,
                            "notes": f"vision extraction failed: {e}",
                            "confidence": 0.0,
                        },
                        status="rejected",
                    )
                    await asyncio.to_thread(
                        dao.insert_submission_images,
                        submission_id=sid,
                        images=[(s["path"], s["hash"])],
                    )
                await asyncio.to_thread(
                    dao.record_event,
                    level="ERROR",
                    category="submission.silent.vision_failed",
                    message=f"vision failed for message {message.id}: {e}",
                    actor=author_id,
                    guild_id=guild_id,
                    context={"message_id": str(message.id)},
                )
                return

        # Step 5 — insert one submission per session, link images, route
        num_images = len(saved)
        session_records: list[dict] = []
        for sidx, session in enumerate(batch.sessions):
            # Which images belong to this session?
            indices = list(session.image_indices)
            # Defensive: filter out-of-range
            indices = [i for i in indices if 0 <= i < num_images]
            if not indices:
                logger.warning(f"session {sidx} has no valid image_indices; skipping")
                continue
            session_images = [saved[i] for i in indices]

            # Route
            matched_event_ids: list[int] = []
            if session.is_workout_screenshot:
                try:
                    decision = await asyncio.to_thread(
                        router.route_submission,
                        stats=session.model_dump(),
                        events=active_events,
                    )
                    matched_event_ids = decision.matched_event_ids
                    await asyncio.to_thread(
                        dao.record_event,
                        level="INFO",
                        category="router.decision",
                        message=(
                            f"session {sidx}: matched {matched_event_ids} "
                            f"({decision.reasoning})"
                        ),
                        actor="bot",
                        guild_id=guild_id,
                        context={
                            "message_id": str(message.id),
                            "session_index": sidx,
                            "matched_event_ids": matched_event_ids,
                            "reasoning": decision.reasoning,
                        },
                    )
                except Exception as e:
                    logger.error(traceback.format_exc())
                    logger.error(
                        f"router failed for session {sidx} of message " f"{message.id}: {e}"
                    )
                    matched_event_ids = []
                    await asyncio.to_thread(
                        dao.record_event,
                        level="ERROR",
                        category="router.failed",
                        message=f"router failed on session {sidx}: {e}",
                        actor="bot",
                        guild_id=guild_id,
                        context={
                            "message_id": str(message.id),
                            "session_index": sidx,
                        },
                    )

            recognized = session.is_workout_screenshot and bool(matched_event_ids)
            primary_event_id = matched_event_ids[0] if matched_event_ids else None

            # Compute a unique message_id-per-submission (we still need this
            # because the schema has UNIQUE(message_id)). One session per
            # message uses the bare id; multi-session uses "<msgid>_s<sidx>".
            per_sub_msg_id = str(message.id)
            if len(batch.sessions) > 1:
                per_sub_msg_id = f"{message.id}_s{sidx}"

            status = "approved" if recognized else "rejected"
            if batch.needs_clarification:
                status = "pending"

            sid = await asyncio.to_thread(
                dao.insert_submission,
                guild_id=guild_id,
                event_id=primary_event_id,
                discord_user_id=author_id,
                message_id=per_sub_msg_id,
                channel_id=str(message.channel.id),
                posted_at=message.created_at.isoformat(),
                image_path=session_images[0]["path"],  # primary image
                raw_text=message.content or None,
                extracted_stats=session.model_dump(),
                status=status,
            )
            await asyncio.to_thread(
                dao.insert_submission_images,
                submission_id=sid,
                images=[(img["path"], img["hash"]) for img in session_images],
            )
            for i, eid in enumerate(matched_event_ids):
                await asyncio.to_thread(
                    dao.link_submission_to_event,
                    submission_id=sid,
                    event_id=eid,
                    is_primary=(i == 0),
                )

            session_records.append(
                {
                    "submission_id": sid,
                    "session_index": sidx,
                    "session": session,
                    "matched_event_ids": matched_event_ids,
                    "status": status,
                    "recognized": recognized,
                }
            )

        # If clarification is needed, post the question and skip the ack
        if batch.needs_clarification and batch.clarification_question:
            pending_ids = [r["submission_id"] for r in session_records]
            clarification_msg = await message.reply(
                f"<@{author_id}> {batch.clarification_question}\n"
                f"-# Reply to this message to clarify and I\u2019ll score it. "
                f"(submissions #{', #'.join(str(s) for s in pending_ids)})"
            )
            # Store the message id on every pending submission so any of them
            # can be found by the reply handler
            for sid in pending_ids:
                await asyncio.to_thread(
                    dao.set_clarification_message_id,
                    sid,
                    str(clarification_msg.id),
                )
            await asyncio.to_thread(
                dao.record_event,
                level="INFO",
                category="submission.needs_clarification",
                message=(f"batch needs clarification: {batch.clarification_question}"),
                actor=author_id,
                guild_id=guild_id,
                context={
                    "message_id": str(message.id),
                    "submission_ids": pending_ids,
                    "question": batch.clarification_question,
                    "reasoning": batch.reasoning,
                },
            )
            return

        # Step 6 — consolidated voice ack for approved sessions
        approved = [r for r in session_records if r["recognized"]]
        if not approved:
            if runtime_config.reply_only_on_challenge_match(guild_id):
                await asyncio.to_thread(
                    dao.record_event,
                    level="INFO",
                    category="submission.silent.no_match",
                    message=(f"no session in batch matched; " f"reasoning={batch.reasoning!r}"),
                    actor=author_id,
                    guild_id=guild_id,
                    context={
                        "message_id": str(message.id),
                        "submission_ids": [r["submission_id"] for r in session_records],
                    },
                )
                return
            # Riff on the first image
            async with message.channel.typing():
                riff_bytes, riff_fmt = _downsize_image(saved[0]["bytes"], saved[0]["format"])
                await self._post_hardcore_riff(
                    guild_id=guild_id,
                    message=message,
                    image_bytes=riff_bytes,
                    image_format=riff_fmt,
                    submission_id=session_records[0]["submission_id"] if session_records else 0,
                    reason="no_match",
                )
            return

        # Voice line: use the first approved session\u2019s stats, or combine
        # for multi-session batches
        matched_by_id = {int(e["id"]): e for e in active_events}
        if len(approved) == 1:
            r = approved[0]
            stats_for_voice = r["session"]
            primary_event = matched_by_id.get(r["matched_event_ids"][0], active_events[0])
        else:
            total_stats: dict[str, float] = {}
            for r in approved:
                for key in (
                    "elevation_gain_feet",
                    "duration_seconds",
                    "distance_miles",
                    "calories",
                    "reps",
                    "volume_lb",
                ):
                    val = getattr(r["session"], key, None)
                    if val:
                        total_stats[key] = total_stats.get(key, 0.0) + float(val)
            base = approved[0]["session"].model_dump()
            stats_for_voice = WorkoutStats(**{**base, **total_stats})
            primary_event = matched_by_id.get(approved[0]["matched_event_ids"][0], active_events[0])

        async with message.channel.typing():
            voice_line = await asyncio.to_thread(
                voice.acknowledge_workout,
                guild_id=guild_id,
                user_display_name=message.author.display_name,
                event_name=primary_event["name"],
                event_prompt=primary_event["prompt"],
                stats=stats_for_voice.model_dump(),
            )

        summaries = [_summarize_stats(r["session"]) for r in approved]
        sub_ids = [r["submission_id"] for r in approved]

        if len(approved) == 1:
            footer = summaries[0] + f" \u00b7 submission #{sub_ids[0]}"
        else:
            footer = (
                f"{len(approved)} sessions logged \u00b7 "
                f"submissions #{', #'.join(str(s) for s in sub_ids)}"
            )

        credit_summary = _summarize_event_credits(approved, matched_by_id)
        await message.reply(
            f"<@{author_id}> {voice_line}\n-# {footer}\n-# {credit_summary}",
            allowed_mentions=discord.AllowedMentions(
                everyone=False, users=True, roles=False, replied_user=False
            ),
        )

        await asyncio.to_thread(
            dao.record_event,
            level="INFO",
            category="submission.approved",
            message=(
                f"batch approved: {len(approved)}/{len(session_records)} session(s) "
                f"matched active events"
            ),
            actor=author_id,
            guild_id=guild_id,
            context={
                "message_id": str(message.id),
                "submission_ids": sub_ids,
                "reasoning": batch.reasoning,
            },
        )

    async def _handle_clarification_reply(
        self, guild_id: str, message: discord.Message, pending_subs: list[dict]
    ) -> None:
        """Re-process a batch after the user answers the clarification question.

        Re-runs vision on the original images with the user\u2019s answer
        appended to the event prompt, then finalizes every pending
        submission in the batch. Sessions may resplit — pending rows may
        end up approved, rejected, or (rarely) stay pending if vision
        still can\u2019t decide.
        """
        author_id = str(message.author.id)
        clarification_text = message.content.strip()

        # Collect all images across the pending submissions in order
        image_records: list[dict] = []
        seen_paths: set[str] = set()
        for sub in pending_subs:
            for img in dao.get_submission_images(sub["id"]):
                if img["image_path"] in seen_paths:
                    continue
                seen_paths.add(img["image_path"])
                image_records.append(img)

        if not image_records:
            await message.reply(
                "I couldn\u2019t find the original images for that batch. "
                "An admin can review from the dashboard."
            )
            return

        # Read the images from disk
        images: list[tuple[bytes, str]] = []
        for img in image_records:
            full_path = config.REPO_ROOT / img["image_path"]
            if not full_path.exists():
                await message.reply(
                    "One of the original screenshots is missing from disk. "
                    "An admin can review from the dashboard."
                )
                return
            image_bytes = full_path.read_bytes()
            ext = full_path.suffix.lower()
            fmt_map = {
                ".jpg": "jpeg",
                ".jpeg": "jpeg",
                ".png": "png",
                ".gif": "gif",
                ".webp": "webp",
            }
            fmt = fmt_map.get(ext, "jpeg")
            image_bytes, fmt = _downsize_image(image_bytes, fmt)
            images.append((image_bytes, fmt))

        active_events = await asyncio.to_thread(dao.list_active_events, guild_id)
        if not active_events:
            await message.reply(
                "There\u2019s no active challenge right now. Your submissions " "stay pending."
            )
            return

        primary_hint = active_events[0]
        augmented_prompt = (
            f"{primary_hint['prompt']}\n\n"
            f"USER CLARIFICATION: The user was asked about ambiguity in these "
            f'screenshots and replied: "{clarification_text}"\n'
            f"Use this information to resolve the ambiguity and split the images "
            f"into sessions accordingly. Do NOT set needs_clarification=true — "
            f"the user has already answered."
        )

        async with message.channel.typing():
            try:
                batch = await asyncio.to_thread(vision.extract, images, augmented_prompt)
            except Exception as e:
                logger.error(traceback.format_exc())
                logger.error(f"re-extraction failed for clarification reply {message.id}: {e}")
                await message.reply(
                    "Something went wrong re-processing the screenshots. "
                    "An admin can review from the dashboard."
                )
                return

            # Finalize: we now have N pending submissions and vision returned
            # M sessions. We update up to min(N, M) submissions in place and
            # reject any extras.
            finalized: list[dict] = []
            for sidx, session in enumerate(batch.sessions):
                if sidx >= len(pending_subs):
                    # Vision produced more sessions than we have pending rows
                    # (rare) — log and stop.
                    logger.warning(
                        f"clarification produced {len(batch.sessions)} sessions "
                        f"but only {len(pending_subs)} pending submissions exist; "
                        f"session {sidx} dropped"
                    )
                    break

                sub = pending_subs[sidx]
                sid = sub["id"]

                matched_event_ids: list[int] = []
                if session.is_workout_screenshot:
                    try:
                        decision = await asyncio.to_thread(
                            router.route_submission,
                            stats=session.model_dump(),
                            events=active_events,
                        )
                        matched_event_ids = decision.matched_event_ids
                    except Exception as e:
                        logger.error(traceback.format_exc())
                        logger.error(f"router failed on clarification re-run for #{sid}: {e}")

                recognized = session.is_workout_screenshot and bool(matched_event_ids)
                new_status = "approved" if recognized else "rejected"

                await asyncio.to_thread(
                    dao.update_submission_after_clarification,
                    submission_id=sid,
                    status=new_status,
                    event_ids=matched_event_ids,
                    extracted_stats=session.model_dump(),
                    reviewed_by="bot",
                )
                finalized.append(
                    {
                        "submission_id": sid,
                        "session": session,
                        "matched_event_ids": matched_event_ids,
                        "status": new_status,
                        "recognized": recognized,
                    }
                )

            # If vision produced fewer sessions than pending rows, reject
            # the extras.
            for extra in pending_subs[len(batch.sessions) :]:
                await asyncio.to_thread(
                    dao.update_submission_after_clarification,
                    submission_id=extra["id"],
                    status="rejected",
                    event_ids=[],
                    extracted_stats={
                        "is_workout_screenshot": False,
                        "notes": "merged into another session after clarification",
                        "confidence": 0.0,
                    },
                    reviewed_by="bot",
                )

            await asyncio.to_thread(
                dao.record_event,
                level="INFO",
                category="submission.clarification_resolved",
                message=(
                    f"batch resolved after clarification into " f"{len(batch.sessions)} session(s)"
                ),
                actor=author_id,
                guild_id=guild_id,
                context={
                    "clarification": clarification_text[:200],
                    "submission_ids": [f["submission_id"] for f in finalized],
                    "outcomes": [f["status"] for f in finalized],
                    "reasoning": batch.reasoning,
                },
            )

            approved = [f for f in finalized if f["recognized"]]
            if not approved:
                await message.reply(
                    "Thanks for clarifying! After re-checking, this doesn\u2019t "
                    "match an active challenge. An admin can review if needed."
                )
                return

            matched_by_id = {int(e["id"]): e for e in active_events}
            if len(approved) == 1:
                stats_for_voice = approved[0]["session"]
                primary_event = matched_by_id.get(
                    approved[0]["matched_event_ids"][0], active_events[0]
                )
            else:
                total_stats: dict[str, float] = {}
                for r in approved:
                    for key in (
                        "elevation_gain_feet",
                        "duration_seconds",
                        "distance_miles",
                        "calories",
                        "reps",
                        "volume_lb",
                    ):
                        val = getattr(r["session"], key, None)
                        if val:
                            total_stats[key] = total_stats.get(key, 0.0) + float(val)
                base = approved[0]["session"].model_dump()
                stats_for_voice = WorkoutStats(**{**base, **total_stats})
                primary_event = matched_by_id.get(
                    approved[0]["matched_event_ids"][0], active_events[0]
                )

            voice_line = await asyncio.to_thread(
                voice.acknowledge_workout,
                guild_id=guild_id,
                user_display_name=message.author.display_name,
                event_name=primary_event["name"],
                event_prompt=primary_event["prompt"],
                stats=stats_for_voice.model_dump(),
            )
            sub_ids = [r["submission_id"] for r in approved]
            summaries = [_summarize_stats(r["session"]) for r in approved]
            if len(approved) == 1:
                footer = summaries[0] + f" \u00b7 submission #{sub_ids[0]}"
            else:
                footer = (
                    f"{len(approved)} sessions logged \u00b7 "
                    f"submissions #{', #'.join(str(s) for s in sub_ids)}"
                )
            credit_summary = _summarize_event_credits(approved, matched_by_id)
            await message.reply(
                f"<@{author_id}> {voice_line}\n-# {footer}\n-# {credit_summary}",
                allowed_mentions=discord.AllowedMentions(
                    everyone=False, users=True, roles=False, replied_user=False
                ),
            )


def run() -> None:
    """Blocking entrypoint: connect and dispatch until interrupted."""
    client = FCBClient(intents=_intents())
    client.run(config.DISCORD_BOT_TOKEN, log_handler=None)
