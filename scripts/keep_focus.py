#!/usr/bin/env python3
"""Keep the apply Chromes out of the way (macOS). Some Workday pages pull their window to the front when they load.
This watcher hands focus straight back to whatever app you were using. It only reacts to the apply Chromes (the ones started
with --remote-debugging-port); your own Chrome is a different process and is left alone. Stop it with Ctrl-C.

    python3 scripts/keep_focus.py &
"""
import subprocess
import time

FRONT = 'tell application "System Events" to get unix id of first process whose frontmost is true'


def sh(*cmd) -> str:
    return subprocess.run(cmd, capture_output=True, text=True).stdout.strip()


def is_apply(pid: int, seen: dict) -> bool:
    """An apply Chrome was started with --remote-debugging-port. Checked once per process, the moment it comes to the front."""
    if pid not in seen:
        seen[pid] = "remote-debugging-port=" in sh("ps", "-o", "args=", "-p", str(pid))
    return seen[pid]


def main():
    last, seen = None, {}
    while True:
        try:
            front = int(sh("osascript", "-e", FRONT) or 0)
        except ValueError:
            front = 0
        if front and is_apply(front, seen):
            if last:
                sh("osascript", "-e", f'tell application "System Events" to set frontmost of (first process whose unix id is {last}) to true')
        elif front:
            last = front
        time.sleep(0.25)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
