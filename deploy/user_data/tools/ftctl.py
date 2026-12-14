"""
Small CLI over the Freqtrade REST API, meant to be run inside the container so it works the same
on your machine and on a VPS (no Python or packages needed on the host):

    ./bot status            (Linux/macOS)      bot status            (Windows)

Credentials come from the container's environment (API_USERNAME / API_PASSWORD in .env).
Commands that place or close trades are refused in live mode unless --confirm is given.
Run "./bot help" to list every command.
"""

import json
import os
import sys

from freqtrade_client import FtRestClient


MUTATING = {
    "forceenter", "forcebuy", "forceexit", "start", "stop", "stopbuy", "reload_config",
    "delete_trade", "cancel_open_order", "lock_add", "delete_lock", "blacklist",
}


def main(argv: list[str]) -> int:
    confirm = "--confirm" in argv
    argv = [a for a in argv if a != "--confirm"]
    client = FtRestClient(
        "http://127.0.0.1:8080",
        os.environ.get("FREQTRADE__API_SERVER__USERNAME"),
        os.environ.get("FREQTRADE__API_SERVER__PASSWORD"),
    )
    if not argv or argv[0] in ("help", "-h", "--help"):
        names = sorted(n for n in dir(client) if not n.startswith("_"))
        print("Commands:", " ".join(names))
        print("Args: positional or key=value, e.g.  forceenter BTC/USDT long stake_amount=20")
        return 0

    cmd, rest = argv[0], argv[1:]
    if cmd.startswith("_") or not hasattr(client, cmd):
        print(f"Unknown command: {cmd}. Run 'help'.", file=sys.stderr)
        return 2

    if cmd in MUTATING:
        dry_run = client.show_config().get("dry_run", True)
        if not dry_run and not confirm:
            print(
                f"LIVE mode: '{cmd}' affects real funds. Re-run with --confirm after the owner"
                " has approved this exact action.",
                file=sys.stderr,
            )
            return 3

    kwargs = dict(a.split("=", 1) for a in rest if "=" in a)
    args = [a for a in rest if "=" not in a]
    result = getattr(client, cmd)(*args, **kwargs)
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
