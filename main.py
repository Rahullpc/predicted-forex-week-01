# SPDX-License-Identifier: MIT
"""Southern Pip Current sandbox entrypoint (Python 3.13, stdlib only).

The make.fun grading sandbox is offline and carries no secrets, so this
program does exactly one thing: copy the bind receipt PREDICTED.json that
ships at the repository root (/bot in the sandbox) into /output, byte for
byte. The live forex bot in python/bot.py runs on the entrant's own
machine and is never executed here.
"""

import os
import shutil
import sys


def locate_receipt():
    """Find PREDICTED.json: sandbox mount first, then beside this file."""
    candidates = []
    bot_dir = os.environ.get("MAKEFUN_BOT_DIR", "").strip()
    if bot_dir:
        candidates.append(os.path.join(bot_dir, "PREDICTED.json"))
    candidates.append(os.path.join("/bot", "PREDICTED.json"))
    here = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(here, "PREDICTED.json"))
    candidates.append(os.path.join(os.getcwd(), "PREDICTED.json"))
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def main():
    source = locate_receipt()
    if source is None:
        print("PREDICTED.json not found next to the entrypoint",
              file=sys.stderr)
        return 1
    output_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "").strip() or "/output"
    os.makedirs(output_dir, exist_ok=True)
    destination = os.path.join(output_dir, "PREDICTED.json")
    if os.path.abspath(source) != os.path.abspath(destination):
        shutil.copyfile(source, destination)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
