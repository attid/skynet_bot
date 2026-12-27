"""One-off: pull the recent history of an agent group into the archive.

The archive starts when a group is served by an agent. This script backfills what
was said before: it reads the messages through the bot's MTProto session and stores
them the way the history middleware does.

Bots cannot list the history of a chat, but they can read a message of a supergroup
by its id. So the ids are enumerated backwards from the newest message of the group
until the window of days is covered; deleted ids come back empty. The files keep the
bot's own file ids and stay downloadable.

    docker compose run --rm bot uv run --no-sync python -m scripts.agent_history_backfill \\
        --chat -1001800264199 --days 30

Messages of bots are not carried over (the archive keeps what people say and what
the bot archives on its own); ``--include-bots`` changes that. ``--dry-run`` only
counts. The script can be stopped and started again: what is archived already is
not written twice.
"""

import argparse
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from loguru import logger

from db.repositories import AUTHOR_ANONYMOUS, AUTHOR_BOT, AUTHOR_CHANNEL, AUTHOR_USER, AgentMessageRecord
from other.bot_marker import strip_marker
from other.pyro_tools import get_pyro_app
from services.agent_history_service import AgentHistoryService, HistoryFilter
from services.repositories.agent_messages import AgentMessagesRepositoryAdapter
from db.session import AsyncSessionPool

DEFAULT_DAYS = 30
#: The most ids ``channels.getMessages`` takes at once.
IDS_PER_REQUEST = 200
#: Seconds between requests: Telegram answers a burst of GetMessages with a long flood wait.
DEFAULT_PAUSE_SECONDS = 2.0
#: How many empty probes in a row mean "no messages beyond this id".
_MISSES_TO_STOP = 3
_MAX_SPAN = 1_000_000
#: How far back an anchor id is looked for in the archive.
_ANCHOR_LOOKBACK_DAYS = 7


@dataclass
class BackfillReport:
    """What a run did. No message text is ever kept here or logged."""

    requests: int = 0
    #: Ids asked about by the backfill itself.
    read: int = 0
    #: Messages that exist.
    found: int = 0
    #: Service messages, bots when they are left out.
    skipped: int = 0
    #: Records handed to the archive.
    stored: int = 0
    newest_id: int | None = None
    oldest: datetime | None = None


def window_start(days: int, now: datetime | None = None) -> datetime:
    """The moment the window opens: ``days`` back from now, UTC."""
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc) - timedelta(days=days)


def _utc(value: datetime) -> datetime:
    """A Telegram time in UTC. Pyrogram hands out naive timestamps in the local time of the
    machine (UTC in a container, something else on a laptop): a naive value is local time."""
    if value.tzinfo is None:
        value = value.astimezone()
    return value.astimezone(timezone.utc)


def exists(message: Any) -> bool:
    """A message that is there; a deleted id comes back without a date."""
    return getattr(message, "date", None) is not None


def is_content(message: Any, include_bots: bool = False) -> bool:
    """Whether the message belongs in the archive: said by a person, not a service event."""
    if not exists(message) or getattr(message, "service", None) is not None:
        return False
    user = getattr(message, "from_user", None)
    if not include_bots and user is not None and getattr(user, "is_bot", False):
        return False
    return True


def author_type_of(message: Any) -> str:
    """Who speaks: a member, the bot, a channel, or an anonymous administrator."""
    sender = getattr(message, "sender_chat", None)
    if sender is not None:
        return AUTHOR_CHANNEL if getattr(sender, "type", None) == "channel" else AUTHOR_ANONYMOUS
    user = getattr(message, "from_user", None)
    return AUTHOR_BOT if user is not None and getattr(user, "is_bot", False) else AUTHOR_USER


def _full_name(user: Any) -> str | None:
    if user is None:
        return None
    parts = [getattr(user, "first_name", None), getattr(user, "last_name", None)]
    return " ".join(part for part in parts if part) or None


def _attachment(kind: str, file: Any, *, name: str | None = None, mime_type: str | None = None) -> dict[str, Any]:
    return {
        "type": kind,
        "file_id": getattr(file, "file_id", None),
        "file_unique_id": getattr(file, "file_unique_id", None),
        "name": name,
        "mime_type": mime_type,
        "size": getattr(file, "file_size", None),
    }


def attachments_from(message: Any) -> list[dict[str, Any]]:
    """Metadata of the files of a message, in the shape of the archive; a photo as its largest size."""
    out: list[dict[str, Any]] = []
    photo = getattr(message, "photo", None) or []
    if photo:
        out.append(_attachment("photo", photo[-1]))
    document = getattr(message, "document", None)
    if document is not None:
        out.append(
            _attachment(
                "document",
                document,
                name=getattr(document, "file_name", None),
                mime_type=getattr(document, "mime_type", None),
            )
        )
    for kind in ("video", "animation", "audio"):
        file = getattr(message, kind, None)
        if file is not None:
            out.append(
                _attachment(
                    kind, file, name=getattr(file, "file_name", None), mime_type=getattr(file, "mime_type", None)
                )
            )
    voice = getattr(message, "voice", None)
    if voice is not None:
        out.append(_attachment("voice", voice, mime_type=getattr(voice, "mime_type", None)))
    video_note = getattr(message, "video_note", None)
    if video_note is not None:
        out.append(_attachment("video_note", video_note))
    sticker = getattr(message, "sticker", None)
    if sticker is not None:
        out.append(_attachment("sticker", sticker))
    return out


def record_from(message: Any, chat_id: int) -> AgentMessageRecord:
    """The archive record of a message read through MTProto.

    The topic of a forum message is not exposed by this Pyrogram version, so
    ``thread_id`` stays empty for a backfilled record.
    """
    user = getattr(message, "from_user", None)
    sender = getattr(message, "sender_chat", None)
    edit_date = getattr(message, "edit_date", None)
    text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
    return AgentMessageRecord(
        chat_id=chat_id,
        message_id=message.id,
        date=_utc(message.date),
        edited_at=_utc(edit_date) if edit_date is not None else None,
        thread_id=None,
        author_type=author_type_of(message),
        user_id=getattr(user, "id", None),
        username=getattr(user, "username", None),
        full_name=_full_name(user),
        sender_chat_id=getattr(sender, "id", None),
        text=strip_marker(text) or "",
        reply_to_message_id=getattr(message, "reply_to_message_id", None),
        media_group_id=getattr(message, "media_group_id", None),
        attachments=attachments_from(message),
    )


async def _existing_ids(client: Any, chat_id: int, lower: int, upper: int, pause: float = 0.0) -> list[int]:
    """The ids in ``[lower, upper]`` that still have a message, asked in requests of ``IDS_PER_REQUEST``."""
    if upper < lower:
        return []
    found: list[int] = []
    for chunk_start in range(lower, upper + 1, IDS_PER_REQUEST):
        if pause:
            await asyncio.sleep(pause)
        chunk_end = min(chunk_start + IDS_PER_REQUEST - 1, upper)
        messages = await client.get_messages(chat_id, message_ids=list(range(chunk_start, chunk_end + 1)))
        found.extend(message.id for message in messages if exists(message))
    return sorted(found)


async def newest_message_id(client: Any, chat_id: int, start: int = 1, pause: float = 0.0) -> int | None:
    """The newest message id of the group at or after ``start``; ``None`` when there is none.

    Each probe is a whole request of ids and the step doubles, until a few probes
    in a row come back empty. The gap between the last hit and the first empty
    probe is then halved down to a couple of requests and read out upwards until
    two requests in a row are empty: that is the top, whatever got deleted there.
    """
    if not await _existing_ids(client, chat_id, start, start, pause):
        first = await _existing_ids(client, chat_id, start, start + IDS_PER_REQUEST - 1, pause)
        if not first:
            return None
        start = first[0]
    newest, step, misses, first_empty = start, IDS_PER_REQUEST, 0, None
    while misses < _MISSES_TO_STOP and step <= _MAX_SPAN:
        found = await _existing_ids(client, chat_id, newest + step, newest + step + IDS_PER_REQUEST - 1, pause)
        if found:
            newest, misses, first_empty = max(found), 0, None
        else:
            misses += 1
            first_empty = newest + step if first_empty is None else first_empty
        step *= 2
    if first_empty is None:
        return newest
    low, high = newest, first_empty  # an id that exists, and the start of a request known to be empty
    while high - low > 2 * IDS_PER_REQUEST:
        middle = (low + high) // 2
        found = await _existing_ids(client, chat_id, middle, middle + IDS_PER_REQUEST - 1, pause)
        if found:
            low = max(found)
        else:
            high = middle
    empty_in_a_row, lower = 0, low + 1
    while empty_in_a_row < 2:
        found = await _existing_ids(client, chat_id, lower, lower + IDS_PER_REQUEST - 1, pause)
        if found:
            low, empty_in_a_row = max(found), 0
        else:
            empty_in_a_row += 1
        lower += IDS_PER_REQUEST
    return low


async def backfill(
    client: Any,
    repository: Any,
    chat_id: int,
    *,
    days: int = DEFAULT_DAYS,
    latest: int | None = None,
    include_bots: bool = False,
    dry_run: bool = False,
    pause: float = DEFAULT_PAUSE_SECONDS,
    start: int = 1,
    now: datetime | None = None,
) -> BackfillReport:
    """Read the group backwards from ``latest`` (or its newest message) to the start of the window.

    Only what people said inside the window is handed to the archive; the upsert
    of the archive makes a repeated run harmless.
    """
    since = window_start(days, now)
    report = BackfillReport()
    upper = latest if latest is not None else await newest_message_id(client, chat_id, start, pause)
    if upper is None:
        return report
    report.newest_id = upper
    while upper >= 1:
        lower = max(1, upper - IDS_PER_REQUEST + 1)
        if pause:
            await asyncio.sleep(pause)
        messages = await client.get_messages(chat_id, message_ids=list(range(lower, upper + 1)))
        report.requests += 1
        report.read += upper - lower + 1
        # Newest first: ids grow with time, so the first message older than the
        # window means that everything below it is older too.
        for message in sorted((m for m in messages if exists(m)), key=lambda m: -m.id):
            report.found += 1
            dated = _utc(message.date)
            if dated < since:
                return report
            if not is_content(message, include_bots):
                report.skipped += 1
                continue
            if not dry_run:
                await repository.upsert(record_from(message, chat_id))
            report.stored += 1
            report.oldest = dated if report.oldest is None else min(report.oldest, dated)
        upper = lower - 1
    return report


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Backfill the archive of an agent group from the chat history.")
    parser.add_argument("--chat", type=int, required=True, help="id of the group, e.g. -1001800264199")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS, help="how far back to read, in days (default 30)")
    parser.add_argument("--latest", type=int, default=None, help="the newest message id to start from (default: found)")
    parser.add_argument("--include-bots", action="store_true", help="carry over the messages of bots as well")
    parser.add_argument("--dry-run", action="store_true", help="count only, write nothing")
    parser.add_argument("--pause", type=float, default=DEFAULT_PAUSE_SECONDS, help="seconds between requests")
    return parser


async def _anchor(repository: Any, chat_id: int, now: datetime) -> int:
    """A message id known to exist: a recent one from the archive, or the first message of the group."""
    history = AgentHistoryService(repository)
    try:
        page = await history.page(
            chat_id,
            HistoryFilter(
                date_from=now - timedelta(days=_ANCHOR_LOOKBACK_DAYS),
                date_to=None,
                user_id=None,
                files_only=False,
                media_group_id=None,
            ),
            None,
            1,
        )
    except Exception as exc:
        logger.warning("archive anchor is unavailable, starting from the first message: {}", type(exc).__name__)
        return 1
    return max((record.message_id for record in page.messages), default=1)


async def run(args: argparse.Namespace, *, client_factory: Any = get_pyro_app, repository: Any = None) -> int:
    """The whole run; returns the exit code."""
    if args.chat not in AgentHistoryService.archived_chats():
        logger.error("chat {} is served by no agent: the archive would never be read", args.chat)
        return 2
    now = datetime.now(timezone.utc)
    if repository is None:
        repository = AgentMessagesRepositoryAdapter(AsyncSessionPool)
    start = await _anchor(repository, args.chat, now)
    client = client_factory()
    await client.start()
    try:
        report = await backfill(
            client,
            repository,
            args.chat,
            days=args.days,
            latest=args.latest,
            include_bots=args.include_bots,
            dry_run=args.dry_run,
            pause=args.pause,
            start=start,
            now=now,
        )
    finally:
        await client.stop()
    logger.info(
        "history backfill of chat {}: requests={} read={} found={} skipped={} stored={}{} newest_id={} oldest={}",
        args.chat,
        report.requests,
        report.read,
        report.found,
        report.skipped,
        report.stored,
        " (dry run)" if args.dry_run else "",
        report.newest_id,
        report.oldest.isoformat(timespec="seconds") if report.oldest else None,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(run(_parser().parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
