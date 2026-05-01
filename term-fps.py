#!/usr/bin/env python3
"""Benchmark terminal frame submission throughput.

This measures how fast a process can submit complete redraw frames to the
terminal and optionally wait for TTY drain back-pressure. It cannot prove that
the terminal emulator has painted each frame because terminals do not expose a
portable render-complete acknowledgement.
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import re
import select
import shutil
import signal
import sys
import termios
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple


CSI = "\x1b["
ALT_SCREEN_ON = "\x1b[?1049h"
ALT_SCREEN_OFF = "\x1b[?1049l"
HIDE_CURSOR = "\x1b[?25l"
SHOW_CURSOR = "\x1b[?25h"
RESET = "\x1b[0m"
CLEAR = "\x1b[2J"
HOME = "\x1b[H"
CLEAR_LINE = "\x1b[K"


@dataclass
class RunStats:
    frames: int = 0
    bytes_written: int = 0
    budget_misses: int = 0
    late_frames: int = 0
    write_ms: List[float] = field(default_factory=list)
    drain_ms: List[float] = field(default_factory=list)
    started_at: float = field(default_factory=time.perf_counter)
    ended_at: Optional[float] = None

    def record(
        self,
        byte_count: int,
        write_elapsed_ms: float,
        drain_elapsed_ms: float,
        over_budget: bool,
        late: bool,
    ) -> None:
        self.frames += 1
        self.bytes_written += byte_count
        self.write_ms.append(write_elapsed_ms)
        self.drain_ms.append(drain_elapsed_ms)
        if over_budget:
            self.budget_misses += 1
        if late:
            self.late_frames += 1

    def finish(self) -> None:
        self.ended_at = time.perf_counter()

    def elapsed(self, now: Optional[float] = None) -> float:
        end = self.ended_at if self.ended_at is not None else now
        end = time.perf_counter() if end is None else end
        return max(0.000001, end - self.started_at)

    def snapshot(self, now: Optional[float] = None) -> Dict[str, Any]:
        elapsed = self.elapsed(now)
        return {
            "frames": self.frames,
            "elapsed_s": elapsed,
            "fps": self.frames / elapsed,
            "bytes_written": self.bytes_written,
            "mbps": (self.bytes_written / elapsed) / 1_000_000,
            "write_avg_ms": mean(self.write_ms),
            "write_p95_ms": percentile(self.write_ms, 95),
            "drain_avg_ms": mean(self.drain_ms),
            "drain_p95_ms": percentile(self.drain_ms, 95),
            "budget_misses": self.budget_misses,
            "late_frames": self.late_frames,
            "budget_miss_pct": percent(self.budget_misses, self.frames),
            "late_pct": percent(self.late_frames, self.frames),
        }


def mean(values: List[float]) -> float:
    return (sum(values) / len(values)) if values else 0.0


def percentile(values: List[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = round((len(ordered) - 1) * (pct / 100.0))
    return ordered[index]


def percent(part: int, total: int) -> float:
    return (part / total) * 100.0 if total else 0.0


def fit(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(text) > width:
        return text[:width]
    return text + (" " * (width - len(text)))


def parse_sweep(value: str) -> List[float]:
    targets: List[float] = []
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            target = float(item)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"invalid FPS target: {item}") from exc
        if target <= 0:
            raise argparse.ArgumentTypeError("sweep targets must be positive")
        targets.append(target)
    if not targets:
        raise argparse.ArgumentTypeError("at least one sweep target is required")
    return targets


def terminal_size(args: argparse.Namespace) -> Tuple[int, int]:
    detected = shutil.get_terminal_size((80, 24))
    columns = args.width if args.width else detected.columns
    rows = args.height if args.height else detected.lines
    if not args.full_width:
        columns = max(1, columns - 1)
    return max(20, columns), max(8, rows)


def write_all(fd: int, data: bytes) -> int:
    total = 0
    view = memoryview(data)
    while total < len(data):
        try:
            written = os.write(fd, view[total:])
        except OSError as exc:
            if exc.errno == errno.EINTR:
                continue
            raise
        if written == 0:
            raise OSError("terminal write returned 0 bytes")
        total += written
    return total


def enter_terminal(fd: int, use_alt: bool) -> None:
    prefix = ALT_SCREEN_ON if use_alt else ""
    write_all(fd, (prefix + HIDE_CURSOR + RESET + CLEAR + HOME).encode())


def leave_terminal(fd: int, use_alt: bool) -> None:
    suffix = ALT_SCREEN_OFF if use_alt else ""
    write_all(fd, (RESET + SHOW_CURSOR + HOME + suffix).encode())


def build_frame(
    *,
    frame_no: int,
    columns: int,
    rows: int,
    mode: str,
    chunk: int,
    use_colour: bool,
    phase: str,
    target_fps: float,
    stats: RunStats,
) -> bytes:
    now = time.perf_counter()
    snap = stats.snapshot(now)
    target = "unlimited" if target_fps <= 0 else f"{target_fps:g}"
    header = [
        fit(
            "term-fps | "
            f"phase={phase} | mode={mode} | size={columns}x{rows} | "
            f"target={target} FPS",
            columns,
        ),
        fit(
            f"elapsed={snap['elapsed_s']:.1f}s | frames={snap['frames']} | "
            f"fps={snap['fps']:.1f} | throughput={snap['mbps']:.2f} MB/s",
            columns,
        ),
        fit(
            f"write avg/p95={snap['write_avg_ms']:.2f}/{snap['write_p95_ms']:.2f} ms | "
            f"drain avg/p95={snap['drain_avg_ms']:.2f}/{snap['drain_p95_ms']:.2f} ms | "
            f"late={snap['late_pct']:.1f}%",
            columns,
        ),
        fit("Ctrl-C stops early. Final results are printed after the screen restores.", columns),
    ]
    body_rows = max(1, rows - len(header))
    lines = [RESET + line + CLEAR_LINE for line in header]
    lines.extend(
        build_body_lines(
            mode=mode,
            columns=columns,
            rows=body_rows,
            frame_no=frame_no,
            chunk=max(1, chunk),
            use_colour=use_colour,
        )
    )
    return (HOME + "\r\n".join(lines)).encode("utf-8", errors="replace")


def build_body_lines(
    *,
    mode: str,
    columns: int,
    rows: int,
    frame_no: int,
    chunk: int,
    use_colour: bool,
) -> Iterable[str]:
    if mode == "bar":
        return body_bar(columns, rows, frame_no)
    if mode == "blocks":
        return body_blocks(columns, rows, frame_no)
    if mode == "text":
        return body_text(columns, rows, frame_no)
    if mode == "colour" and use_colour:
        return body_colour(columns, rows, frame_no, chunk)
    return body_blocks(columns, rows, frame_no)


def body_bar(columns: int, rows: int, frame_no: int) -> List[str]:
    line = [" "] * columns
    bar_width = max(2, min(columns // 6, 16))
    span = max(1, columns - bar_width)
    x_pos = frame_no % (span + 1)
    for x_coord in range(x_pos, min(columns, x_pos + bar_width)):
        line[x_coord] = "#"
    active = "".join(line)
    blank = " " * columns
    y_pos = frame_no % rows
    return [fit(active if y == y_pos else blank, columns) + CLEAR_LINE for y in range(rows)]


def body_blocks(columns: int, rows: int, frame_no: int) -> List[str]:
    lines: List[str] = []
    for y_coord in range(rows):
        chars = [
            "#" if ((x_coord // 2 + y_coord + frame_no) % 2 == 0) else "."
            for x_coord in range(columns)
        ]
        lines.append("".join(chars) + CLEAR_LINE)
    return lines


def body_text(columns: int, rows: int, frame_no: int) -> List[str]:
    alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    size = len(alphabet)
    lines: List[str] = []
    for y_coord in range(rows):
        offset = (frame_no + y_coord * 7) % size
        line = "".join(alphabet[(offset + x_coord) % size] for x_coord in range(columns))
        lines.append(line + CLEAR_LINE)
    return lines


def body_colour(columns: int, rows: int, frame_no: int, chunk: int) -> List[str]:
    lines: List[str] = []
    for y_coord in range(rows):
        parts: List[str] = []
        x_coord = 0
        while x_coord < columns:
            run = min(chunk, columns - x_coord)
            colour = 16 + ((frame_no + y_coord * 11 + x_coord // chunk) % 216)
            parts.append(f"{CSI}48;5;{colour}m" + (" " * run))
            x_coord += run
        lines.append("".join(parts) + RESET + CLEAR_LINE)
    return lines


def run_once(
    *,
    fd: int,
    columns: int,
    rows: int,
    mode: str,
    duration: float,
    target_fps: float,
    chunk: int,
    use_colour: bool,
    use_drain: bool,
    phase: str,
) -> RunStats:
    stats = RunStats()
    period = 1.0 / target_fps if target_fps > 0 else 0.0
    next_frame_at = time.perf_counter()
    deadline = stats.started_at + duration
    frame_no = 0

    while time.perf_counter() < deadline:
        frame_started_at = time.perf_counter()
        frame = build_frame(
            frame_no=frame_no,
            columns=columns,
            rows=rows,
            mode=mode,
            chunk=chunk,
            use_colour=use_colour,
            phase=phase,
            target_fps=target_fps,
            stats=stats,
        )
        write_started_ns = time.perf_counter_ns()
        byte_count = write_all(fd, frame)
        write_ended_ns = time.perf_counter_ns()

        drain_ended_ns = write_ended_ns
        if use_drain:
            termios.tcdrain(fd)
            drain_ended_ns = time.perf_counter_ns()

        frame_ended_at = time.perf_counter()
        over_budget = period > 0 and (frame_ended_at - frame_started_at) > period

        late = False
        if period > 0:
            next_frame_at += period
            sleep_for = next_frame_at - time.perf_counter()
            if sleep_for > 0:
                time.sleep(sleep_for)
            else:
                late = True
                next_frame_at = time.perf_counter()

        stats.record(
            byte_count=byte_count,
            write_elapsed_ms=(write_ended_ns - write_started_ns) / 1_000_000,
            drain_elapsed_ms=(drain_ended_ns - write_ended_ns) / 1_000_000,
            over_budget=over_budget,
            late=late,
        )
        frame_no += 1

    stats.finish()
    return stats


def measure_dsr_latency(fd_in: int, fd_out: int, samples: int, timeout: float) -> Dict[str, Any]:
    if samples <= 0:
        return {"samples": 0, "latencies_ms": []}
    if not os.isatty(fd_in) or not os.isatty(fd_out):
        return {
            "samples": 0,
            "latencies_ms": [],
            "error": "stdin and stdout must both be TTYs for DSR latency",
        }

    old_attrs = termios.tcgetattr(fd_in)
    new_attrs = termios.tcgetattr(fd_in)
    new_attrs[3] &= ~(termios.ICANON | termios.ECHO)
    new_attrs[6][termios.VMIN] = 0
    new_attrs[6][termios.VTIME] = 0

    latencies: List[float] = []
    errors = 0
    pattern = re.compile(rb"\x1b\[\d+;\d+R")

    try:
        termios.tcsetattr(fd_in, termios.TCSANOW, new_attrs)
        for _ in range(samples):
            started_ns = time.perf_counter_ns()
            write_all(fd_out, b"\x1b[6n")
            termios.tcdrain(fd_out)
            deadline = time.perf_counter() + timeout
            response = b""
            while time.perf_counter() < deadline:
                remaining = max(0.0, deadline - time.perf_counter())
                readable, _, _ = select.select([fd_in], [], [], remaining)
                if not readable:
                    break
                chunk = os.read(fd_in, 64)
                if not chunk:
                    break
                response += chunk
                match = pattern.search(response)
                if match:
                    ended_ns = time.perf_counter_ns()
                    latencies.append((ended_ns - started_ns) / 1_000_000)
                    break
            else:
                errors += 1
                continue
            if not pattern.search(response):
                errors += 1
    finally:
        termios.tcsetattr(fd_in, termios.TCSANOW, old_attrs)

    return {
        "samples": len(latencies),
        "requested_samples": samples,
        "timeouts": errors,
        "latencies_ms": latencies,
        "avg_ms": mean(latencies),
        "p95_ms": percentile(latencies, 95),
    }


def render_summary(name: str, stats: RunStats, target_fps: float) -> str:
    snap = stats.snapshot()
    target = "unlimited" if target_fps <= 0 else f"{target_fps:g}"
    return "\n".join(
        [
            f"{name}",
            f"  target FPS:       {target}",
            f"  achieved FPS:     {snap['fps']:.2f}",
            f"  frames:           {snap['frames']}",
            f"  elapsed:          {snap['elapsed_s']:.2f} s",
            f"  throughput:       {snap['mbps']:.2f} MB/s",
            f"  bytes written:    {snap['bytes_written']}",
            f"  write avg/p95:    {snap['write_avg_ms']:.3f}/{snap['write_p95_ms']:.3f} ms",
            f"  drain avg/p95:    {snap['drain_avg_ms']:.3f}/{snap['drain_p95_ms']:.3f} ms",
            f"  budget misses:    {snap['budget_misses']} ({snap['budget_miss_pct']:.1f}%)",
            f"  late frames:      {snap['late_frames']} ({snap['late_pct']:.1f}%)",
        ]
    )


def render_sweep_table(results: List[Tuple[float, RunStats]]) -> str:
    lines = [
        "Sweep results",
        "target_fps  achieved_fps  late_%  budget_miss_%  MB/s   write_p95_ms  drain_p95_ms",
    ]
    for target, stats in results:
        snap = stats.snapshot()
        lines.append(
            f"{target:10.1f}  "
            f"{snap['fps']:12.2f}  "
            f"{snap['late_pct']:6.1f}  "
            f"{snap['budget_miss_pct']:13.1f}  "
            f"{snap['mbps']:5.2f}  "
            f"{snap['write_p95_ms']:12.3f}  "
            f"{snap['drain_p95_ms']:12.3f}"
        )
    return "\n".join(lines)


def result_payload(
    *,
    args: argparse.Namespace,
    columns: int,
    rows: int,
    results: list[tuple[float, RunStats]],
    dsr: dict[str, object],
) -> Dict[str, Any]:
    return {
        "tool": "term-fps",
        "terminal": os.environ.get("TERM", ""),
        "ssh_connection": bool(os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY")),
        "columns": columns,
        "rows": rows,
        "mode": args.mode,
        "colour": args.colour,
        "drain": args.drain,
        "results": [dict({"target_fps": target}, **stats.snapshot()) for target, stats in results],
        "dsr_latency": dsr,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Measure terminal frame submission FPS and TTY back-pressure.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--duration", type=float, default=10.0, help="single-run duration in seconds")
    parser.add_argument(
        "--target-fps",
        type=float,
        default=0.0,
        help="pace rendering to this FPS; 0 means run as fast as possible",
    )
    parser.add_argument(
        "--sweep",
        nargs="?",
        const="30,60,90,120,144,165,240",
        type=parse_sweep,
        help="run comma-separated FPS targets instead of a single run",
    )
    parser.add_argument("--segment", type=float, default=4.0, help="seconds per sweep target")
    parser.add_argument(
        "--mode",
        choices=("colour", "color", "blocks", "text", "bar"),
        default="colour",
        help="frame pattern to render",
    )
    parser.add_argument("--chunk", type=int, default=4, help="colour mode cell run width")
    parser.add_argument("--width", type=int, help="override render width")
    parser.add_argument("--height", type=int, help="override render height")
    parser.add_argument("--full-width", action="store_true", help="use the final terminal column")
    parser.add_argument("--no-alt", action="store_true", help="do not use the alternate screen")
    parser.add_argument("--no-colour", dest="colour", action="store_false", help="disable ANSI colour")
    parser.set_defaults(colour=True)
    parser.add_argument("--no-drain", dest="drain", action="store_false", help="do not call tcdrain per frame")
    parser.set_defaults(drain=True)
    parser.add_argument(
        "--dsr-samples",
        type=int,
        default=0,
        help="measure cursor-position response latency after the benchmark",
    )
    parser.add_argument("--dsr-timeout", type=float, default=0.5, help="seconds per DSR latency sample")
    parser.add_argument("--json", help="write machine-readable results to this file")
    parser.add_argument("--force", action="store_true", help="run even when stdout is not a TTY")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.mode == "color":
        args.mode = "colour"
    if args.duration <= 0:
        parser.error("--duration must be positive")
    if args.segment <= 0:
        parser.error("--segment must be positive")
    if args.target_fps < 0:
        parser.error("--target-fps must be 0 or positive")
    if args.width is not None and args.width <= 0:
        parser.error("--width must be positive")
    if args.height is not None and args.height <= 0:
        parser.error("--height must be positive")

    fd_out = sys.stdout.fileno()
    fd_in = sys.stdin.fileno()
    if not os.isatty(fd_out) and not args.force:
        parser.error("stdout is not a TTY; use --force if you intentionally want redirected output")

    columns, rows = terminal_size(args)
    use_alt = not args.no_alt
    results: List[Tuple[float, RunStats]] = []
    interrupted = False

    previous_sigint = signal.getsignal(signal.SIGINT)

    try:
        enter_terminal(fd_out, use_alt)
        if args.sweep:
            for target in args.sweep:
                stats = run_once(
                    fd=fd_out,
                    columns=columns,
                    rows=rows,
                    mode=args.mode,
                    duration=args.segment,
                    target_fps=target,
                    chunk=args.chunk,
                    use_colour=args.colour,
                    use_drain=args.drain,
                    phase=f"sweep {target:g}",
                )
                results.append((target, stats))
        else:
            stats = run_once(
                fd=fd_out,
                columns=columns,
                rows=rows,
                mode=args.mode,
                duration=args.duration,
                target_fps=args.target_fps,
                chunk=args.chunk,
                use_colour=args.colour,
                use_drain=args.drain,
                phase="single",
            )
            results.append((args.target_fps, stats))
    except KeyboardInterrupt:
        interrupted = True
    finally:
        signal.signal(signal.SIGINT, previous_sigint)
        leave_terminal(fd_out, use_alt)

    dsr = measure_dsr_latency(fd_in, fd_out, args.dsr_samples, args.dsr_timeout)

    print("", file=sys.stderr)
    if interrupted:
        print("Interrupted; partial results follow.", file=sys.stderr)
    if args.sweep:
        print(render_sweep_table(results), file=sys.stderr)
    elif results:
        target, stats = results[0]
        print(render_summary("Run results", stats, target), file=sys.stderr)
    if dsr.get("samples"):
        print(
            f"DSR latency: avg={dsr.get('avg_ms', 0):.3f} ms, "
            f"p95={dsr.get('p95_ms', 0):.3f} ms, "
            f"samples={dsr.get('samples')}",
            file=sys.stderr,
        )
    elif args.dsr_samples and dsr.get("error"):
        print(f"DSR latency skipped: {dsr['error']}", file=sys.stderr)

    if args.json:
        payload = result_payload(args=args, columns=columns, rows=rows, results=results, dsr=dsr)
        with open(args.json, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")

    return 130 if interrupted else 0


if __name__ == "__main__":
    raise SystemExit(main())
