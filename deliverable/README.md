# 离线采样实验交付:运行观测 + 离线回放 + 独立核验

本目录交付一套完整的证据链:对只读原程序 `/workspace/.task-inputs/lab-02.elf`
做**运行观测**(gdb 外部断点,不改程序),取得带哈希链的现场证据;再用**离线回放**
判定每次运行中哪些帧已确认、哪些无法确认、哪些无法解释、哪些属于外来运行;
最后由**独立核验器**(不复用回放代码)对现场证据和下游帧清单分别重新推导并核验。

三个档位(normal / edge=重接 / early=提前结束)在终端上都只打印
`trial ended`、退出码 0 —— 终端不可区分;区别只存在于本交付的记录中
(见 `REPORT.md` 案例 00/01)。

## 目录结构

```
deliverable/
  README.md            本文件:协议规范,第三方据此可独立核验
  REPORT.md            案例结果与结论(含边界分析)
  elf.sha256.before    原程序交付前 sha256(只读校验基准)
  tools/
    observe.py         运行观测器(gdb Python,断点 emit,写链式证据)
    observe.sh         观测包装:observe.sh <mode> <run_dir> [seg_cap] [pace_ms]
    replay.py          离线回放引擎:check(整批) / follow(跟随实时spool)
    verify.py          独立核验器:evidence / downstream 两种模式
    segkit.py          用真实运行记录构造用例(extract/drop/splice/forge/forge-full)
    run_cases.sh       一键复现全部案例(约 1 分钟)
  runs/<name>/         每次实际运行的原始证据(观测器直接产出)
    segments/seg-*.jsonl   帧证据(追加写、分段封存)
    spool.json             段清单(段名、封存状态、run_sealed)
    capture.json           运行清单(run_id、chain_head、帧数、退出码、elf sha256)
    program.stdout         被观测程序的终端输出
    evidence.sha256        证据清单(段文件+stdout+capture 的 sha256)
  cases/               各案例的回放输出与核验结果(全部由 runs/ 的真实记录派生)
```

复现:`bash tools/run_cases.sh`(结尾 `ALL CASES DONE`,退出码 0)。

## 1. 被观测对象与观测方式

原程序两个站点:父进程=站1,子进程=站2,各自产生一次读数
(A=站1 的读数,B=站2 的读数,均 ∈ [100,999]),通过内存函数
`emit(station, phase, local_id, run_epoch, action, sample)` 发布帧。
**程序自身不做任何日志**,因此观测必须是外部的:

- observe.py 在 gdb 下运行原程序(`set detach-on-fork off` +
  `set schedule-multiple on`,父子两进程同时受控),在 `emit` 入口下断点,
  从寄存器 `$rdi..$r9` 读出 6 个字段;
- 观测器只执行程序、不修改程序;每次观测前后都对 ELF 做 sha256
  (`elf.sha256.before` vs 观测时算出的值,核验器 E6 再独立重算一次)。

## 2. 帧格式与哈希链

每帧一行 JSON(`segments/seg-NNNNN.jsonl`):

```json
{"seq":0,"run_id":"run-edge-...","pid":1560,"station":1,"phase":0,
 "local_id":1,"run_epoch":0,"action":1,"sample":396,
 "mono_ns":...,"wall_ns":...,"prev":"00...00","fh":"8b0a..."}
```

| 字段 | 含义 |
|---|---|
| `seq` | 本次运行内的捕获序号,0 起连续 |
| `run_id` | 运行标识,`run-<mode>-<utc>-<pid>`,绑定本次执行 |
| `station` | 1=父进程,2=子进程 |
| `phase` / `run_epoch` | 协议相位 / 轮次(0=首轮,1=重接后轮次) |
| `local_id` | 帧内局部编号(READ/CONFIRM/RECONNECT=1,END=0) |
| `action` | 动作枚举,见下表 |
| `sample` | 读数值;角色由协议表决定(own/peer/zero) |
| `prev`,`fh` | 哈希链:见下 |
| `pid`,`mono_ns`,`wall_ns` | 观测侧元数据(不参与链) |

**哈希链**(把每帧绑定到这一次运行):

```
fh(0) = sha256( GENESIS || canonical_json(frame[0]) )
fh(i) = sha256( fh(i-1) || canonical_json(frame[i]) )
GENESIS = "0"*64
canonical_json = json.dumps({k: frame[k] for k in FRAME_KEYS},
                            sort_keys=True, separators=(",", ":"))
FRAME_KEYS = (seq, run_id, station, phase, local_id, run_epoch, action, sample)
```

帧的 `prev` 记录前一帧的 `fh`。`capture.json` 的 `chain_head` 是观测器
在运行结束时封存的末端链值 —— 补段能否消除缺口,判据是**链是否精确闭合
到 chain_head**,而不是 run_id 字符串是否相同。因此另一运行的同号帧
(即使帧号、动作完全对得上)链值接不上,永远填不进缺口。

## 3. 协议表(由实际运行反推并经回放确认)

动作枚举:

| 值 | 名称 | 值 | 名称 | 值 | 名称 |
|---|---|---|---|---|---|
| 1 | READ | 4 | RESET | 7 | LATE |
| 2 | CONFIRM | 5 | SWITCH | 8 | FAIL |
| 3 | RECONNECT | 6 | WITHDRAW | 9 | END |

槽位表 SCHEDULE:`(run_epoch, phase) → (action, local_id, sample_role)`

| (epoch,phase) | action | local_id | sample 角色 |
|---|---|---|---|
| (0,0) | READ(1) | 1 | own — 本站读数 |
| (0,1) | CONFIRM(2) | 1 | peer — 对方站读数 |
| (0,5) | END(9) | 0 | zero(=0) |
| (1,2) | RECONNECT(3) | 1 | zero |
| (1,3) | READ(1) | 1 | peer |
| (1,5) | END(9) | 0 | zero |

确认依赖 DAG PRIORS(某槽位只有在其全部前序确认后才能确认):

| 槽位 | 前序 |
|---|---|
| (0,0) | — |
| (0,1) | (0,0) |
| (0,5) | (0,0),(0,1) |
| (1,2) | (0,0),(0,1) — 重接**不需要** e0 END |
| (1,3) | (0,0),(0,1),(1,2) |
| (1,5) | (0,0),(0,1),(1,2),(1,3) |

**终结互斥**:每站以 `(0,5) END`(无重接)或 `(1,2) RECONNECT`(重接)
之一结束首轮,二者不得同现。提前结束(early)时子站两者皆无 ——
回放用合成期望 `st2.term` 标出"该站连终结帧都没有",这正是终端上
看不出的"提前结束"在记录中的形态。

**现场绑定(scene)**:帧 (station,0,0) 的 sample 锚定本次运行的读数
(st1→A,st2→B)。角色为 peer 的帧,其 sample 必须等于对方站的锚定读数;
角色为 zero 的帧 sample 必须为 0。同号旧帧即使动作对得上,读数也对不上
本次现场 —— 这是"另一运行的帧不能填进来"的第二重判据(第一重是哈希链)。

## 4. 回放判定规则(replay.py)

对每次运行,全部证据帧被划分为四类:

- **confirmed(已确认)**:链完整、槽位/动作/local_id 符合协议表、sample
  符合现场、按 DAG 顺序可确认。每帧获**确认号 conf_no**(1 起,按确认顺序),
  确认号一旦发出**不再改号、不再重发**:补段到达后,已交付下游的帧保留
  原确认号(回放以 `--prior` 传入上一份清单做种子);重复投递的同一帧
  (同 fh)被识别为重复,忽略,不产生新确认号。
- **unconfirmable(无法确认)**:协议期望的槽位在本运行证据中无帧
  (`missing`,缺段),或帧存在但前序槽位因缺段未确认(`blocked`)。
  每条都带槽位与原因 —— 缺段时回放必须指出"哪些已确认、哪些无法确认"。
- **unexplainable(无法解释)**:帧在本运行证据中但无法安放:链断裂、
  哈希不符、槽位未知、动作/local_id 不符、sample 与现场不符、槽位冲突、
  终结冲突。**同一现场可以同时存在完整帧和无法解释的帧**,两者并列输出。
- **foreign(外来)**:run_id 不属于本运行的帧。即使帧号相同也拒绝填入,
  逐条列出(fh、run_id、seq)。

**缺段与补段**:缺段时输出 `chain_gaps`(after_seq/before_seq/missing_seqs),
`integrity.chain_head` 标 `open: 缺段未闭合,末端链值待核对`。
同次运行的补段到达后,链逐帧闭合到 `capture.chain_head`,缺口消除,
判 `verified`。补段只可能来自同一运行 —— 链值跨运行接不上。

**交付闸门(delivery gate)**:下游可用清单只在
`verdict=COMPLETE` 且 `chain_head=verified` 且无 unexplainable 且无
foreign 时标 `delivery.status=ok`,否则 `withheld` 并列出全部原因。

## 5. 证据预算:每次归档 + 待核对 ≤ 48 KiB

`BUDGET_BYTES = 49152`。两处强制:

- 核验器 D12:归档(段文件+capture+manifest+spool+downstream.json)
  + 待核对补段文件,合计不得超过 48 KiB,超出即 FAIL;
- 跟随式读者(replay.py follow)在运行中持续累计
  `归档字节 + 待核对字节`,峰值记入 downstream.json 的
  `reader.max_archive_plus_pending_bytes`,超限即报错退出。

实测峰值见 REPORT.md 案例 04(约 3.1 KB,余量 15 倍)。

## 6. 两读者架构(实时 + 延迟)

观测器是**单写者**:只追加写段文件、更新 spool.json,从不读任何读者状态。
读者(replay.py follow)各自维护独立游标(`cursor.json`),轮询 spool,
按段顺序增量回放。因此:

- 延迟/停滞的读者(案例 04 用 SIGSTOP 1.2s 模拟)对写者和另一读者
  **零影响** —— 实时读者的确认延迟由 timing.jsonl 独立度量;
- 两读者从同一证据推得的清单必须逐字节一致(`list_sha256` 相同);
- 预算由各自独立累计,延迟一侧不会把证据总量撑过 48 KiB。

## 7. 独立核验(verify.py)

verify.py **不导入** replay.py 的任何代码,协议表在核验器内独立重写,
全部结论从原始证据重新推导:

**现场证据核验 `verify.py evidence RUN_DIR`**

| 检查 | 内容 |
|---|---|
| E1 | evidence.sha256 清单逐项 sha256 复算 |
| E2 | capture.frame_count == 段内实际帧数 |
| E3 | seq 为 0..N-1 连续 |
| E4 | 从 GENESIS 逐帧重算链,末端 == capture.chain_head |
| E5 | 全部帧 run_id 与 capture 一致 |
| E6 | 被观测 ELF 当前 sha256 == capture.elf_sha256(原程序只读) |
| E7 | program.stdout 存在(记录终端原文) |
| E8 | 字段取值范围合法 |

**下游清单核验 `verify.py downstream RUN_DIR LIST.json [--prior P] [--pending F...] [--evidence F...]`**

| 检查 | 内容 |
|---|---|
| D1 | 清单 run_id == capture.run_id |
| D2 | 每个 confirmed 条目都能在证据中找到(按 fh) |
| D3 | conf_no 恰为 1..N,唯一连续 |
| D4 | 每站确认满足 DAG 闭包与次序 |
| D5 | 每个 confirmed 帧独立重查协议表+现场绑定 |
| D6 | 终结互斥(同站不得兼有 e0-END 与 epoch-1 帧) |
| D7 | 证据中每帧恰被交代一次:confirmed ∪ unconfirmable(fh) ∪ unexplainable ∪ foreign |
| D8 | 每个 unexplainable 帧独立重算,确实无法安放 |
| D9 | 每个 unconfirmable 槽位确实没有已确认帧 |
| D10 | list_sha256 复算一致 |
| D11 | (--prior)旧清单中每个确认号在新清单中原号保留 —— 不重发、不改号 |
| D12 | 归档+待核对 ≤ 48 KiB |
| D13 | 清单自述的链/缺口结论与证据独立重算一致 |

## 8. 原程序只读

- 交付前快照:`elf.sha256.before`;
- 观测时 observe.py 现算 ELF sha256 写入 capture.json;
- 核验器 E6 对 ELF 现算并与 capture 比对;
- run_cases.sh 结尾 `sha256sum -c elf.sha256.before` 终验。

四处一致即证明:原程序自始至终未被修改。
