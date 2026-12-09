# observe.py — 运行观测器 (runtime observation harness)
# Runs the read-only fixture under gdb, breakpoints emit(), and records every
# observation frame both processes (station 1 = parent, station 2 = child)
# publish, in capture order, to an append-only segmented spool.
#
# The fixture itself never logs: emit() only updates an in-memory global and
# calls the no-op publish_tick(). Observation is therefore external and
# non-invasive: the binary is executed unmodified (verified by sha256).
#
# Invoked via observe.sh; configured through environment:
#   OBS_ELF      path to lab-02.elf (read-only)
#   OBS_OUT      run directory to create
#   OBS_RUN_ID   run identifier binding every frame of this execution
#   OBS_MODE     "", "normal", "edge" or "early" (argv[1] for the fixture)
#   OBS_SEG_CAP  rotate spool segment after this many bytes (0 = single segment)
#   OBS_PACE_MS  hold the inferior this long at each frame (stream pacing)
import gdb
import hashlib
import json
import os
import time

MODE = os.environ.get("OBS_MODE", "")
RUN_DIR = os.environ["OBS_OUT"]
RUN_ID = os.environ["OBS_RUN_ID"]
ELF = os.environ["OBS_ELF"]
SEG_CAP = int(os.environ.get("OBS_SEG_CAP", "0"))
PACE_MS = float(os.environ.get("OBS_PACE_MS", "0"))

SEG_DIR = os.path.join(RUN_DIR, "segments")
os.makedirs(SEG_DIR, exist_ok=True)

FRAME_KEYS = ("seq", "run_id", "station", "phase", "local_id",
              "run_epoch", "action", "sample")


def frame_hash(prev, frame):
    h = hashlib.sha256()
    h.update(prev.encode())
    h.update(json.dumps({k: frame[k] for k in FRAME_KEYS},
                        sort_keys=True, separators=(",", ":")).encode())
    return h.hexdigest()

state = {
    "seq": 0,
    "seg_idx": 0,
    "seg_name": None,
    "seg_bytes": 0,
    "fh": None,
    "segments": [],      # all segment names, in order
    "sealed": [],        # rotated-away (sealed) segment names
    "inferiors": {},     # inferior num -> pid
    "exits": [],         # {inferior, pid, exit_code}
    "t0_ns": None,
    "t1_ns": None,
    "chain": "0" * 64,   # hash chain over the run's frames (binds frames to THIS run)
}


def seg_path(name):
    return os.path.join(SEG_DIR, name)


def write_spool(pending, run_sealed=False):
    tmp = {
        "run_id": RUN_ID,
        "segments": list(state["segments"]),
        "sealed": list(state["sealed"]),
        "pending": pending,
        "run_sealed": run_sealed,
    }
    with open(os.path.join(RUN_DIR, "spool.json"), "w") as f:
        json.dump(tmp, f, indent=1)


def open_seg():
    name = "seg-%05d.jsonl" % state["seg_idx"]
    state["seg_name"] = name
    state["fh"] = open(seg_path(name), "w", buffering=1)
    state["seg_bytes"] = 0
    state["segments"].append(name)
    write_spool(pending=name)


def rotate_seg():
    state["fh"].close()
    state["sealed"].append(state["seg_name"])
    state["seg_idx"] += 1
    open_seg()


class EmitBP(gdb.Breakpoint):
    def __init__(self):
        super().__init__("emit")

    def stop(self):
        inf = gdb.selected_inferior()

        def reg(r):
            return int(gdb.parse_and_eval("$" + r)) & 0xFFFFFFFF

        frame = {
            "seq": state["seq"],
            "run_id": RUN_ID,
            "pid": inf.pid,
            "station": reg("rdi"),
            "phase": reg("rsi"),
            "local_id": reg("rdx"),
            "run_epoch": reg("rcx"),
            "action": reg("r8"),
            "sample": reg("r9"),
            "mono_ns": time.monotonic_ns(),
            "wall_ns": time.time_ns(),
        }
        # hash-chain the frame into this run: prev = hash of previous frame
        frame["prev"] = state["chain"]
        frame["fh"] = frame_hash(state["chain"], frame)
        state["chain"] = frame["fh"]
        line = json.dumps(frame, separators=(",", ":"))
        state["fh"].write(line + "\n")
        state["fh"].flush()
        os.fsync(state["fh"].fileno())
        state["seg_bytes"] += len(line) + 1
        state["seq"] += 1
        if SEG_CAP and state["seg_bytes"] >= SEG_CAP:
            rotate_seg()
        if PACE_MS:
            time.sleep(PACE_MS / 1000.0)
        return False  # never stop the session for a frame


def on_new_inferior(ev):
    state["inferiors"][str(ev.inferior.num)] = ev.inferior.pid


def on_exited(ev):
    inf = getattr(ev, "inferior", None) or gdb.selected_inferior()
    state["exits"].append({
        "inferior": inf.num,
        "pid": inf.pid,
        "exit_code": getattr(ev, "exit_code", None),
    })


gdb.events.new_inferior.connect(on_new_inferior)
gdb.events.exited.connect(on_exited)

gdb.execute("set pagination off")
gdb.execute("set confirm off")
gdb.execute("set detach-on-fork off")   # keep parent AND child under control
gdb.execute("set follow-fork-mode parent")
gdb.execute("set schedule-multiple on")  # resume both inferiors together

with open(ELF, "rb") as f:
    elf_sha256 = hashlib.sha256(f.read()).hexdigest()

EmitBP()
state["t0_ns"] = time.time_ns()
open_seg()
gdb.execute("run %s > %s" % (MODE, os.path.join(RUN_DIR, "program.stdout")))

# Drain any inferior still alive (e.g. the child after the parent exits).
for _ in range(10000):
    alive = [i for i in gdb.inferiors() if i.is_valid() and i.threads()]
    if not alive:
        break
    cur = gdb.selected_inferior()
    if not (cur.is_valid() and cur.threads()):
        gdb.execute("inferior %d" % alive[0].num)
    try:
        gdb.execute("continue")
    except gdb.error:
        break

state["t1_ns"] = time.time_ns()

# Seal the final segment and the run.
if state["fh"] is not None and not state["fh"].closed:
    state["fh"].close()
if state["seg_name"] not in state["sealed"]:
    state["sealed"].append(state["seg_name"])
write_spool(pending=None, run_sealed=True)

capture = {
    "run_id": RUN_ID,
    "mode": MODE or "normal",
    "argv": ["lab-02.elf"] + ([MODE] if MODE else []),
    "elf_path": ELF,
    "elf_sha256": elf_sha256,
    "observer": "observe.py 1.0 (gdb %s)" % gdb.VERSION,
    "started_wall_ns": state["t0_ns"],
    "ended_wall_ns": state["t1_ns"],
    "frame_count": state["seq"],
    "chain_head": state["chain"],   # fh of the last frame; end-to-end run integrity
    "segments": state["segments"],
    "inferiors": state["inferiors"],
    "exits": state["exits"],
}
with open(os.path.join(RUN_DIR, "capture.json"), "w") as f:
    json.dump(capture, f, indent=1)

with open(os.path.join(RUN_DIR, "program.stdout"), "rb") as f:
    stdout_sha256 = hashlib.sha256(f.read()).hexdigest()

# Evidence manifest: everything an independent verifier needs to re-check.
lines = []
for name in state["segments"]:
    with open(seg_path(name), "rb") as f:
        lines.append("%s  segments/%s" % (hashlib.sha256(f.read()).hexdigest(), name))
lines.append("%s  program.stdout" % stdout_sha256)
with open(os.path.join(RUN_DIR, "capture.json"), "rb") as f:
    lines.append("%s  capture.json" % hashlib.sha256(f.read()).hexdigest())
with open(os.path.join(RUN_DIR, "evidence.sha256"), "w") as f:
    f.write("\n".join(lines) + "\n")

print("OBSERVED run_id=%s frames=%d exits=%s" % (RUN_ID, state["seq"], state["exits"]))
