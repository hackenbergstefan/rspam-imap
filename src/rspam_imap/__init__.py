import asyncio
import datetime
import email
import email.utils
import imaplib
import logging
from collections.abc import Generator
from contextlib import contextmanager
from email.message import EmailMessage
from http import HTTPStatus
from pathlib import Path
from typing import Literal

import aiohttp
import yaml

from . import config

_log = logging.getLogger(__name__)


class RspamImapError(Exception):
    pass


def imap_replace(  # noqa: PLR0913
    conn: imaplib.IMAP4_SSL,
    folder: str,
    msgid: int,
    message: EmailMessage,
    flags_add: str = "",
    flags_remove: str = "",
    *,
    dry_run: bool = False,
) -> None:
    """
    Replace a message in IMAP by appending a new one and deleting the old one.

    NOTE: EXPUNGE must be called separately after this function to actually
    remove the old message.
    """
    # Get flags and internal date from original message
    result, data = conn.fetch(str(msgid), "(FLAGS INTERNALDATE)")
    if result != "OK":
        raise RspamImapError(f"Failed to fetch message {msgid} for replace")
    flags = {f.decode() for f in imaplib.ParseFlags(data[0])}
    internaldate = imaplib.Internaldate2tuple(data[0])

    # Modify flags
    flags |= set(flags_add.split())
    flags -= set(flags_remove.split())
    flags -= {"\\Recent"}  # Recent flag cannot be set manually

    _log.info(
        ("[DRY RUN] " if dry_run else "")
        + f"Replace {msgid} with {message.get('Message-ID')} "
        f"'{email_subject(message)}' ({flags}) in {folder}"
    )
    if dry_run:
        return

    # Append new message with same/modified flags and internal date
    result = conn.append(
        folder,
        " ".join(flags),
        internaldate,
        message.as_bytes(),
    )
    if result[0] != "OK":
        raise RspamImapError(f"Failed to append replaced message {msgid}")

    # Delete original message
    result = conn.store(str(msgid), "+FLAGS", "\\Deleted")
    if result[0] != "OK":
        raise RspamImapError(f"Failed to mark original message {msgid} as deleted")


def email_date(message: EmailMessage) -> datetime.datetime:
    """Return the email date as a datetime."""
    date = message.get("Date")
    return (
        email.utils.parsedate_to_datetime(date)
        if date
        else datetime.datetime.fromtimestamp(0, datetime.UTC)
    )


def email_from(message: EmailMessage) -> tuple[str, str]:
    return email.utils.parseaddr(message.get("From", ""))


def email_subject(message: EmailMessage) -> str:
    return " ".join(str(message.get("Subject", "")).splitlines())


def email_log_repr(message: EmailMessage) -> str:
    mail_from = email_from(message)
    mail_date = email_date(message)
    return f"{mail_from[0]}<{mail_from[1]}> ({mail_date}) '{email_subject(message)}'"


class RspamImap:
    def __init__(  # noqa: PLR0913
        self,
        name: str,
        imap_server: str,
        imap_user: str,
        imap_password: str,
        rspamd_url: str = "http://localhost:11334",
        rspamd_password: str = "123",  # noqa: S107
        score_delete: float = 15.0,
        score_move: float = 5.0,
        spam_folder: str = "INBOX.Spam",
        ham_folder: str = "INBOX.Ham",
        spam_delete_after: int = 30,
        blacklist_file: Path | None = None,
        last_run: datetime.datetime = datetime.datetime(
            1970, 1, 1, tzinfo=datetime.UTC
        ),
        *,
        dry_run: bool = False,
    ) -> None:
        self.name = name
        self.imap_server = imap_server
        self.imap_user = imap_user
        self.imap_password = imap_password
        self.rspamd_url = rspamd_url
        self.rspamd_password = rspamd_password
        self.score_delete = score_delete
        self.score_move = score_move
        self.spam_folder = spam_folder
        self.ham_folder = ham_folder
        self.spam_delete_after = spam_delete_after
        self.dry_run = dry_run
        self.last_run = last_run
        self.blacklist_file = blacklist_file
        self.spam_processed = set()

    @contextmanager
    def imap(self) -> Generator[imaplib.IMAP4_SSL, None, None]:
        with imaplib.IMAP4_SSL(self.imap_server) as imap:
            imap.login(self.imap_user, self.imap_password)
            yield imap

    async def _rspam_learn(
        self, message: EmailMessage, type: Literal["spam", "ham"]
    ) -> None:
        try:
            if self.dry_run:
                _log.info(
                    "[DRY RUN] Would learn %s message: %s '%s'",
                    type,
                    message.get("Message-ID"),
                    email_subject(message),
                )
                return
            async with (
                aiohttp.ClientSession() as session,
                session.post(
                    f"{self.rspamd_url}/learn{type}",
                    headers={
                        "Password": self.rspamd_password,
                    },
                    data=message.as_bytes(),
                ) as response,
            ):
                _log.info(
                    "Learned %s message: %s",
                    type,
                    email_log_repr(message),
                )
                if response.status not in (HTTPStatus.OK, HTTPStatus.ALREADY_REPORTED):
                    raise RspamImapError(f"Failed to learn {type}: {response.status}")
        except aiohttp.ClientResponseError as e:
            _log.warning(
                "Failed to learn message: %s -> %s",
                email_log_repr(message),
                e,
            )

    async def _rspam_check(self, message: EmailMessage) -> dict:
        try:
            async with (
                aiohttp.ClientSession() as session,
                session.post(
                    f"{self.rspamd_url}/checkv2",
                    headers={
                        "Password": self.rspamd_password,
                    },
                    data=message.as_bytes(),
                ) as response,
            ):
                if response.status != HTTPStatus.OK:
                    raise RspamImapError(f"Failed to check message: {response.status}")
                if _log.getEffectiveLevel() >= logging.INFO:
                    _log.info(
                        "Checked message: %s -> %s",
                        email_log_repr(message),
                        (await response.json())["score"],
                    )
                _log.debug(
                    "Checked message: %s -> %s",
                    email_log_repr(message),
                    await response.json(),
                )
                return await response.json()
        except aiohttp.ClientResponseError as e:
            _log.warning(
                "Failed to check message: %s -> %s",
                email_log_repr(message),
                e,
            )

    def _iter_mails(
        self,
        conn: imaplib.IMAP4_SSL,
    ) -> Generator[tuple[int, EmailMessage], None, None]:
        result, data = conn.search(None, "ALL")
        if result != "OK":
            raise RspamImapError("Failed to search spam folder")
        for num in data[0].split():
            res, value = conn.fetch(num, "BODY.PEEK[]")
            if res != "OK":
                raise RspamImapError(f"Failed to fetch message {num.decode()}")
            message = email.message_from_bytes(value[0][1])
            yield (int(num), message)

    async def learn_spam(self) -> None:
        _log.info(f"{self.name}: learn_spam")
        with self.imap() as conn:
            conn.select(self.spam_folder)

            async def process_spam(msgid: int, message: EmailMessage) -> None:
                await self._rspam_learn(message, "spam")
                message["X-Spam"] = "YES"
                imap_replace(
                    conn,
                    self.spam_folder,
                    msgid,
                    message,
                    flags_add="\\Seen $Junk",
                    dry_run=self.dry_run,
                )
                self.blacklist_add(email_from(message)[1])
                if id := message.get("Message-ID"):
                    self.spam_processed.add(id)

            await asyncio.gather(
                *(
                    process_spam(msgid, message)
                    for msgid, message in self._iter_mails(conn)
                    if message.get("Message-ID") not in self.spam_processed
                )
            )
            result = conn.expunge()
            if result[0] != "OK":
                raise RspamImapError("Failed to expunge")

    async def learn_ham(self) -> None:
        _log.info(f"{self.name}: learn_ham")
        with self.imap() as conn:
            conn.select(self.ham_folder)

            async def process_ham(msgid: int, message: EmailMessage) -> None:
                await self._rspam_learn(message, "ham")
                message["X-Spam"] = "NO"
                imap_replace(conn, "INBOX", msgid, message, dry_run=self.dry_run)
                self.blacklist_remove(email_from(message)[1])

            await asyncio.gather(
                *(
                    process_ham(msgid, message)
                    for msgid, message in self._iter_mails(conn)
                )
            )
            result = conn.expunge()
            if result[0] != "OK":
                raise RspamImapError("Failed to expunge")

    def cleanup_spam(self) -> None:
        _log.info(f"{self.name}: cleanup_spam")
        date_delete_before = datetime.datetime.now(datetime.UTC) - datetime.timedelta(
            days=self.spam_delete_after
        )
        with self.imap() as conn:
            conn.select(self.spam_folder)
            for msgid, message in self._iter_mails(conn):
                if email_date(message) < date_delete_before:
                    _log.info(
                        ("[DRY RUN] " if self.dry_run else "")
                        + "Deleting spam message %s",
                        email_log_repr(message),
                    )
                    if self.dry_run:
                        continue
                    result = conn.store(str(msgid), "+FLAGS", "\\Deleted")
                    if result[0] != "OK":
                        raise RspamImapError(
                            f"Failed to mark message {msgid} as deleted"
                        )

            result = conn.expunge()
            if result[0] != "OK":
                raise RspamImapError(f"Failed to expunge message {msgid}")

    async def check(self) -> None:
        _log.info(f"{self.name}: check")
        with self.imap() as conn:
            conn.select("INBOX")

            async def process_check(msgid: int, message: EmailMessage) -> None:
                del message["X-Spam"]
                result = await self._rspam_check(message)
                if result["score"] >= self.score_delete:
                    _log.info(
                        ("[DRY RUN] " if self.dry_run else "")
                        + "Deleting message %s with score %.2f",
                        email_log_repr(message),
                        result["score"],
                    )
                    if self.dry_run:
                        return
                    result = conn.store(str(msgid), "+FLAGS", "\\Deleted")
                    if result[0] != "OK":
                        raise RspamImapError(
                            f"Failed to mark message {msgid} as deleted"
                        )
                elif result["score"] >= self.score_move:
                    _log.info(
                        ("[DRY RUN] " if self.dry_run else "")
                        + "Moving message %s to spam with score %.2f",
                        email_log_repr(message),
                        result["score"],
                    )
                    message["X-Spam"] = "YES"
                    imap_replace(
                        conn,
                        self.spam_folder,
                        msgid,
                        message,
                        flags_add="\\Seen $Junk",
                        dry_run=self.dry_run,
                    )

            await asyncio.gather(
                *(
                    process_check(msgid, message)
                    for msgid, message in self._iter_mails(conn)
                    if email_date(message) > self.last_run
                )
            )
            result = conn.expunge()
            if result[0] != "OK":
                raise RspamImapError("Failed to expunge")

    def blacklist_add(self, email_address: str) -> None:
        if not self.blacklist_file:
            return
        _log.info(
            ("[DRY RUN] " if self.dry_run else "")
            + f"Adding {email_address} to blacklist {self.blacklist_file}"
        )
        if self.dry_run:
            return
        blacklist = self.blacklist_file.read_text().splitlines()
        if email_address not in blacklist:
            blacklist.append(email_address)
            self.blacklist_file.write_text("\n".join(blacklist) + "\n")

    def blacklist_remove(self, email_address: str) -> None:
        if not self.blacklist_file:
            return
        _log.info(
            ("[DRY RUN] " if self.dry_run else "")
            + f"Removing {email_address} from blacklist {self.blacklist_file}"
        )
        if self.dry_run:
            return
        blacklist = self.blacklist_file.read_text().splitlines()
        if email_address in blacklist:
            blacklist.remove(email_address)
            self.blacklist_file.write_text("\n".join(blacklist) + "\n")


class RspamMultiImapService:
    def __init__(self, config_file: Path | str, *, dry_run: bool = False) -> None:
        self.rspam_config, self.imap_configs = config.from_dict(
            yaml.safe_load(Path(config_file).read_text())
        )
        self.dry_run = dry_run
        self.lockfile = Path(".rspam-imap.lock")
        if not self.lockfile.exists():
            self.lockfile.write_text("1970-01-01 00:00:00")
        last_run = datetime.datetime.strptime(
            self.lockfile.read_text(), "%Y-%m-%d %H:%M:%S"
        ).astimezone(datetime.UTC)

        self.instances = [
            RspamImap(
                name=conf.name,
                rspamd_url=self.rspam_config.url,
                rspamd_password=self.rspam_config.password,
                imap_server=conf.server,
                imap_user=conf.user,
                imap_password=conf.password,
                score_delete=conf.score_delete,
                score_move=conf.score_move,
                spam_delete_after=conf.spam_delete_after,
                blacklist_file=Path(self.rspam_config.blacklist),
                last_run=last_run,
                dry_run=dry_run,
            )
            for conf in self.imap_configs
        ]

    def update_last_run(self) -> datetime:
        now = datetime.datetime.now(datetime.UTC)
        if not self.dry_run:
            self.lockfile.write_text(now.strftime("%Y-%m-%d %H:%M:%S"))
        return now

    async def run_once(self) -> None:
        _log.info("RspamMultiImapService run_once")
        for instance in self.instances:
            await instance.learn_spam()
            await instance.learn_ham()
            instance.cleanup_spam()

        for instance in self.instances:
            await instance.check()

        last_run = self.update_last_run()
        for instance in self.instances:
            instance.last_run = last_run

    async def run_forever(self, interval: int = 300) -> None:
        while True:
            await self.run_once()
            await asyncio.sleep(interval)
