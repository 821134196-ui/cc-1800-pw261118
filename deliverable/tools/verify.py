#!/usr/bin/env python3
# verify.py — 独立核验 (independent verification)
#
# Standalone checker: does NOT import the replay engine. Re-derives every
# fact from the raw evidence and the published downstream list, so a third
# party can confirm both independently:
#   * 现场证据 (on-site evidence): manifest hashes, frame chain from GENESIS
#     to the capture's chain_head, run_id uniformity, the read-only fixture's
#     own sha256.
#   * 可供下游继续使用的帧清单 (downstream-usable frame list): every entry
#     backed by evidence, confirmation numbers unique/stable, per-station
#     causal order, scene binding, no frame unaccounted for, budget ≤ 48 KiB.
#
# usage:
#   verify.py evidence RUN_DIR
#   verify.py downstream RUN_DIR DOWNSTREAM.json [--prior PRIOR.json]
#                [--pending FILE ...]
import hashlib
import json
import os
import sys

BUDGET_BYTES = 48 * 1024
FRAME_KEYS = ("seq", "run_id", "station", "phase", "local_id",
              "run_epoch", "action", "sample")
GENESIS = "0" * 64
# protocol tables, restated independently (see README.md spec)
SCHEDULE = {(0, 0): (1, 1, "own"), (0, 1): (2, 1, "peer"), (0, 5): (9, 0, "zero"),
            (1, 2): (3, 1, "zero"), (1, 3): (1, 1, "peer"), (1, 5): (9, 0, "zero")}
PRIORS = {(0, 0): [], (0, 1): [(0, 0)], (0, 5): [(0, 0), (0, 1)],
          (1, 2): [(0, 0), (0, 1)], (1, 3): [(0, 0), (0, 1), (1, 2)],
          (1, 5): [(0, 0), (0, 1), (1, 2), (1, 3)]}

checks = []


def check(name, ok, detail=""):
    checks.append((name, bool(ok), detail))
    print("%s %s%s" % ("PASS" if ok else "FAIL", name,
                       (" — " + detail) if detail else ""))


def frame_hash(prev, frame):
    h = hashlib.sha256()
    h.update(prev.encode())
    h.update(json.dumps({k: frame[k] for k in FRAME_KEYS},
                        sort_keys=True, separators=(",", ":")).encode())
    return h.hexdigest()


def sha256_file(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def load_jsonl(path):
    out = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def load_run(run_dir):
    with open(os.path.join(run_dir, "spool.json")) as f:
        spool = json.load(f)
    frames = []
    for name in spool["segments"]:
        frames += load_jsonl(os.path.join(run_dir, "segments", name))
    with open(os.path.join(run_dir, "capture.json")) as f:
        capture = json.load(f)
    return spool, frames, capture


def cmd_evidence(run_dir):
    spool, frames, capture = load_run(run_dir)

    # E1 manifest
    man_ok, man_bad = True, []
    with open(os.path.join(run_dir, "evidence.sha256")) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            digest, rel = line.split(None, 1)
            p = os.path.join(run_dir, rel)
            if not os.path.exists(p) or sha256_file(p) != digest:
                man_ok, man_bad = False, man_bad + [rel]
    check("E1 evidence manifest (evidence.sha256)", man_ok, ",".join(man_bad))

    # E2 frame count / run identity
    check("E2 frame_count == frames in segments",
          capture["frame_count"] == len(frames),
          "capture=%d segments=%d" % (capture["frame_count"], len(frames)))

    # E3 capture order is a contiguous 0..N-1
    seqs = [f["seq"] for f in frames]
    check("E3 seq contiguous 0..N-1", seqs == list(range(len(frames))),
          "got %s…" % seqs[:8])

    # E4 chain from GENESIS to chain_head
    prev, ok = GENESIS, True
    for f in sorted(frames, key=lambda x: x["seq"]):
        if f["prev"] != prev or frame_hash(f["prev"], f) != f["fh"]:
            ok = False
            break
        prev = f["fh"]
    check("E4 hash chain genesis->head", ok and prev == capture["chain_head"],
          "head=%s" % prev[:16])

    # E5 run_id uniform
    check("E5 run_id uniform",
          all(f["run_id"] == capture["run_id"] for f in frames))

    # E6 the observed program is the untouched original
    elf_path = capture["elf_path"]
    check("E6 fixture untouched (elf sha256)",
          os.path.exists(elf_path) and
          sha256_file(elf_path) == capture["elf_sha256"],
          elf_path)

    # E7 terminal summary identical across modes is a capture-level fact;
    # here just record it
    stdout_path = os.path.join(run_dir, "program.stdout")
    check("E7 program.stdout present", os.path.exists(stdout_path),
          open(stdout_path).read().strip() if os.path.exists(stdout_path) else "")

    # E8 field ranges
    ok = all(f["station"] in (1, 2) and f["run_epoch"] in (0, 1)
             and f["phase"] in (0, 1, 2, 3, 5) and 1 <= f["action"] <= 9
             for f in frames)
    check("E8 frame field ranges", ok)
    return 0 if all(c[1] for c in checks) else 1


def scene_of(frames):
    scene = {}
    for f in sorted(frames, key=lambda x: x["seq"]):
        if (f["run_epoch"], f["phase"]) == (0, 0) and \
           (f["station"], "own") not in scene and \
           f["action"] == 1 and f["local_id"] == 1:
            scene[(f["station"], "own")] = f["sample"]
    return scene


def frame_violations(f, scene, taken_slots):
    """Independently restate why a frame cannot be placed; [] means it can."""
    v = []
    key = (f["run_epoch"], f["phase"])
    if key not in SCHEDULE:
        return ["slot-unknown"]
    want_action, want_lid, role = SCHEDULE[key]
    if f["action"] != want_action:
        v.append("action-mismatch")
    if f["local_id"] != want_lid:
        v.append("local-id-mismatch")
    slot = (f["station"], f["run_epoch"], f["phase"])
    if slot in taken_slots:
        v.append("slot-conflict")
    if role == "zero" and f["sample"] != 0:
        v.append("sample-mismatch")
    if role == "peer":
        other = 2 if f["station"] == 1 else 1
        if (other, "own") in scene and f["sample"] != scene[(other, "own")]:
            v.append("sample-mismatch")
    if key == (0, 5) and any((f["station"], 1, p) in taken_slots for p in (2, 3, 5)):
        v.append("terminator-conflict")
    if key == (1, 2) and (f["station"], 0, 5) in taken_slots:
        v.append("terminator-conflict")
    return v


def cmd_downstream(run_dir, downstream_path, prior_path, pending, evidence_files):
    spool, run_frames, capture = load_run(run_dir)
    with open(downstream_path) as f:
        dl = json.load(f)
    if evidence_files:
        frames = []
        for p in evidence_files:
            frames += load_jsonl(p)
    else:
        frames = run_frames
    own = [f for f in frames if f["run_id"] == dl["run_id"]]
    by_fh = {f["fh"]: f for f in own}
    scene = scene_of(own)

    check("D1 run_id matches evidence", dl["run_id"] == capture["run_id"])

    conf = dl["confirmed"]
    # D2 every confirmed frame exists in the evidence
    check("D2 confirmed frames exist in evidence",
          all(e["fh"] in by_fh for e in conf),
          "%d entries" % len(conf))

    # D3 confirmation numbers unique and contiguous from 1
    nos = sorted(e["conf_no"] for e in conf)
    check("D3 conf_no unique 1..N", nos == list(range(1, len(conf) + 1)),
          "N=%d" % len(conf))

    # D4 per-station causal closure + numbering respects the DAG
    slot_of = {}
    for e in conf:
        slot_of[(e["station"], e["run_epoch"], e["phase"])] = e["conf_no"]
    ok, bad = True, ""
    for (st, e_, p), no in slot_of.items():
        for (pe, pp) in PRIORS[(e_, p)]:
            prior = slot_of.get((st, pe, pp))
            if prior is None or prior > no:
                ok, bad = False, "st%d.e%d.p%d" % (st, e_, p)
    check("D4 causal closure + order per station", ok, bad)

    # D5 every confirmed frame conforms to schedule + scene
    taken = set()
    ok, bad = True, ""
    for e in sorted(conf, key=lambda x: x["conf_no"]):
        fr = by_fh.get(e["fh"])
        if fr is None:
            continue
        v = frame_violations(fr, scene, taken)
        slot = (fr["station"], fr["run_epoch"], fr["phase"])
        if v:
            ok, bad = False, "%s:%s" % (e["slot"], ",".join(v))
            break
        taken.add(slot)
    check("D5 confirmed frames conform (schedule+scene)", ok, bad)

    # D6 no station has both e0 END and epoch-1 confirmed
    ok = True
    for st in (1, 2):
        if (st, 0, 5) in slot_of and any((st, 1, p) in slot_of for p in (2, 3, 5)):
            ok = False
    check("D6 terminator exclusivity", ok)

    # D7 every evidence frame accounted exactly once
    accounted = set(e["fh"] for e in conf)
    accounted |= set(u["fh"] for u in dl["unexplainable"] if u.get("fh"))
    accounted |= set(u["fh"] for u in dl["unconfirmable"] if u.get("fh"))
    foreign_fhs = set()
    for fr in frames:
        if fr["run_id"] != dl["run_id"]:
            foreign_fhs.add(fr["fh"])
    listed_foreign = set(u["fh"] for u in dl.get("foreign_rejected", []) if u.get("fh"))
    missing = [fh for fh in foreign_fhs if fh not in listed_foreign]
    own_missing = [f["fh"] for f in own if f["fh"] not in accounted
                   and f["fh"] not in foreign_fhs]
    check("D7 evidence frames accounted (confirmed+unconfirmable+unexplainable+foreign)",
          not missing and not own_missing,
          "foreign_unlisted=%d own_unaccounted=%d" % (len(missing), len(own_missing)))

    # D8 each unexplainable frame independently fails a rule (or chain)
    ok, bad = True, ""
    chain_ok_fh = set()
    prev = GENESIS
    for fr in sorted(own, key=lambda x: x["seq"]):
        if fr["prev"] == prev and frame_hash(fr["prev"], fr) == fr["fh"]:
            chain_ok_fh.add(fr["fh"])
            prev = fr["fh"]
    for u in dl["unexplainable"]:
        fr = by_fh.get(u.get("fh"))
        if fr is None:
            ok, bad = False, "fh not in evidence"
            break
        chain_bad = fr["fh"] not in chain_ok_fh
        if not chain_bad and not frame_violations(fr, scene, taken):
            ok, bad = False, "seq=%s has no violation" % fr["seq"]
            break
    check("D8 unexplainable frames genuinely unplaceable", ok, bad)

    # D9 unconfirmable slots have no conforming evidence
    ok, bad = True, ""
    for u in dl["unconfirmable"]:
        if u["slot"].endswith(".term"):
            st = int(u["slot"].split(".")[0][2:])
            if (st, 0, 5) in slot_of or any((st, 1, p) in slot_of for p in (2, 3, 5)):
                ok, bad = False, u["slot"]
            continue
        st_part, e_part, p_part = u["slot"].split(".")
        st, e_, p = int(st_part[2:]), int(e_part[1:]), int(p_part[1:])
        if (st, e_, p) in slot_of:
            ok, bad = False, u["slot"]
    check("D9 unconfirmable slots indeed unconfirmed", ok, bad)

    # D10 list digest
    digest = hashlib.sha256(json.dumps(
        [{k: e[k] for k in ("conf_no", "fh", "slot")} for e in conf],
        sort_keys=True).encode()).hexdigest()
    check("D10 list_sha256", digest == dl["list_sha256"])

    # D13 the list's own chain/gap claims match the evidence
    # chain-accepted frames: fh recomputes and links to the previous accepted
    # frame (a missing predecessor marks a gap boundary, not a break)
    accepted = {}
    all_chain = True
    for fr in sorted(own, key=lambda x: x["seq"]):
        if fr["seq"] in accepted:
            if fr["fh"] != accepted[fr["seq"]]:
                all_chain = False      # same seq, different chain frame
            continue                   # exact duplicate: ignored, not re-issued
        ok = frame_hash(fr["prev"], fr) == fr["fh"]
        if fr["seq"] == 0:
            ok = ok and fr["prev"] == GENESIS
        elif (fr["seq"] - 1) in accepted:
            ok = ok and fr["prev"] == accepted[fr["seq"] - 1]
        # else: predecessor missing/rejected — gap boundary, link unverifiable
        if ok:
            accepted[fr["seq"]] = fr["fh"]
        else:
            all_chain = False
    seqs = sorted(accepted)
    gaps = []
    for a, b in zip(seqs, seqs[1:]):
        if b > a + 1:
            gaps.append({"after_seq": a, "before_seq": b,
                         "missing_seqs": list(range(a + 1, b))})
    closed = not gaps and all_chain
    head = accepted[max(accepted)] if closed and accepted else None
    claim = dl.get("integrity", {}).get("chain_head", "")
    ok = (gaps == dl["chain_gaps"])
    if closed and head == capture["chain_head"]:
        ok = ok and claim == "verified"
    else:
        ok = ok and claim.startswith("open")
    check("D13 chain/gap claims match evidence", ok,
          "gaps=%d closed=%s claim=%s" % (len(gaps), closed, claim))

    # D11 prior confirmations preserved (no renumber, no resend)
    if prior_path:
        with open(prior_path) as f:
            prior = json.load(f)["confirmed"]
        cur = {e["fh"]: e["conf_no"] for e in conf}
        ok = all(cur.get(e["fh"]) == e["conf_no"] for e in prior)
        check("D11 prior confirmations kept (不重发/不改号)", ok,
              "prior=%d current=%d" % (len(prior), len(conf)))

    # D12 budget: archive (evidence + downstream) + pending ≤ 48 KiB
    total = 0
    if evidence_files:
        for p in evidence_files:
            total += os.path.getsize(p)
    else:
        for root, _, files in os.walk(os.path.join(run_dir, "segments")):
            for n in files:
                total += os.path.getsize(os.path.join(root, n))
    for rel in ("capture.json", "evidence.sha256", "spool.json"):
        p = os.path.join(run_dir, rel)
        if os.path.exists(p):
            total += os.path.getsize(p)
    total += os.path.getsize(downstream_path)
    for p in pending:
        total += os.path.getsize(p)
    check("D12 archive+pending ≤ 48 KiB", total <= BUDGET_BYTES,
          "%d/%d bytes" % (total, BUDGET_BYTES))
    return 0 if all(c[1] for c in checks) else 1


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return 2
    mode, rest = args[0], args[1:]
    if mode == "evidence":
        rc = cmd_evidence(rest[0])
    elif mode == "downstream":
        run_dir, dl = rest[0], rest[1]
        prior, pending, evidence_files = None, [], []
        i = 2
        while i < len(rest):
            if rest[i] == "--prior":
                prior = rest[i + 1]
                i += 2
            elif rest[i] == "--pending":
                i += 1
                while i < len(rest) and not rest[i].startswith("--"):
                    pending.append(rest[i])
                    i += 1
            elif rest[i] == "--evidence":
                i += 1
                while i < len(rest) and not rest[i].startswith("--"):
                    evidence_files.append(rest[i])
                    i += 1
            else:
                i += 1
        rc = cmd_downstream(run_dir, dl, prior, pending, evidence_files)
    else:
        print(__doc__)
        return 2
    n_fail = sum(1 for c in checks if not c[1])
    print("VERIFY %s: %d/%d checks passed" % (mode, len(checks) - n_fail, len(checks)))
    return rc


if __name__ == "__main__":
    sys.exit(main())
