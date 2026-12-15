#!/usr/bin/env python3
"""Parse Conduit logs to reconstruct file-transfer timings and anomalies."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys


_LINE_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) "
    r"(?P<level>[A-Z]+) \[(?P<thread>[^\]]+)\] (?P<logger>[^:]+): (?P<msg>.*)$"
)
_MANIFEST_RE = re.compile(
    r"File manifest prepared \(algorithm=(?P<algo>\S+) bytes=(?P<bytes>\d+) elapsed=(?P<elapsed>[0-9.]+)s\)"
)
_TERMINAL_RE = re.compile(
    r"\[file\] Terminal job=(?P<job>[0-9a-fA-F]+) phase=(?P<phase>\S+) "
    r"reason=(?P<reason>\S+) bytes=(?P<done>\d+)/(?P<total>\d+)"
)
_POPUP_CORR_RE = re.compile(
    r"Explorer paste popup correlated \(job=(?P<job>[0-9a-fA-F]+), correlated=(?P<corr>\S+)\)"
)
_POPUP_CLOSED_RE = re.compile(
    r"Explorer paste popup closed \(job=(?P<job>[0-9a-fA-F]+), correlated=(?P<corr>\S+)\)"
)
_POPUP_AMBIG_RE = re.compile(
    r"Explorer paste popup ambiguous \(job=(?P<job>[0-9a-fA-F]+), correlated=(?P<corr>\S+)\)"
)
_ROUTE_RE = re.compile(
    r"Cluster file paste route selected \(source=(?P<src>\S+) destination=(?P<dst>\S+) transfer=(?P<xfer>True|False)\)"
)
_CLIP_FILE_RE = re.compile(r"File clipboard sequence captured \(sequence=(?P<seq>\d+)\)")
_EXEC_ERR_RE = re.compile(r"File transfer job failed \((?P<err>[^)]+)\)")


def _default_log_path() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(local_app_data) / "Conduit" / "conduit.log"


def _parse_ts(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S,%f")


def _fmt_size(num_bytes: int) -> str:
    if num_bytes >= 1024 ** 3:
        return f"{num_bytes / (1024 ** 3):.2f} GiB"
    if num_bytes >= 1024 ** 2:
        return f"{num_bytes / (1024 ** 2):.2f} MiB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KiB"
    return f"{num_bytes} B"


def _fmt_mib_s(num_bytes: int, seconds: float | None) -> str:
    if seconds is None or seconds <= 0 or num_bytes <= 0:
        return "-"
    return f"{(num_bytes / (1024 ** 2)) / seconds:.2f} MiB/s"


def analyze_log(log_path: Path, limit: int = 25) -> dict:
    if not log_path.exists():
        raise FileNotFoundError(f"Log file not found: {log_path}")

    popups_correlated: dict[str, list[dict]] = {}
    popups_closed: dict[str, list[dict]] = {}
    popups_ambiguous: dict[str, list[dict]] = {}
    routes_transfer_true: list[dict] = []
    switch_backs: list[dict] = []
    heartbeat_timeouts: list[dict] = []
    executor_errors: list[dict] = []
    manifests: list[dict] = []
    terminals: list[dict] = []
    clipboard_captures: list[dict] = []
    file_lane_events: list[dict] = []

    with log_path.open("r", encoding="utf-8", errors="replace") as handle:
        for line_no, raw in enumerate(handle, start=1):
            line = raw.rstrip("\r\n")
            match = _LINE_RE.match(line)
            if not match:
                continue
            ts_str = match.group("ts")
            ts = _parse_ts(ts_str)
            msg = match.group("msg")
            rec = {"line": line_no, "ts": ts, "ts_str": ts_str, "msg": msg}

            if m := _CLIP_FILE_RE.search(msg):
                rec["sequence"] = int(m.group("seq"))
                clipboard_captures.append(rec)
            elif m := _MANIFEST_RE.search(msg):
                num_bytes = int(m.group("bytes"))
                elapsed = float(m.group("elapsed"))
                rec.update(
                    {
                        "algorithm": m.group("algo"),
                        "bytes": num_bytes,
                        "elapsed_s": elapsed,
                        "hash_mib_s": ((num_bytes / (1024 ** 2)) / elapsed)
                        if elapsed > 0
                        else None,
                    }
                )
                manifests.append(rec)
            elif m := _POPUP_CORR_RE.search(msg):
                popups_correlated.setdefault(m.group("job"), []).append(rec)
            elif m := _POPUP_CLOSED_RE.search(msg):
                popups_closed.setdefault(m.group("job"), []).append(rec)
            elif m := _POPUP_AMBIG_RE.search(msg):
                popups_ambiguous.setdefault(m.group("job"), []).append(rec)
            elif m := _TERMINAL_RE.search(msg):
                rec.update(
                    {
                        "job_id": m.group("job"),
                        "phase": m.group("phase"),
                        "reason": m.group("reason"),
                        "bytes_done": int(m.group("done")),
                        "bytes_total": int(m.group("total")),
                    }
                )
                terminals.append(rec)
            elif m := _ROUTE_RE.search(msg):
                if m.group("xfer") == "True":
                    rec["source"] = m.group("src")
                    rec["destination"] = m.group("dst")
                    routes_transfer_true.append(rec)
            elif m := _EXEC_ERR_RE.search(msg):
                rec["error"] = m.group("err")
                executor_errors.append(rec)
            elif "Switch-back accepted" in msg or "Switch-back received" in msg:
                switch_backs.append(rec)
            elif "Peer heartbeat timed out" in msg:
                heartbeat_timeouts.append(rec)
            elif "[file-lane]" in msg:
                file_lane_events.append(rec)

    incoming = []
    for term in terminals[-limit:]:
        job_id = term["job_id"]
        popup = next(
            (p for p in popups_correlated.get(job_id, []) if p["ts"] <= term["ts"]),
            None,
        )
        closed = next(
            (p for p in popups_closed.get(job_id, []) if p["ts"] <= term["ts"]),
            None,
        )
        prior_route = None
        for route in reversed(routes_transfer_true):
            delta = (term["ts"] - route["ts"]).total_seconds()
            if 0 <= delta <= 600:
                prior_route = route
                break

        popup_elapsed = (
            (term["ts"] - popup["ts"]).total_seconds() if popup is not None else None
        )
        route_elapsed = (
            (term["ts"] - prior_route["ts"]).total_seconds()
            if prior_route is not None
            else None
        )
        incoming.append(
            {
                "job_id": job_id,
                "finished_at": term["ts_str"],
                "phase": term["phase"],
                "reason": term["reason"],
                "bytes_done": term["bytes_done"],
                "bytes_total": term["bytes_total"],
                "popup_at": popup["ts_str"] if popup else None,
                "popup_closed_at": closed["ts_str"] if closed else None,
                "route_at": prior_route["ts_str"] if prior_route else None,
                "popup_elapsed_s": popup_elapsed,
                "route_elapsed_s": route_elapsed,
                "popup_mib_s": ((term["bytes_done"] / (1024 ** 2)) / popup_elapsed)
                if popup_elapsed and popup_elapsed > 0 and term["bytes_done"] > 0
                else None,
                "route_mib_s": ((term["bytes_done"] / (1024 ** 2)) / route_elapsed)
                if route_elapsed and route_elapsed > 0 and term["bytes_done"] > 0
                else None,
            }
        )

    outbound = []
    for idx, man in enumerate(manifests[-limit:]):
        start_ts = man["ts"]
        next_man_ts = (
            manifests[len(manifests) - min(limit, len(manifests)) + idx + 1]["ts"]
            if idx + 1 < min(limit, len(manifests))
            else None
        )
        window_end = next_man_ts or datetime.max

        prior_clip = None
        for clip in reversed(clipboard_captures):
            delta = (start_ts - clip["ts"]).total_seconds()
            if 0 <= delta <= 120:
                prior_clip = clip
                break

        first_err = next(
            (e for e in executor_errors if start_ts <= e["ts"] < window_end and (e["ts"] - start_ts).total_seconds() <= 900),
            None,
        )
        first_hb = next(
            (h for h in heartbeat_timeouts if start_ts <= h["ts"] < window_end and (h["ts"] - start_ts).total_seconds() <= 900),
            None,
        )
        window_switches = [
            s
            for s in switch_backs
            if start_ts <= s["ts"] < window_end and (s["ts"] - start_ts).total_seconds() <= 900
        ]
        last_switch = window_switches[-1] if window_switches else None
        outbound_window_s = (
            (last_switch["ts"] - start_ts).total_seconds() if last_switch else None
        )

        outbound.append(
            {
                "prepared_at": man["ts_str"],
                "algorithm": man["algorithm"],
                "bytes": man["bytes"],
                "manifest_elapsed_s": man["elapsed_s"],
                "hash_mib_s": man["hash_mib_s"],
                "clipboard_at": prior_clip["ts_str"] if prior_clip else None,
                "executor_error": (
                    f"{first_err['error']} @ {first_err['ts_str']}" if first_err else None
                ),
                "heartbeat_timeout": first_hb["ts_str"] if first_hb else None,
                "last_switch_back_at": last_switch["ts_str"] if last_switch else None,
                "window_to_last_switch_s": outbound_window_s,
            }
        )

    return {
        "log_path": str(log_path),
        "counts": {
            "manifests": len(manifests),
            "terminals": len(terminals),
            "executor_errors": len(executor_errors),
            "heartbeat_timeouts": len(heartbeat_timeouts),
            "file_lane_events": len(file_lane_events),
        },
        "incoming_transfers": incoming,
        "outbound_manifests": outbound,
        "recent_executor_errors": [
            {"at": e["ts_str"], "error": e["error"]} for e in executor_errors[-10:]
        ],
    }


def _print_report(report: dict) -> None:
    print(f"Conduit Transfer Log Analysis: {report['log_path']}")
    counts = report["counts"]
    print(
        f"Totals: manifests={counts['manifests']}, terminals={counts['terminals']}, "
        f"executor_errors={counts['executor_errors']}, heartbeat_timeouts={counts['heartbeat_timeouts']}"
    )
    print()

    print("=== Incoming Transfers (This PC as Receiver) ===")
    if not report["incoming_transfers"]:
        print("  (none found)")
    else:
        header = (
            f"{'Finished':23}  {'Phase':9}  {'Reason':22}  {'Size':10}  "
            f"{'Popup->End':10}  {'Route->End':10}  {'Job'}"
        )
        print(header)
        print("-" * len(header))
        for item in report["incoming_transfers"]:
            popup_str = (
                f"{item['popup_elapsed_s']:5.1f}s ({_fmt_mib_s(item['bytes_done'], item['popup_elapsed_s'])})"
                if item["popup_elapsed_s"] is not None
                else "-"
            )
            route_str = (
                f"{item['route_elapsed_s']:5.1f}s ({_fmt_mib_s(item['bytes_done'], item['route_elapsed_s'])})"
                if item["route_elapsed_s"] is not None
                else "-"
            )
            print(
                f"{item['finished_at']:23}  {item['phase']:9}  {item['reason']:22}  "
                f"{_fmt_size(item['bytes_done']):>10}  {popup_str:<21}  {route_str:<21}  {item['job_id'][:8]}"
            )
    print()

    print("=== Outbound Manifests (This PC as Sender) ===")
    if not report["outbound_manifests"]:
        print("  (none found)")
    else:
        header = (
            f"{'Prepared':23}  {'Algo':6}  {'Size':10}  {'Hash Time':9}  "
            f"{'Hash Speed':12}  {'Until Last Switch-Back / Error'}"
        )
        print(header)
        print("-" * len(header))
        for item in report["outbound_manifests"]:
            hash_speed = (
                f"{item['hash_mib_s']:7.1f} MiB/s"
                if item["hash_mib_s"] is not None
                else "    instant"
            )
            notes = []
            if item["window_to_last_switch_s"] is not None:
                est = _fmt_mib_s(item["bytes"], item["window_to_last_switch_s"])
                notes.append(
                    f"switch@{item['last_switch_back_at'].split()[1]} (+{item['window_to_last_switch_s']:.1f}s, ~{est})"
                )
            if item["executor_error"]:
                notes.append(f"ERR={item['executor_error']}")
            if item["heartbeat_timeout"]:
                notes.append(f"HB_TIMEOUT@{item['heartbeat_timeout'].split()[1]}")
            print(
                f"{item['prepared_at']:23}  {item['algorithm']:6}  "
                f"{_fmt_size(item['bytes']):>10}  {item['manifest_elapsed_s']:7.3f}s  "
                f"{hash_speed:>12}  {'; '.join(notes) if notes else '-'}"
            )
    print()

    if report["recent_executor_errors"]:
        print("=== Recent Sender Executor Errors ===")
        for err in report["recent_executor_errors"]:
            print(f"  {err['at']}  {err['error']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Analyze Conduit logs for file-transfer timings, hash throughput, and errors."
    )
    parser.add_argument(
        "--log",
        type=Path,
        default=_default_log_path(),
        help="Path to conduit.log (default: %%LOCALAPPDATA%%\\Conduit\\conduit.log)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=25,
        help="Maximum recent incoming/outbound entries to show (default: 25)",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Optional output path for structured JSON analysis.",
    )
    args = parser.parse_args(argv)

    try:
        report = analyze_log(args.log, limit=max(1, args.limit))
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    _print_report(report)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(
            json.dumps(report, indent=2, default=str), encoding="utf-8"
        )
        print(f"\nWrote JSON analysis to {args.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
