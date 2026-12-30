#!/usr/bin/python3 -I
"""Root-owned WSL helper. Only two fixed operations, no caller-supplied paths."""

import errno
import os
import subprocess
import sys
from pathlib import Path

UNIT = "runner-dashboard.service"
CHECK = """
import os, sys
try:
    os.stat(sys.argv[1])
except OSError as exc:
    sys.stdout.write(str(exc.errno))
else:
    sys.stdout.write("0")
"""


def probe(path: str) -> int:
    try:
        return int(subprocess.check_output(["/usr/bin/python3", "-I", "-c", CHECK, path], timeout=4))
    except subprocess.TimeoutExpired:
        return errno.ETIMEDOUT


def main_pid() -> int:
    pid = int(subprocess.check_output(["/usr/bin/systemctl", "show", "-p", "MainPID", "--value", UNIT], timeout=4))
    if pid <= 1:
        raise RuntimeError("no live dashboard")
    return pid


def inspect_mounts() -> tuple[int, int, int]:
    pid = main_pid()
    root, service = probe("/mnt/c/Users"), probe(f"/proc/{pid}/root/mnt/c/Users")
    if main_pid() != pid:
        raise RuntimeError("dashboard changed during probe")
    return pid, root, service


def repair() -> None:
    mounts = [row for row in Path("/proc/self/mountinfo").read_text().splitlines() if row.split()[4] == "/mnt/c"]
    source = mounts[0].split(" - ")[1].split()[:2] if len(mounts) == 1 else []
    if source not in (["9p", r"C:\134"], ["drvfs", r"C:\134"]):
        raise RuntimeError("unexpected drive mount")
    if probe("/mnt/c/Users") != errno.EIO:
        raise RuntimeError("root EIO not confirmed")
    subprocess.run(["/usr/bin/umount", "--no-canonicalize", "-i", "-l", "--", "/mnt/c"], timeout=10, check=True)
    subprocess.run(["/usr/bin/mount", "-t", "drvfs", "C:\\", "/mnt/c"], timeout=15, check=True)


if __name__ == "__main__":
    os.chdir("/")
    os.environ.clear()
    os.environ["PATH"] = "/usr/sbin:/usr/bin:/sbin:/bin"
    if not os.path.samefile("/proc/self/ns/mnt", "/proc/1/ns/mnt"):
        raise SystemExit("not in the root mount namespace")
    if sys.argv[1:] == ["inspect"]:
        sys.stdout.write(" ".join(map(str, inspect_mounts())) + "\n")
    elif sys.argv[1:] == ["repair"]:
        repair()
    else:
        raise SystemExit(2)
