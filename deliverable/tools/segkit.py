#!/usr/bin/env python3
# segkit.py — 用真实运行的证据构造回放用例 (build case evidence from REAL runs)
#
# Operations never alter the original run directories; they only derive new
# evidence files under cases/:
#   extract     pull seqs out of a run (a genuine same-run segment = 补段)
#   drop        all frames except seqs (main evidence with a middle gap = 缺段)
#   splice      merge another run's same-numbered frames into the log (错接)
#   forge       like splice, but rewrite run_id to the target run
#   forge-full  like forge, plus recompute prev/fh onto the target chain
#               (boundary analysis: active re-chaining, beyond operational 错接)
import argparse
import hashlib
import json
import os

FRAME_KEYS = ("seq", "run_id", "station", "phase", "local_id",
              "run_epoch", "action", "sample")
GENESIS = "0" * 64


def frame_hash(prev, frame):
    h = hashlib.sha256()
    h.update(prev.encode())
    h.update(json.dumps({k: frame[k] for k in FRAME_KEYS},
                        sort_keys=True, separators=(",", ":")).encode())
    return h.hexdigest()


def load_run_frames(run_dir):
    with open(os.path.join(run_dir, "spool.json")) as f:
        spool = json.load(f)
    frames = []
    for name in spool["segments"]:
        with open(os.path.join(run_dir, "segments", name)) as fh:
            frames += [json.loads(l) for l in fh if l.strip()]
    return frames


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("op", choices=["extract", "drop", "splice", "forge",
                                   "forge-full"])
    ap.add_argument("--run", required=True)
    ap.add_argument("--foreign")
    ap.add_argument("--seqs", required=True, help="comma list, e.g. 3,4,5")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    frames = load_run_frames(a.run)
    seqs = set(int(x) for x in a.seqs.split(","))

    if a.op == "extract":
        out = [f for f in frames if f["seq"] in seqs]
    elif a.op == "drop":
        out = [f for f in frames if f["seq"] not in seqs]
    else:
        foreign = [f for f in load_run_frames(a.foreign) if f["seq"] in seqs]
        main_frames = [f for f in frames if f["seq"] not in seqs]
        if a.op == "splice":
            out = sorted(main_frames + foreign, key=lambda f: f["seq"])
        elif a.op == "forge":
            rid = frames[0]["run_id"]
            forged = [dict(f, run_id=rid) for f in foreign]
            out = sorted(main_frames + forged, key=lambda f: f["seq"])
        else:  # forge-full: re-chain the foreign frames onto the target chain
            rid = frames[0]["run_id"]
            forged = {f["seq"]: dict(f, run_id=rid) for f in foreign}
            by_seq = {f["seq"]: f for f in frames}
            out, prev = [], GENESIS
            for s in sorted(set(by_seq) | set(forged)):
                if s in forged:
                    g = dict(forged[s])
                    g["prev"] = prev
                    g["fh"] = frame_hash(prev, g)
                    out.append(g)
                elif s in by_seq and s not in seqs:
                    out.append(by_seq[s])
                if out:
                    prev = out[-1]["fh"]
    with open(a.out, "w") as fh:
        for f in out:
            fh.write(json.dumps(f, separators=(",", ":")) + "\n")
    print("%s -> %s (%d frames)" % (a.op, a.out, len(out)))


if __name__ == "__main__":
    main()
