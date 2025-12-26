import argparse
import asyncio
import logging
import sys
from typing import ClassVar

from . import RspamMultiImapService


class ColoredLogFormatter(logging.Formatter):
    # Source - https://stackoverflow.com/a
    # Retrieved 2025-12-26, License - CC BY-SA 4.0
    grey = "\x1b[38;20m"
    yellow = "\x1b[33;20m"
    red = "\x1b[31;20m"
    bold_red = "\x1b[31;1m"
    reset = "\x1b[0m"
    format = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"

    FORMATS: ClassVar[dict[int, str]] = {
        logging.DEBUG: grey + format + reset,
        logging.INFO: grey + format + reset,
        logging.WARNING: yellow + format + reset,
        logging.ERROR: red + format + reset,
        logging.CRITICAL: bold_red + format + reset,
    }

    def format(self, record: logging.LogRecord) -> str:
        log_fmt = self.FORMATS.get(record.levelno)
        formatter = logging.Formatter(log_fmt)
        return formatter.format(record)


def main() -> None:  # noqa: C901
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--config",
        type=str,
        default="rspam-imap.yaml",
        help="Path to configuration file",
    )
    parser.add_argument(
        "--imap",
        type=str,
        nargs="*",
        help="Limit to specific IMAP instance(s) by name",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Perform a dry run without making changes",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug output",
    )
    parser.add_argument(
        "ACTION",
        type=str,
        help="Action to perform",
        choices=["check", "learn-spam", "learn-ham", "cleanup", "run"],
    )
    args = parser.parse_args()
    handlers = [
        logging.StreamHandler(),
        logging.FileHandler("rspam-imap.log"),
    ]
    for handler in handlers:
        handler.setFormatter(ColoredLogFormatter())
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        handlers=handlers,
    )
    logging.getLogger(__name__).info("rspam-imap: %s", " ".join(sys.argv))
    service = RspamMultiImapService(args.config, dry_run=args.dry_run)
    if args.imap:
        service.instances = [
            inst for inst in service.instances if inst.name in args.imap
        ]

    match args.ACTION:
        case "check":
            for instance in service.instances:
                asyncio.run(instance.check())
        case "learn-spam":
            for instance in service.instances:
                asyncio.run(instance.learn_spam())
        case "learn-ham":
            for instance in service.instances:
                asyncio.run(instance.learn_ham())
        case "cleanup":
            for instance in service.instances:
                instance.cleanup_spam()
        case "run":
            asyncio.run(service.run_forever())


if __name__ == "__main__":
    main()
