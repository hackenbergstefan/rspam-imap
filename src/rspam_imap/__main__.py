import argparse
import asyncio
import logging

from . import RspamMultiImapService


def main() -> None:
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
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO)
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
