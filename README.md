# terminal-fps-bench

`term-fps.py` measures how fast a terminal session can accept full-screen ANSI
redraws. Use it to compare SSH clients, terminal emulators, remote shells, and
network paths with the same workload.

The benchmark has no Python package dependencies.

## What It Measures

- Frame submission FPS
- Bytes written and MB/s
- Write average and p95 latency
- Optional `tcdrain(3)` average and p95 latency
- Late-frame and frame-budget miss rates for paced tests
- Optional terminal cursor-position response latency

Terminals do not expose a standard "frame painted" acknowledgement. This tool
measures submission throughput and TTY back-pressure, which gives a practical
signal for SSH and terminal rendering comparisons.

## Requirements

- Python 3.10 or newer
- A POSIX-like terminal for normal runs
- `scp` and `ssh` when testing a remote host

## Quick Start

Run a 10-second local colour test:

```sh
python3 term-fps.py --duration 10 --mode colour
```

Run a paced sweep:

```sh
python3 term-fps.py --sweep --mode colour
```

Benchmark a remote host through the SSH client you want to test:

```sh
scp term-fps.py host:/tmp/term-fps.py
ssh host 'python3 /tmp/term-fps.py --sweep --mode colour --json /tmp/term-fps.json'
```

## Useful Runs

Low-bandwidth moving bar, useful for separating renderer rate from bandwidth:

```sh
python3 term-fps.py --sweep --mode bar
```

Text-only full-screen redraws:

```sh
python3 term-fps.py --sweep --mode text
```

ANSI colour parsing and rendering stress:

```sh
python3 term-fps.py --sweep --mode colour --chunk 2
```

Single target with cursor-position response samples:

```sh
python3 term-fps.py --target-fps 120 --duration 15 --dsr-samples 20
```

Write buffering without per-frame TTY drain:

```sh
python3 term-fps.py --duration 10 --mode colour --no-drain
```

## Interpreting Results

For fair SSH-client comparisons:

- Use the same remote host, shell, terminal size, network path, and benchmark
  mode for each client.
- Keep the terminal window dimensions fixed. Larger terminals produce larger
  frames and lower FPS.
- Prefer `--sweep` when finding a usable FPS ceiling. A target is healthy when
  `achieved_fps` stays close to `target_fps` and `late_%` plus
  `budget_miss_%` stay near zero.
- Compare `bar`, `text`, and `colour` modes. `bar` is low bandwidth, `text`
  stresses full-screen glyph updates, and `colour` stresses ANSI parsing plus
  colour rendering.
- Keep TTY drain enabled for back-pressure measurements. Use `--no-drain` only
  when inspecting local buffering behaviour.

## JSON Output

Write machine-readable results for later comparison:

```sh
python3 term-fps.py --sweep --json results.json
```

The JSON payload includes terminal size, detected SSH environment state, per-run
summary metrics, and optional DSR latency samples.

## Limitations

- The tool cannot confirm that a terminal emulator painted each submitted frame.
- Redirected output requires `--force`.
- DSR latency needs both stdin and stdout attached to a TTY.
