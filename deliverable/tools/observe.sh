#!/bin/sh
# observe.sh — run one observation of the read-only fixture.
# usage: observe.sh <mode: normal|edge|early> <run_dir> [seg_cap] [pace_ms]
set -eu
MODE="${1:-normal}"
RUN_DIR="$2"
SEG_CAP="${3:-0}"
PACE_MS="${4:-0}"
ELF=/workspace/.task-inputs/lab-02.elf
TOOLS=$(dirname "$0")

MODE_ARG="$MODE"
[ "$MODE" = "normal" ] && MODE_ARG=""   # no argument == normal

RUN_ID="run-${MODE}-$(date -u +%Y%m%dT%H%M%S)-$$"
mkdir -p "$RUN_DIR"

OBS_ELF="$ELF" OBS_OUT="$RUN_DIR" OBS_RUN_ID="$RUN_ID" OBS_MODE="$MODE_ARG" \
OBS_SEG_CAP="$SEG_CAP" OBS_PACE_MS="$PACE_MS" \
gdb -q -batch -x "$TOOLS/observe.py" --args "$ELF" $MODE_ARG > "$RUN_DIR/gdb.log" 2>&1

# record the run_id for downstream tooling
echo "$RUN_ID" > "$RUN_DIR/run_id"
cat "$RUN_DIR/gdb.log" | tail -1
echo "run_dir=$RUN_DIR"
