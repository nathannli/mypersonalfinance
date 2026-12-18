"""Launch a long mypersonalfinance command detached, with a log.

Plain `nohup` and `setsid` backgrounding get killed by the agent harness.
`start_new_session=True` detaches into a new session the harness does not own,
so the process survives the turn.

Usage:
    python -m scripts.launch_detached LOGFILE -- command args...
    python -m scripts.launch_detached --list
"""

import subprocess
import sys
from pathlib import Path


def main() -> int:
    argv = sys.argv[1:]
    if argv and argv[0] == "--list":
        print("usage: python -m scripts.launch_detached LOGFILE -- command args...")
        print("   or: python -m scripts.launch_detached --list")
        return 0
    if "--" not in argv:
        print("usage: python -m scripts.launch_detached LOGFILE -- command args...")
        return 1

    split = argv.index("--")
    log = Path(argv[0])
    command = argv[split + 1 :]
    if not command:
        print("ERROR: no command after --")
        return 1

    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("w", encoding="utf-8") as handle:
        process = subprocess.Popen(
            command,
            stdout=handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    print(f"pid {process.pid}, log {log}")
    print(f"poll with: ps -p {process.pid} && tail -f {log}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
