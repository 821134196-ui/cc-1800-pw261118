#!/usr/bin/env python3
# replay.py — 离线回放 (offline replay)
#
# Replays observation evidence captured by observe.py and decides, per run:
#   * confirmed     — frames that fit the fixture protocol, the run's scene
#                     (A/B readings) and the run's hash chain, in per-station
#                     canonical order. Each gets a stable confirmation number
#                     (确认号); once assigned it is never re-issued, and an
#                     already-confirmed frame is never re-sent downstream.
#   * unconfirmable — expected slots with no evidence (缺段), or valid frames
#                     blocked by a gap earlier in their station's sequence.
#   * unexplainable — frames present but impossible to place: chain break,
#                     hash mismatch, unknown slot, wrong action/local_id,
#                     sample not matching the run's scene, slot conflict.
#   * foreign       — frames carrying another run's run_id; rejected even
#                     when frame numbers match (同号旧帧不得填入).
#
# Backfill (补段) is accepted only if it closes the run's hash chain exactly:
# each frame links prev->fh from the genesis chain, so a segment from another
# run cannot close a gap even with identical frame numbers.
#
# Subcommands:
#   check   replay a complete evidence set (optionally with backfill, a prior
#           downstream list, and the run's capture manifest) -> downstream.json
#   follow  tail a live spool as an independent reader (two-reader case)
import argparse
import hashlib
import json
import os
import sys
import time

ACTIONS = {1: "READ", 2: "CONFIRM", 3: "RECONNECT", 4: "RESET", 5: "SWITCH",
           6: "WITHDRAW", 7: "LATE", 8: "FAIL", 9: "END"}
# protocol schedule, derived from the fixture and confirmed by live runs:
# (run_epoch, phase) -> (action, local_id, sample_role)
SCHEDULE = {(0, 0): (1, 1, "own"),    # READ,    station's own reading
            (0, 1): (2, 1, "peer"),   # CONFIRM, peer station's reading
            (0, 5): (9, 0, "zero"),   # END (terminates epoch 0; alternative
                                      #  to a reconnect — never both)
            (1, 2): (3, 1, "zero"),   # RECONNECT (opens epoch 1; no e0 END)
            (1, 3): (1, 1, "peer"),   # READ after reconnect (peer's reading)
            (1, 5): (9, 0, "zero")}   # END
# per-station confirmation DAG (derived from the fixture, confirmed by runs):
# a slot confirms only once every slot it depends on is confirmed.
PRIORS = {(0, 0): [],
          (0, 1): [(0, 0)],
          (0, 5): [(0, 0), (0, 1)],
          (1, 2): [(0, 0), (0, 1)],           # reconnect needs no e0 END
          (1, 3): [(0, 0), (0, 1), (1, 2)],
          (1, 5): [(0, 0), (0, 1), (1, 2), (1, 3)]}
EPOCH1_SLOTS = [(1, 2), (1, 3), (1, 5)]
BUDGET_BYTES = 48 * 1024
FRAME_KEYS = ("seq", "run_id", "station", "phase", "local_id",
              "run_epoch", "action", "sample")
GENESIS = "0" * 64


def frame_hash(prev, frame):
    h = hashlib.sha256()
    h.update(prev.encode())
    h.update(json.dumps({k: frame[k] for k in FRAME_KEYS},
                        sort_keys=True, separators=(",", ":")).encode())
    return h.hexdigest()


def slot_name(station, epoch, phase):
    return "st%d.e%d.p%d" % (station, epoch, phase)


def load_jsonl(path):
    out = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def load_run_dir(run_dir):
    with open(os.path.join(run_dir, "spool.json")) as f:
        spool = json.load(f)
    frames = []
    for name in spool["segments"]:
        frames += load_jsonl(os.path.join(run_dir, "segments", name))
    capture = None
    cap_path = os.path.join(run_dir, "capture.json")
    if os.path.exists(cap_path):
        with open(cap_path) as f:
            capture = json.load(f)
    return frames, capture, spool


class Engine:
    """Deterministic, prefix-stable confirmation engine."""

    def __init__(self, run_id, prior_confirmed=None):
        self.run_id = run_id
        self.frames = []
        self.prior = {}             # fh -> conf_no already delivered downstream
        if prior_confirmed:
            for e in prior_confirmed:
                self.prior[e["fh"]] = e["conf_no"]
        self.last_conf_no = max(self.prior.values()) if self.prior else 0

    def feed(self, frames, src="?"):
        for f in frames:
            f = dict(f)
            f["_src"] = src
            self.frames.append(f)
        return self.recompute()

    # ------------------------------------------------------------------
    def recompute(self):
        own, foreign = [], {}
        for f in self.frames:
            if f.get("run_id") == self.run_id:
                own.append(f)
            else:
                key = f.get("run_id", "?")
                foreign.setdefault(key, []).append(f)
        own.sort(key=lambda f: f.get("seq", 1 << 60))

        unexplainable = []

        def reject(f, reasons):
            unexplainable.append({
                "frame_id": (f.get("fh") or "?")[:16], "fh": f.get("fh"),
                "seq": f.get("seq"), "slot": slot_name(
                    f.get("station", 0), f.get("run_epoch", 0),
                    f.get("phase", 0)) if "station" in f else "?",
                "reasons": reasons, "src": f.get("_src", "?")})

        # ---- stage A: hash-chain integrity, in seq order ----------------
        prev_fh_by_seq = {}         # seq -> fh of chain-valid frame
        chain_valid = []
        fh_seen = set()
        duplicates = 0
        chain_notes = []
        for f in own:
            fh, prev, seq = f.get("fh"), f.get("prev"), f.get("seq")
            reasons = []
            if not fh or not prev or seq is None:
                reject(f, ["fields-missing: 帧缺少链字段(seq/prev/fh)"])
                continue
            if fh in fh_seen:
                duplicates += 1
                continue
            if frame_hash(prev, f) != fh:
                reasons.append("hash-mismatch: 帧内容与链值不符(疑似篡改)")
            if seq in prev_fh_by_seq:
                reasons.append("chain-break: 同一序号出现不同的链帧")
            elif seq == 0:
                if prev != GENESIS:
                    reasons.append("chain-break: 首帧未接创世链")
            elif (seq - 1) in prev_fh_by_seq:
                if prev != prev_fh_by_seq[seq - 1]:
                    reasons.append("chain-break: 未接在 seq=%d 之后(错接或乱序)"
                                   % (seq - 1))
            else:
                chain_notes.append(
                    "gap-boundary: seq=%d 前序缺失,链待闭合(prev=%s…)"
                    % (seq, prev[:12]))
            if reasons:
                reject(f, reasons)
                continue
            fh_seen.add(fh)
            prev_fh_by_seq[seq] = fh
            chain_valid.append(f)

        # ---- stage B: protocol content + scene binding ------------------
        scene = {}
        slot_owner = {}             # (station,epoch,phase) -> fh
        content_valid = []
        deferred = []
        for f in chain_valid:
            reasons = []
            if not all(k in f for k in ("station", "run_epoch", "phase",
                                        "action", "local_id", "sample")):
                reject(f, ["fields-missing: 帧缺少协议字段"])
                continue
            key = (f["run_epoch"], f["phase"])
            if key not in SCHEDULE:
                reject(f, ["slot-unknown: (e%d,p%d) 不在协议时序中" % key])
                continue
            want_action, want_lid, role = SCHEDULE[key]
            if f["action"] != want_action:
                reasons.append("action-mismatch: 期望 %s 收到 action=%d"
                               % (ACTIONS.get(want_action, "?"), f["action"]))
            if f["local_id"] != want_lid:
                reasons.append("local-id-mismatch: 期望 %d 收到 %d"
                               % (want_lid, f["local_id"]))
            slot = (f["station"], f["run_epoch"], f["phase"])
            if slot in slot_owner:
                reasons.append("slot-conflict: 槽位 %s 已有不同内容的帧"
                               % slot_name(*slot))
            # END(e0.p5) and RECONNECT(e1.p2) are mutually exclusive per station
            if key == (0, 5) and any((f["station"], 1, p) in slot_owner
                                     for p in (2, 3, 5)):
                reasons.append("terminator-conflict: 重接后又出现 e0 END")
            if key == (1, 2) and (f["station"], 0, 5) in slot_owner:
                reasons.append("terminator-conflict: e0 END 后又出现重接")
            if role == "zero" and f["sample"] != 0:
                reasons.append("sample-mismatch: %s 应为 0,实为 %d"
                               % (slot_name(*slot), f["sample"]))
            if reasons:
                reject(f, reasons)
                continue
            if key == (0, 0):
                scene[("own", f["station"])] = f["sample"]   # scene anchor
                slot_owner[slot] = f["fh"]
                content_valid.append(f)
            elif role == "zero":
                slot_owner[slot] = f["fh"]
                content_valid.append(f)
            else:
                deferred.append(f)   # sample checked against the scene

        progress = True
        while progress:
            progress = False
            still = []
            for f in deferred:
                slot = (f["station"], f["run_epoch"], f["phase"])
                role = SCHEDULE[(f["run_epoch"], f["phase"])][2]
                other = 2 if f["station"] == 1 else 1
                anchor = ("own", f["station"]) if role == "own" else ("own", other)
                if anchor not in scene:
                    still.append(f)
                    continue
                if f["sample"] != scene[anchor]:
                    reject(f, ["sample-mismatch: %s 应为本现场读数 %d,实为 %d"
                               " (非本运行帧)" % (slot_name(*slot),
                                                 scene[anchor], f["sample"])])
                else:
                    slot_owner[slot] = f["fh"]
                    content_valid.append(f)
                progress = True
            deferred = still
        for f in deferred:
            reject(f, ["scene-anchor-missing: 现场锚帧缺失,无法核对读数"])

        # ---- stage C: in-order confirmation per station -----------------
        conf_state = {1: set(), 2: set()}
        conf_by_fh = {}
        confirmed = []
        counter = self.last_conf_no
        content_valid.sort(key=lambda f: f["seq"])

        def priors_of(station, epoch, phase):
            return [(station, e, p) for (e, p) in PRIORS[(epoch, phase)]]

        def confirm(f):
            nonlocal counter
            fh = f["fh"]
            if fh in self.prior:
                no = self.prior[fh]          # 保留原确认号
            elif fh in conf_by_fh:
                no = conf_by_fh[fh]
            else:
                counter += 1
                no = counter
            conf_by_fh[fh] = no
            slot = (f["station"], f["run_epoch"], f["phase"])
            conf_state[f["station"]].add(slot)
            confirmed.append({
                "conf_no": no, "frame_id": fh[:16], "fh": fh,
                "slot": slot_name(*slot), "station": f["station"],
                "run_epoch": f["run_epoch"], "phase": f["phase"],
                "action": ACTIONS.get(f["action"], "?"),
                "action_code": f["action"], "sample": f["sample"],
                "seq": f["seq"], "src": f.get("_src", "?")})

        pending = []
        for f in content_valid:
            slot = (f["station"], f["run_epoch"], f["phase"])
            if all(s in conf_state[f["station"]] for s in priors_of(*slot)):
                confirm(f)
                moved = True
                while moved:                 # a confirmation may unblock others
                    moved = False
                    for q in list(pending):
                        qslot = (q["station"], q["run_epoch"], q["phase"])
                        if all(s in conf_state[q["station"]]
                               for s in priors_of(*qslot)):
                            confirm(q)
                            pending.remove(q)
                            moved = True
            else:
                pending.append(f)

        # ---- stage D: gaps, expectations, unconfirmable -----------------
        seqs = sorted(prev_fh_by_seq)
        gaps = []
        for a, b in zip(seqs, seqs[1:]):
            if b > a + 1:
                gaps.append({"after_seq": a, "before_seq": b,
                             "missing_seqs": list(range(a + 1, b))})
        unconfirmable = []
        for st in (1, 2):
            exp = [(0, 0), (0, 1)]
            has_e1 = any((st, 1, p) in slot_owner for p in (2, 3, 5))
            if has_e1:
                exp += EPOCH1_SLOTS
            elif (st, 0, 5) in slot_owner:
                exp += [(0, 5)]               # clean end of epoch 0
            for (e, p) in exp:
                slot = (st, e, p)
                if slot in conf_state[st]:
                    continue
                name = slot_name(st, e, p)
                if slot in slot_owner:
                    blocker = next((s for s in priors_of(st, e, p)
                                    if s not in conf_state[st]), None)
                    unconfirmable.append({
                        "slot": name, "frame_id": slot_owner[slot][:16],
                        "fh": slot_owner[slot],
                        "reason": "blocked: 前序槽位 %s 未确认(缺段)"
                                  % slot_name(*blocker) if blocker else "blocked"})
                else:
                    unconfirmable.append(
                        {"slot": name, "reason": "missing: 本运行证据中无此帧"})
            # a station must end with a terminator: END(e0.p5) or RECONNECT(e1.p2)
            if not has_e1 and (st, 0, 5) not in slot_owner:
                unconfirmable.append({
                    "slot": "st%d.term" % st,
                    "reason": "missing: 提前结束——既无 END(e0.p5) 也无 "
                              "RECONNECT(e1.p2) 终止帧"})
        foreign_list = [{"frame_id": (f.get("fh") or "?")[:16],
                         "fh": f.get("fh"),
                         "run_id": rid, "seq": f.get("seq"),
                         "src": f.get("_src", "?"),
                         "reason": "foreign-run: 属于另一运行,即使帧号相同也不得填入"}
                        for rid, fs in foreign.items() for f in fs]
        verdict = "COMPLETE" if not unconfirmable and not gaps else "INCOMPLETE"
        return {
            "run_id": self.run_id,
            "verdict": verdict,
            "scene": {"A": scene.get(("own", 1)), "B": scene.get(("own", 2))},
            "confirmed": sorted(confirmed, key=lambda e: e["conf_no"]),
            "unconfirmable": unconfirmable,
            "unexplainable": unexplainable,
            "foreign_rejected": foreign_list,
            "duplicates_ignored": duplicates,
            "chain_gaps": gaps,
            "chain_notes": chain_notes,
            "chain_head": prev_fh_by_seq[max(seqs)] if seqs else None,
            "chain_closed": not gaps and not any(
                "chain-break" in r for u in unexplainable for r in u["reasons"]),
            "stats": {"frames_in": len(self.frames), "own": len(own),
                      "confirmed": len(confirmed),
                      "unconfirmable": len(unconfirmable),
                      "unexplainable": len(unexplainable),
                      "foreign": len(foreign_list)},
        }


# ----------------------------------------------------------------------
def dir_bytes(paths):
    total = 0
    for p in paths:
        if os.path.isfile(p):
            total += os.path.getsize(p)
        elif os.path.isdir(p):
            for root, _, files in os.walk(p):
                for n in files:
                    total += os.path.getsize(os.path.join(root, n))
    return total


def write_json(path, obj):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w") as f:
        json.dump(obj, f, indent=1, ensure_ascii=False)
        f.write("\n")


def list_digest(confirmed):
    return hashlib.sha256(json.dumps(
        [{k: e[k] for k in ("conf_no", "fh", "slot")} for e in confirmed],
        sort_keys=True).encode()).hexdigest()


def cmd_check(args):
    frames, capture = [], None
    if args.run:
        run_frames, capture, _ = load_run_dir(args.run)
        frames += [(f, "run-dir") for f in run_frames]
    for path in args.evidence or []:
        frames += [(f, os.path.basename(path)) for f in load_jsonl(path)]
    if args.capture:
        with open(args.capture) as f:
            capture = json.load(f)
    run_id = args.run_id or (capture or {}).get("run_id") or \
        (frames[0][0]["run_id"] if frames else None)
    if not run_id:
        print("no evidence", file=sys.stderr)
        return 2
    prior = None
    if args.prior:
        with open(args.prior) as f:
            prior = json.load(f)["confirmed"]
    eng = Engine(run_id, prior_confirmed=prior)
    for f, src in frames:
        eng.feed([f], src=src)
    res = eng.recompute()

    # anchor the chain against the capture manifest, when available
    integrity = {"capture_manifest": bool(capture)}
    if capture:
        integrity["capture_run_id_match"] = capture.get("run_id") == run_id
        integrity["capture_frame_count"] = capture.get("frame_count")
        integrity["evidence_frames"] = res["stats"]["own"]
        if res["chain_closed"] and res["chain_head"] is not None:
            integrity["chain_head"] = (
                "verified" if res["chain_head"] == capture.get("chain_head")
                else "MISMATCH")
        else:
            integrity["chain_head"] = "open: 缺段未闭合,末端链值待核对"
        if integrity.get("chain_head") == "MISMATCH" or \
           not integrity["capture_run_id_match"]:
            res["verdict"] = "CONTAMINATED"
    res["integrity"] = integrity

    # delivery gate: the downstream list is deliverable only for a run whose
    # evidence verifies end-to-end; partial confirmations are still reported.
    gate_reasons = []
    if res["verdict"] != "COMPLETE":
        gate_reasons.append("verdict=%s" % res["verdict"])
    if capture and integrity.get("chain_head") != "verified":
        gate_reasons.append("chain_head=%s" % integrity.get("chain_head"))
    if not capture:
        gate_reasons.append("no capture manifest: 链头不可锚定")
    if res["unexplainable"]:
        gate_reasons.append("unexplainable=%d" % len(res["unexplainable"]))
    if res["foreign_rejected"]:
        gate_reasons.append("foreign=%d" % len(res["foreign_rejected"]))
    res["delivery"] = {"status": "withheld" if gate_reasons else "ok",
                       "reasons": gate_reasons}

    out = args.out
    os.makedirs(out, exist_ok=True)
    prior_nos = {e["fh"]: e["conf_no"] for e in (prior or [])}
    delta = [e for e in res["confirmed"] if e["fh"] not in prior_nos]
    resent = [e for e in res["confirmed"]
              if e["fh"] in prior_nos and e["conf_no"] != prior_nos[e["fh"]]]
    downstream = {
        "run_id": run_id, "verdict": res["verdict"], "scene": res["scene"],
        "confirmed": res["confirmed"],
        "unconfirmable": res["unconfirmable"],
        "unexplainable": res["unexplainable"],
        "foreign_rejected": res["foreign_rejected"],
        "duplicates_ignored": res["duplicates_ignored"],
        "chain_gaps": res["chain_gaps"],
        "integrity": integrity,
        "delivery": res["delivery"],
        "list_sha256": list_digest(res["confirmed"]),
    }
    downstream_path = os.path.join(out, "downstream.json")
    write_json(downstream_path, downstream)

    evidence_paths = []
    if args.run:
        evidence_paths += [os.path.join(args.run, "segments"),
                           os.path.join(args.run, "capture.json"),
                           os.path.join(args.run, "evidence.sha256")]
    evidence_paths += list(args.evidence or [])
    if args.capture:
        evidence_paths.append(args.capture)
    budget = {"archive_plus_pending_bytes": dir_bytes(evidence_paths) +
              os.path.getsize(downstream_path),
              "limit_bytes": BUDGET_BYTES}
    budget["ok"] = budget["archive_plus_pending_bytes"] <= budget["limit_bytes"]
    downstream["budget"] = budget
    write_json(downstream_path, downstream)

    report = {
        "run_id": run_id, "verdict": res["verdict"], "scene": res["scene"],
        "stats": res["stats"], "chain_gaps": res["chain_gaps"],
        "chain_notes": res["chain_notes"], "integrity": integrity,
        "delivery": res["delivery"],
        "unconfirmable": res["unconfirmable"],
        "unexplainable": res["unexplainable"],
        "foreign_rejected": res["foreign_rejected"],
        "prior_confirmations_kept": len(prior_nos),
        "delta_new_conf_nos": [e["conf_no"] for e in delta],
        "renumbered_or_resent": resent,          # must stay []
        "budget": budget,
    }
    write_json(os.path.join(out, "report.json"), report)
    if args.prior:
        write_json(os.path.join(out, "delta.json"), {
            "new_confirmations": delta, "resent_confirmed_frames": resent,
            "note": "已确认帧保留原确认号且不重发;delta 仅含新确认帧"})

    print("REPLAY run_id=%s verdict=%s confirmed=%d unconfirmable=%d "
          "unexplainable=%d foreign=%d gaps=%d chain=%s delivery=%s budget=%d/%d%s"
          % (run_id, res["verdict"], res["stats"]["confirmed"],
             res["stats"]["unconfirmable"], res["stats"]["unexplainable"],
             res["stats"]["foreign"], len(res["chain_gaps"]),
             integrity.get("chain_head", "n/a"), res["delivery"]["status"],
             budget["archive_plus_pending_bytes"], budget["limit_bytes"],
             " OK" if budget["ok"] else " OVER-BUDGET"))
    for u in res["unconfirmable"]:
        print("  UNCONFIRMABLE %s — %s" % (u["slot"], u["reason"]))
    for u in res["unexplainable"]:
        print("  UNEXPLAINABLE seq=%s %s — %s"
              % (u["seq"], u["slot"], "; ".join(u["reasons"])))
    for u in res["foreign_rejected"]:
        print("  FOREIGN seq=%s run=%s — rejected" % (u["seq"], u["run_id"]))
    if resent:
        print("  ERROR: confirmed frames renumbered/resent: %s" % resent)
        return 1
    return 0 if budget["ok"] else 1


def cmd_follow(args):
    """Incremental reader of a live spool. Independent cursor; never writes
    to the spool; the writer never sees reader state."""
    spool_dir, out = args.spool, args.out
    os.makedirs(out, exist_ok=True)
    cursor_path = os.path.join(out, "cursor.json")
    dl_path = os.path.join(out, "downstream.jsonl")
    timing_path = os.path.join(out, "timing.jsonl")
    cursor = {"seg_idx": 0, "line": 0, "last_conf_no": 0}
    if os.path.exists(cursor_path) and not args.fresh:
        with open(cursor_path) as f:
            cursor = json.load(f)
    else:
        for p in (dl_path, timing_path):
            if os.path.exists(p):
                os.remove(p)
    eng = None
    dl_f = open(dl_path, "a", buffering=1)
    t_end = time.time() + args.max_wait_s
    max_total = 0
    sealed = False
    while time.time() < t_end:
        spool_path = os.path.join(spool_dir, "spool.json")
        if not os.path.exists(spool_path):
            time.sleep(args.poll_ms / 1000.0)
            continue
        try:
            with open(spool_path) as f:
                spool = json.load(f)
        except (json.JSONDecodeError, OSError):
            time.sleep(args.poll_ms / 1000.0)
            continue
        seg_names = spool["segments"]
        new_frames = []
        i = cursor["seg_idx"]
        while i < len(seg_names):
            path = os.path.join(spool_dir, "segments", seg_names[i])
            if not os.path.exists(path):
                break
            lines = load_jsonl(path)
            new_frames += lines[cursor["line"]:]
            cursor["line"] = len(lines)
            if i + 1 < len(seg_names):
                i += 1
                cursor["seg_idx"] = i
                cursor["line"] = 0
            else:
                break
        if new_frames:
            if eng is None:
                eng = Engine(new_frames[0]["run_id"])
            res = eng.feed(new_frames, src="spool")
            with open(timing_path, "a", buffering=1) as tf:
                for e in res["confirmed"]:
                    if e["conf_no"] > cursor["last_conf_no"]:
                        now = time.time_ns()
                        dl_f.write(json.dumps(
                            dict(e, confirm_wall_ns=now),
                            separators=(",", ":")) + "\n")
                        tf.write(json.dumps({
                            "conf_no": e["conf_no"], "slot": e["slot"],
                            "confirm_wall_ns": now}) + "\n")
                        cursor["last_conf_no"] = e["conf_no"]
        # budget: archive (confirmed so far) + pending (spool not yet consumed)
        pending_bytes = 0
        for j, name in enumerate(seg_names):
            p = os.path.join(spool_dir, "segments", name)
            if os.path.exists(p) and j >= cursor["seg_idx"]:
                pending_bytes += os.path.getsize(p)
        archive_bytes = os.path.getsize(dl_path) if os.path.exists(dl_path) else 0
        max_total = max(max_total, pending_bytes + archive_bytes)
        if pending_bytes + archive_bytes > BUDGET_BYTES:
            print("FOLLOW ABORT: evidence budget exceeded (%d > %d)"
                  % (pending_bytes + archive_bytes, BUDGET_BYTES))
            dl_f.close()
            return 3
        with open(cursor_path, "w") as f:
            json.dump(cursor, f)
        if spool.get("run_sealed"):
            last = os.path.join(spool_dir, "segments", seg_names[-1])
            if cursor["seg_idx"] == len(seg_names) - 1 and \
               cursor["line"] >= len(load_jsonl(last)):
                sealed = True
                break
        time.sleep(args.poll_ms / 1000.0)
    dl_f.close()
    if eng is None:
        print("FOLLOW: no evidence seen")
        return 2
    res = eng.recompute()
    # anchor against the capture manifest the observer sealed with the run
    capture = None
    cap_path = os.path.join(spool_dir, "capture.json")
    if os.path.exists(cap_path):
        with open(cap_path) as f:
            capture = json.load(f)
    integrity = {"capture_manifest": bool(capture)}
    if capture:
        integrity["capture_run_id_match"] = capture.get("run_id") == eng.run_id
        integrity["capture_frame_count"] = capture.get("frame_count")
        integrity["evidence_frames"] = res["stats"]["own"]
        if res["chain_closed"] and res["chain_head"] is not None:
            integrity["chain_head"] = (
                "verified" if res["chain_head"] == capture.get("chain_head")
                else "MISMATCH")
        else:
            integrity["chain_head"] = "open: 缺段未闭合,末端链值待核对"
    gate_reasons = []
    if res["verdict"] != "COMPLETE":
        gate_reasons.append("verdict=%s" % res["verdict"])
    if capture and integrity.get("chain_head") != "verified":
        gate_reasons.append("chain_head=%s" % integrity.get("chain_head"))
    if not capture:
        gate_reasons.append("no capture manifest: 链头不可锚定")
    if res["unexplainable"]:
        gate_reasons.append("unexplainable=%d" % len(res["unexplainable"]))
    if res["foreign_rejected"]:
        gate_reasons.append("foreign=%d" % len(res["foreign_rejected"]))
    downstream = {
        "run_id": eng.run_id, "verdict": res["verdict"], "scene": res["scene"],
        "confirmed": res["confirmed"],
        "unconfirmable": res["unconfirmable"],
        "unexplainable": res["unexplainable"],
        "foreign_rejected": res["foreign_rejected"],
        "chain_gaps": res["chain_gaps"],
        "integrity": integrity,
        "delivery": {"status": "withheld" if gate_reasons else "ok",
                     "reasons": gate_reasons},
        "reader": {"sealed": sealed,
                   "max_archive_plus_pending_bytes": max_total,
                   "budget_limit_bytes": BUDGET_BYTES},
        "list_sha256": list_digest(res["confirmed"]),
    }
    write_json(os.path.join(out, "downstream.json"), downstream)
    write_json(os.path.join(out, "report.json"), {
        "run_id": eng.run_id, "verdict": res["verdict"], "stats": res["stats"],
        "chain_gaps": res["chain_gaps"], "sealed": sealed,
        "max_archive_plus_pending_bytes": max_total,
        "budget_limit_bytes": BUDGET_BYTES})
    print("FOLLOW out=%s sealed=%s confirmed=%d verdict=%s "
          "max_archive+pending=%d/%d"
          % (out, sealed, res["stats"]["confirmed"], res["verdict"],
             max_total, BUDGET_BYTES))
    return 0 if sealed else 4


def main():
    ap = argparse.ArgumentParser(description="offline replay of observed runs")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="replay a complete evidence set")
    c.add_argument("--run", help="run directory (segments/ + capture.json)")
    c.add_argument("--evidence", nargs="*", default=[],
                   help="extra jsonl evidence/backfill files")
    c.add_argument("--capture", help="capture.json manifest for chain anchoring")
    c.add_argument("--run-id")
    c.add_argument("--prior", help="previous downstream.json (keeps conf numbers)")
    c.add_argument("--out", required=True)
    f = sub.add_parser("follow", help="follow a live spool as one reader")
    f.add_argument("--spool", required=True)
    f.add_argument("--out", required=True)
    f.add_argument("--poll-ms", type=int, default=50)
    f.add_argument("--max-wait-s", type=float, default=30)
    f.add_argument("--fresh", action="store_true")
    args = ap.parse_args()
    if args.cmd == "check":
        return cmd_check(args)
    return cmd_follow(args)


if __name__ == "__main__":
    sys.exit(main())
