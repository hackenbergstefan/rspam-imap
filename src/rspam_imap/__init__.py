import asyncio
import email
import email.utils
import imaplib
import logging
import time
from collections.abc import AsyncGenerator, Generator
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


@contextmanager
def imap(
    url: str,
    user: str,
    password: str,
) -> Generator[imaplib.IMAP4_SSL, None, None]:
    with imaplib.IMAP4_SSL(url) as imap:
        imap.login(user, password)
        yield imap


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
        f"'{message.get('Subject').replace('\n', ' ')}' ({flags}) in {folder}"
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
    result = conn.expunge()
    if result[0] != "OK":
        raise RspamImapError(f"Failed to expunge original message {msgid}")


def email_date(message: EmailMessage) -> int:
    """Return the email date as a unix timestamp."""
    date_tuple = email.utils.parsedate_tz(message.get("Date", ""))
    if date_tuple is not None:
        return email.utils.mktime_tz(date_tuple)
    return 0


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
        last_run: int = 0,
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

    async def _rspam_learn(
        self, message: EmailMessage, type: Literal["spam", "ham"]
    ) -> None:
        if self.dry_run:
            _log.info(
                "[DRY RUN] Would learn %s message: %s '%s'",
                type,
                message.get("Message-ID"),
                message.get("Subject").replace("\n", " "),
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
                "Learned %s message: %s '%s'",
                type,
                message.get("Message-ID"),
                message.get("Subject").replace("\n", " "),
            )
            if response.status not in (HTTPStatus.OK, HTTPStatus.ALREADY_REPORTED):
                raise RspamImapError(f"Failed to learn {type}: {response.status}")

    async def _rspam_check(self, message: EmailMessage) -> dict:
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
                    "Checked message: %s '%s' -> %s",
                    message.get("Message-ID"),
                    message.get("Subject").replace("\n", " "),
                    (await response.json())["score"],
                )
            _log.debug(
                "Checked message: %s '%s' -> %s",
                message.get("Message-ID"),
                message.get("Subject").replace("\n", " "),
                await response.json(),
            )
            return await response.json()

    @contextmanager
    def _imap_folder(self, folder: str) -> Generator[imaplib.IMAP4_SSL, None, None]:
        with imap(self.imap_server, self.imap_user, self.imap_password) as conn:
            conn.select(folder)
            yield conn

    def _iter_mails(
        self,
        folder: str = "INBOX",
    ) -> Generator[tuple[imaplib.IMAP4_SSL, int, EmailMessage], None, None]:
        with self._imap_folder(folder) as conn:
            result, data = conn.search(None, "ALL")
            if result != "OK":
                raise RspamImapError("Failed to search spam folder")
            for num in data[0].split():
                res, value = conn.fetch(num, "BODY.PEEK[]")
                if res != "OK":
                    raise RspamImapError(f"Failed to fetch message {num.decode()}")
                message = email.message_from_bytes(value[0][1])
                yield (conn, int(num), message)

    async def learn_spam(self) -> None:
        async def process_spam(
            conn: imaplib.IMAP4_SSL, msgid: int, message: EmailMessage
        ) -> None:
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

        async for conn, msgid, message in self._iter_mails(self.spam_folder):
            if email_date(message) <= self.last_run:
                continue
            await process_spam(conn, msgid, message)

    async def learn_ham(self) -> None:
        async def process_ham(
            conn: imaplib.IMAP4_SSL, msgid: int, message: EmailMessage
        ) -> None:
            await self._rspam_learn(message, "ham")
            message["X-Spam"] = "NO"
            imap_replace(conn, "INBOX", msgid, message, dry_run=self.dry_run)

        await asyncio.gather(
            *(
                process_ham(conn, msgid, message)
                for conn, msgid, message in self._iter_mails(self.ham_folder)
            )
        )

    def cleanup_spam(self) -> None:
        for conn, msgid, message in self._iter_mails(self.spam_folder):
            if (
                email_date(message)
                < int(time.time()) - self.spam_delete_after * 24 * 3600
            ):
                _log.info(
                    ("[DRY RUN] " if self.dry_run else "")
                    + "Deleting spam message %s '%s'",
                    message.get("Message-ID"),
                    message.get("Subject").replace("\n", " "),
                )
                if self.dry_run:
                    continue
                result = conn.store(str(msgid), "+FLAGS", "\\Deleted")
                if result[0] != "OK":
                    raise RspamImapError(f"Failed to mark message {msgid} as deleted")

                result = conn.expunge()
                if result[0] != "OK":
                    raise RspamImapError(f"Failed to expunge message {msgid}")

    async def check(self) -> None:
        async def process_check(
            conn: imaplib.IMAP4_SSL, msgid: int, message: EmailMessage
        ) -> None:
            result = await self._rspam_check(message)
            if result["score"] >= self.score_delete:
                _log.info(
                    ("[DRY RUN] " if self.dry_run else "")
                    + "Deleting message %s '%s' with score %.2f",
                    message.get("Message-ID"),
                    message.get("Subject").replace("\n", " "),
                    result["score"],
                )
                if self.dry_run:
                    return
                result = conn.store(str(msgid), "+FLAGS", "\\Deleted")
                if result[0] != "OK":
                    raise RspamImapError(f"Failed to mark message {msgid} as deleted")
                result = conn.expunge()
                if result[0] != "OK":
                    raise RspamImapError(f"Failed to expunge message {msgid}")
            elif result["score"] >= self.score_move:
                _log.info(
                    ("[DRY RUN] " if self.dry_run else "")
                    + "Moving message %s '%s' to spam with score %.2f",
                    message.get("Message-ID"),
                    message.get("Subject").replace("\n", " "),
                    result["score"],
                )
                return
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
                process_check(conn, msgid, message)
                for conn, msgid, message in self._iter_mails("INBOX")
                if email_date(message) > self.last_run
            )
        )


class RspamMultiImapService:
    def __init__(self, config_file: Path | str, *, dry_run: bool = False) -> None:
        self.rspam_config, self.imap_configs = config.from_dict(
            yaml.safe_load(Path(config_file).read_text())
        )

        self.lockfile = Path(".rspam-imap.lock")
        if not self.lockfile.exists():
            self.lockfile.write_text("0")
        last_run = int(self.lockfile.read_text())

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
                last_run=last_run,
                dry_run=dry_run,
            )
            for conf in self.imap_configs
        ]

    def update_last_run(self) -> int:
        last_run = int(time.time())
        if not self.dry_run:
            self.lockfile.write_text(str(last_run))
        return last_run

    async def run_once(self) -> None:
        for instance in self.instances:
            await instance.learn_spam()
            await instance.learn_ham()
            instance.cleanup_spam()

        last_run = self.update_last_run()
        for instance in self.instances:
            instance.last_run = last_run

    async def run_forever(self, interval: int = 300) -> None:
        while True:
            await self.run_once()
            await asyncio.sleep(interval)
