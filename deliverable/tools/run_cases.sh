#!/bin/bash
# run_cases.sh — 用实际运行取得的记录验证四种情况:
#   01 完整(normal/edge)与提前结束(early)——终端摘要三者相同,记录可区分
#   02 漏中段后补齐(同次运行的补段消除缺口,已确认帧不重发、保留原确认号)
#   03 错接(另一运行的同号帧不得填入;伪造 run_id 亦被链与现场读数识破)
#   04 两读者(一位实时、一位延迟)——延迟一侧不能拖停另一侧或撑破证据总量
set -uo pipefail
cd "$(dirname "$0")/.."
D=$PWD
ELF=/workspace/.task-inputs/lab-02.elf
PY=python3
FAIL=0

say() { printf '\n=== %s ===\n' "$*"; }
run() { echo "+ $*"; "$@" || FAIL=1; }

sha256sum "$ELF" > "$D/elf.sha256.observed"

# ---------------------------------------------------------------- runs
say "0. 终端行为:三个档位摘要相同(重接/提前结束在终端不可区分)"
mkdir -p cases/00-terminal
for m in normal edge early; do
  "$ELF" $m > "cases/00-terminal/$m.stdout" 2>&1
  echo "$m exit=$? stdout=$(cat cases/00-terminal/$m.stdout)"
done | tee cases/00-terminal/summary.txt
"$ELF" bogus > cases/00-terminal/bogus.stdout 2>&1
echo "bogus exit=$? (非0,参数错误)" | tee -a cases/00-terminal/summary.txt

say "1. 实际运行观测(normal/edge×2/early + 供两读者用的 paced edge)"
rm -rf runs cases/01-modes cases/02-gap-then-filled cases/03-mis-spliced cases/04-two-readers
mkdir -p runs
sh tools/observe.sh normal runs/normal-01 2>&1 | tail -1
sh tools/observe.sh edge   runs/edge-01   2>&1 | tail -1
sh tools/observe.sh edge   runs/edge-02   2>&1 | tail -1
sh tools/observe.sh early  runs/early-01  2>&1 | tail -1

# ---------------------------------------------------------------- case 01
say "case 01: 完整 / 重接 / 提前结束 三档回放 + 独立核验"
for m in normal-01 edge-01 early-01; do
  run $PY tools/replay.py check --run runs/$m --out cases/01-modes/$m
  run $PY tools/verify.py evidence runs/$m
  run $PY tools/verify.py downstream runs/$m cases/01-modes/$m/downstream.json
done

# ---------------------------------------------------------------- case 02
say "case 02: 漏中段后补齐(同次运行补段)"
C2=cases/02-gap-then-filled
mkdir -p $C2
$PY tools/segkit.py drop    --run runs/edge-01 --seqs 3,4,5 --out $C2/main.jsonl
$PY tools/segkit.py extract --run runs/edge-01 --seqs 3,4,5 --out $C2/backfill-same-run.jsonl
echo "--- step1: 缺中段回放(指出哪些已确认、哪些无法确认)"
run $PY tools/replay.py check --evidence $C2/main.jsonl \
  --capture runs/edge-01/capture.json --out $C2/step1-gap
run $PY tools/verify.py downstream runs/edge-01 $C2/step1-gap/downstream.json \
  --evidence $C2/main.jsonl
echo "--- step2: 同次运行补段到达(补段重复投递一次,验证已确认帧不重发)"
run $PY tools/replay.py check \
  --evidence $C2/main.jsonl $C2/backfill-same-run.jsonl $C2/backfill-same-run.jsonl \
  --capture runs/edge-01/capture.json --prior $C2/step1-gap/downstream.json \
  --out $C2/step2-filled
run $PY tools/verify.py downstream runs/edge-01 $C2/step2-filled/downstream.json \
  --prior $C2/step1-gap/downstream.json --pending $C2/backfill-same-run.jsonl

# ---------------------------------------------------------------- case 03
say "case 03: 错接(另一运行的同号帧 / 伪造 run_id / 重算链)"
C3=cases/03-mis-spliced
mkdir -p $C3
cp $C2/main.jsonl $C3/main.jsonl
$PY tools/segkit.py extract    --run runs/edge-02 --seqs 3,4,5 --out $C3/foreign-run.jsonl
$PY tools/segkit.py splice     --run runs/edge-01 --foreign runs/edge-02 --seqs 3,4,5 --out $C3/spliced.jsonl
$PY tools/segkit.py forge      --run runs/edge-01 --foreign runs/edge-02 --seqs 3,4,5 --out $C3/forged-run-id.jsonl
$PY tools/segkit.py forge-full --run runs/edge-01 --foreign runs/edge-02 --seqs 3,4,5 --out $C3/forged-rechained.jsonl
echo "--- 3a: 外来补段(另一运行,run_id 不同)——拒绝填入"
run $PY tools/replay.py check --evidence $C3/main.jsonl $C3/foreign-run.jsonl \
  --capture runs/edge-01/capture.json --prior $C2/step1-gap/downstream.json \
  --out $C3/out-foreign
echo "--- 3b: 合流日志被错接(外来帧混入)——外来帧列出,缺口仍在"
run $PY tools/replay.py check --evidence $C3/spliced.jsonl \
  --capture runs/edge-01/capture.json --prior $C2/step1-gap/downstream.json \
  --out $C3/out-spliced
echo "--- 3c: 伪造 run_id 的同号帧——链值与现场读数不符,判为无法解释"
run $PY tools/replay.py check --evidence $C3/main.jsonl $C3/forged-run-id.jsonl \
  --capture runs/edge-01/capture.json --prior $C2/step1-gap/downstream.json \
  --out $C3/out-forged
echo "--- 3d: 边界分析(攻击者重算链值)——运行级闸门与清单核验拦截"
run $PY tools/replay.py check --evidence $C3/forged-rechained.jsonl \
  --capture runs/edge-01/capture.json --prior $C2/step1-gap/downstream.json \
  --out $C3/out-forged-rechained
run $PY tools/verify.py downstream runs/edge-01 $C3/out-foreign/downstream.json \
  --prior $C2/step1-gap/downstream.json \
  --evidence $C3/main.jsonl $C3/foreign-run.jsonl
run $PY tools/verify.py downstream runs/edge-01 $C3/out-spliced/downstream.json \
  --prior $C2/step1-gap/downstream.json --evidence $C3/spliced.jsonl
run $PY tools/verify.py downstream runs/edge-01 $C3/out-forged/downstream.json \
  --prior $C2/step1-gap/downstream.json \
  --evidence $C3/main.jsonl $C3/forged-run-id.jsonl
run $PY tools/verify.py downstream runs/edge-01 $C3/out-forged-rechained/downstream.json \
  --prior $C2/step1-gap/downstream.json --evidence $C3/forged-rechained.jsonl
echo "--- 3e: 被篡改的运行目录(错接段冒充本运行证据)——独立核验拒绝"
for v in stale-manifest fresh-manifest; do
  DR=$C3/doctored-$v
  mkdir -p $DR/segments
  cp runs/edge-01/capture.json runs/edge-01/program.stdout $DR/
  cp $C3/forged-rechained.jsonl $DR/segments/seg-00000.jsonl
  $PY - "$DR" "$v" <<'EOF'
import hashlib, json, os, sys
dr, variant = sys.argv[1], sys.argv[2]
with open(os.path.join(dr, "capture.json")) as f:
    cap = json.load(f)
spool = {"run_id": cap["run_id"], "segments": ["seg-00000.jsonl"],
         "sealed": ["seg-00000.jsonl"], "pending": None, "run_sealed": True}
with open(os.path.join(dr, "spool.json"), "w") as f:
    json.dump(spool, f)
if variant == "fresh-manifest":
    # attacker rewrites the manifest to match the doctored files;
    # the chain itself still does not reach capture.chain_head
    lines = []
    for rel in ("segments/seg-00000.jsonl", "program.stdout", "capture.json"):
        with open(os.path.join(dr, rel), "rb") as f:
            lines.append("%s  %s" % (hashlib.sha256(f.read()).hexdigest(), rel))
    with open(os.path.join(dr, "evidence.sha256"), "w") as f:
        f.write("\n".join(lines) + "\n")
else:
    # attacker splices but leaves the original manifest -> E1 fails
    import shutil
    shutil.copy("runs/edge-01/evidence.sha256", os.path.join(dr, "evidence.sha256"))
EOF
  echo "verify.py evidence $DR (期望失败=拦截成功):"
  if $PY tools/verify.py evidence $DR > $C3/doctored-$v.verify.txt 2>&1; then
    echo "  UNEXPECTED PASS"; FAIL=1
  else
    grep -E '^FAIL' $C3/doctored-$v.verify.txt | sed 's/^/  /'
  fi
done

# ---------------------------------------------------------------- case 04
say "case 04: 两读者(实时+延迟)——延迟侧不拖停实时侧、证据不突破总量"
C4=cases/04-two-readers
mkdir -p $C4
sh tools/observe.sh edge runs/live-edge 700 200 > $C4/observer.out 2>&1 &
OBS=$!
sleep 0.4
$PY tools/replay.py follow --spool runs/live-edge --out $C4/reader-rt \
  --poll-ms 40 --max-wait-s 30 --fresh > $C4/reader-rt.out 2>&1 &
R1=$!
sleep 1.0
$PY tools/replay.py follow --spool runs/live-edge --out $C4/reader-late \
  --poll-ms 40 --max-wait-s 30 --fresh > $C4/reader-late.out 2>&1 &
R2=$!
sleep 0.6
kill -STOP $R2 2>/dev/null && echo "reader-late SIGSTOP 1.2s (模拟延迟/停滞)"
sleep 1.2
kill -CONT $R2 2>/dev/null
wait $OBS;  OB_RC=$?
wait $R1;   R1_RC=$?
wait $R2;   R2_RC=$?
echo "observer rc=$OB_RC reader-rt rc=$R1_RC reader-late rc=$R2_RC"
cat $C4/reader-rt.out $C4/reader-late.out
[ $OB_RC -eq 0 ] && [ $R1_RC -eq 0 ] && [ $R2_RC -eq 0 ] || FAIL=1

$PY - <<'EOF' | tee cases/04-two-readers/timing-summary.json
import json, os
C4 = "cases/04-two-readers"
frames = []
with open("runs/live-edge/spool.json") as f:
    spool = json.load(f)
for name in spool["segments"]:
    with open(os.path.join("runs/live-edge/segments", name)) as fh:
        frames += [json.loads(l) for l in fh if l.strip()]
pub = {}
for f in frames:
    pub[(f["station"], f["run_epoch"], f["phase"])] = f["wall_ns"]
def slot_to_key(slot):
    st, e, p = slot.split(".")
    return (int(st[2:]), int(e[1:]), int(p[1:]))
lags = []
with open(os.path.join(C4, "reader-rt/timing.jsonl")) as fh:
    for line in fh:
        t = json.loads(line)
        if t["slot"].endswith(".term"):
            continue
        k = slot_to_key(t["slot"])
        if k in pub:
            lags.append({"conf_no": t["conf_no"], "slot": t["slot"],
                         "confirm_lag_ms": round((t["confirm_wall_ns"] - pub[k]) / 1e6, 1)})
rt = json.load(open(os.path.join(C4, "reader-rt/downstream.json")))
late = json.load(open(os.path.join(C4, "reader-late/downstream.json")))
same = rt["list_sha256"] == late["list_sha256"]
out = {
    "realtime_confirm_lags": lags,
    "max_confirm_lag_ms": max((l["confirm_lag_ms"] for l in lags), default=None),
    "readers_identical_list": same,
    "rt_max_archive_plus_pending": rt["reader"]["max_archive_plus_pending_bytes"],
    "late_max_archive_plus_pending": late["reader"]["max_archive_plus_pending_bytes"],
    "budget_limit": rt["reader"]["budget_limit_bytes"],
}
print(json.dumps(out, indent=1, ensure_ascii=False))
assert same, "readers diverged"
assert all(l["confirm_lag_ms"] < 500 for l in lags), "realtime reader stalled"
EOF
[ $? -eq 0 ] || FAIL=1
run $PY tools/verify.py evidence runs/live-edge
run $PY tools/verify.py downstream runs/live-edge $C4/reader-rt/downstream.json
run $PY tools/verify.py downstream runs/live-edge $C4/reader-late/downstream.json

# ---------------------------------------------------------------- summary
say "汇总:证据总量与只读校验"
$PY - <<'EOF'
import os
def du(p):
    t = 0
    for r, _, fs in os.walk(p):
        for n in fs:
            t += os.path.getsize(os.path.join(r, n))
    return t
for d in sorted(os.listdir("cases")):
    print("  cases/%-24s %6d bytes" % (d, du(os.path.join("cases", d))))
for r in sorted(os.listdir("runs")):
    print("  runs/%-25s %6d bytes" % (r, du(os.path.join("runs", r))))
EOF
sha256sum -c elf.sha256.before && echo "原程序只读:未被修改"
echo
if [ $FAIL -eq 0 ]; then echo "ALL CASES DONE (个别步骤失败会标 FAIL=1; 当前 FAIL=0)"; else echo "SOME STEPS FAILED (FAIL=1)"; fi
exit $FAIL
