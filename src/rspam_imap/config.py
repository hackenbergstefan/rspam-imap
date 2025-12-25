from dataclasses import dataclass
from pathlib import Path


@dataclass
class RspamdConfig:
    url: str
    password: str
    blacklist: Path | None = None


@dataclass
class ImapConfig:
    name: str
    server: str
    user: str
    password: str
    spam_folder: str = "INBOX.Spam"
    ham_folder: str = "INBOX.Ham"
    score_delete: float = 15.0
    score_move: float = 5.0
    spam_delete_after: int = 30


def from_dict(data: dict) -> tuple[RspamdConfig, list[ImapConfig]]:
    rspam_config = RspamdConfig(**data.get("rspam"))
    imap_config = [ImapConfig(**i) for i in data.get("imap")]
    return rspam_config, imap_config
