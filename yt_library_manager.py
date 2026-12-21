#!/usr/bin/env python3
"""CLI shim for YT Library Manager."""

from __future__ import annotations


def main() -> int:
    from yt_library.cli import main as cli_main

    return cli_main()


if __name__ == "__main__":
    raise SystemExit(main())
