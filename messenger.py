#!/usr/bin/env python3
"""CLI for the local Messenger lab. Python 3.12, macOS/Linux."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess as sp
import sys

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT / "tools"))
from components import NAMES

COMMANDS = "install start stop restart status migrate backup check monitoring disable enable disabled".split()


def parse(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    for cmd in COMMANDS:
        parser = commands.add_parser(cmd)
        if cmd in ("restart", "status", "enable", "disable"):
            parser.add_argument(
                "name", choices=NAMES, nargs="?" if cmd != "disable" else None
            )
        if cmd in ("disable", "enable"):
            selector = parser.add_mutually_exclusive_group()
            selector.add_argument("--instance", type=int, help="1-based index")
            selector.add_argument("--role", choices=["primary", "standby"])
            if cmd == "enable":
                selector.add_argument("--all", action="store_true")
    args = cli.parse_args(argv)
    if args.command == "enable" and bool(args.name) == args.all:
        cli.error("enable COMPONENT or enable --all")
    return args


def main():
    args = parse()
    os.umask(0o077)
    if args.command == "install":
        for name in ["git", "docker", "kind", "kubectl", "helm", "openssl"]:
            if not shutil.which(name):
                sys.exit("Missing tool: " + name)
        if not sp.check_output(["helm", "version", "--short"], text=True).startswith(
            "v3."
        ):
            sys.exit("Use Helm 3")
        sp.check_call(["docker", "info"], stdout=sp.DEVNULL)
        info = json.loads(sp.check_output(["docker", "info", "--format", "{{json .}}"]))
        print(
            "Docker RAM (GiB)",
            round(info["MemTotal"] / 2**30, 1),
            "Free disk (GiB)",
            shutil.disk_usage(ROOT).free // 2**30,
            flush=True,
        )
    venv = ROOT / ".venv"
    py = venv / "bin/python"
    if Path(sys.prefix) != venv:
        if not py.exists():
            sp.check_call([sys.executable, "-m", "venv", str(venv)])
        os.execv(str(py), [str(py), str(ROOT / "messenger.py"), *sys.argv[1:]])
    from lab import NAME

    home = Path.home() / ".local/state" / NAME
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (home / "lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("Another messenger command is running")
        if args.command == "install" or not (venv / ".messenger-deps").exists():
            sp.check_call(
                [
                    sys.executable,
                    "-m",
                    "pip",
                    "install",
                    "-r",
                    "requirements-test.txt",
                    "-r",
                    "requirements-step5.txt",
                ]
            )
            (venv / ".messenger-deps").touch()
        from lifecycle import dispatch

        dispatch(args, home)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, sp.CalledProcessError, sp.TimeoutExpired, OSError) as exc:
        sys.exit(str(exc))
