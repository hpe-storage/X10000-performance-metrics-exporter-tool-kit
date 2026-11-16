#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright Hewlett Packard Enterprise Development LP 
# SPDX-License-Identifier: MIT
"""One-time manual export for the X10k Performance Telemetry Dumper.

Exports a single user-specified window from the remote endpoint and imports it
into the local VictoriaMetrics, then exits. Useful for filling a known gap
without changing the running service.

Reuses the configuration and logic from ``asynchronous_dump.py``.

Examples:
    python3 manual_export.py                    # last 24 hours (default)
    python3 manual_export.py --duration 24h
    python3 manual_export.py -c ./config.ini -d 90m
    python3 manual_export.py -d 3600            # bare number = seconds
"""

import argparse
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import asynchronous_dump as dumper 

_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
DEFAULT_DURATION = "24h"


def parse_duration(text):
    """Parse '30s', '90m', '24h', '2d', or a bare integer (seconds) into seconds."""
    match = re.fullmatch(r"(\d+)\s*([smhd]?)", text.strip().lower())
    if not match:
        raise argparse.ArgumentTypeError(
            f"Invalid duration '{text}'. Use forms like 30s, 90m, 24h, 2d, or seconds."
        )
    value = int(match.group(1))
    if value <= 0:
        raise argparse.ArgumentTypeError("Duration must be greater than zero.")
    return value * _UNITS[match.group(2) or "s"]


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="One-time manual export for the X10k Performance Telemetry Dumper."
    )
    ap.add_argument(
        "-c",
        "--config",
        default=dumper.DEFAULT_CONFIG_PATH,
        help=f"Path to config file (default: {dumper.DEFAULT_CONFIG_PATH})",
    )
    ap.add_argument(
        "-d",
        "--duration",
        default=DEFAULT_DURATION,
        type=parse_duration,
        help="How much recent data to backfill: e.g. 30s, 90m, 24h, 2d, or seconds "
        f"(default: {DEFAULT_DURATION}).",
    )
    args = ap.parse_args(argv)

    config = dumper.load_config(args.config)
    dumper.setup_logging(config["log_file"])
    os.makedirs(config["dump_dir"], exist_ok=True)

    dumper.LOG.info(
        "Manual export: exporting the last %ds -> %s",
        args.duration,
        config["dump_dir"],
    )
    state = dumper.new_token_state()
    state = dumper.ensure_fresh_token(config, state)
    dumper.dump_window(config, state, args.duration, "manual-export")
    dumper.LOG.info("Manual export complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
