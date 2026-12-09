# 实验报告:重接与提前结束的区分、缺段补齐、错接拦截、双读者

全部结论来自**实际运行**的记录(`runs/`),案例证据由真实运行派生
(`cases/`)。一键复现:`bash tools/run_cases.sh`,结尾输出
`ALL CASES DONE` 且退出码 0(本次复现:0 个 FAIL,核验 8/8、12/12、
13/13 全过)。

任务要求与案例对应:

| 要求 | 案例 |
|---|---|
| 重接/提前结束终端不可区分,记录可区分 | 00、01 |
| 运行观测与离线回放一起交付 | 全部(tools/observe.* + tools/replay.py) |
| 缺段时指出哪些已确认、哪些无法确认 | 02 step1 |
| 同次运行补段消除缺口;他运行同号帧不得填入 | 02 step2、03a/03b |
| 完整 / 漏中段后补齐 / 错接,用实际运行记录验证 | 01、02、03 |
| 已确认帧不重发 | 02 step2(补段重复投递一次) |
| 归档+待核对 ≤ 48 KiB | 04、汇总(D12 全程强制) |
| 原程序只读 | 汇总(sha256 四处一致) |
| 补段后已交付帧保留原确认号 | 02 step2(D11) |
| 同一现场可有完整帧与无法解释的帧 | 03c/03d |
| 实时+延迟两读者,延迟侧不拖停另一侧、不撑破总量 | 04 |
| 现场证据与下游清单均独立核验 | 全部(verify.py E1–E8、D1–D13) |

## 案例 00:终端行为 —— 三档完全相同

直接运行原程序(未观测):

```
normal exit=0 stdout=trial ended
edge   exit=0 stdout=trial ended
early  exit=0 stdout=trial ended
bogus  exit=2 (非0,参数错误)
```

重接(edge)与提前结束(early)在终端上**看不出任何区别**:同样的
输出、同样的退出码。区别只在记录里(见案例 01)。

## 案例 01:三档回放 —— 记录可区分

| 运行 | 帧数 | 判定 | 已确认 | 无法确认 | 链 | 交付 |
|---|---|---|---|---|---|---|
| normal-01 | 6 | COMPLETE | 6 | 0 | verified | ok |
| edge-01 | 10 | COMPLETE | 10 | 0 | verified | ok |
| early-01 | 7 | INCOMPLETE | 7 | 1(st2.term) | verified | withheld |

- normal:两站各 3 帧(READ、CONFIRM、e0-END),无重接。
- edge:两站各 5 帧,含 RECONNECT(1,2)与重接后 READ(1,3)、END(1,5)。
- early:子站(站2)在 e0.p1 后消失 —— 无终结帧。回放以合成期望
  `st2.term` 指出"该站既无 e0-END 也无 RECONNECT",即**提前结束**。
  旁证:capture.json 记录子进程退出码 7(LATE),父进程 0 —— 父进程
  把子进程的异常退出码吞掉了,所以终端上看不出;记录里看得一清二楚。
- 现场读数各自锚定(normal A=671/B=940,edge A=396/B=541,
  early A=921/B=954),全部 peer 帧 sample 与现场一致。

## 案例 02:漏中段后补齐(同次运行补段)

从 edge-01 的真实证据抽走 seq 3,4,5 作为主证据,抽出的三帧作补段。

**step1(缺段)** —— 判定 INCOMPLETE,已确认 3 帧,无法确认 7 条,
缺口 `after_seq=2, before_seq=6, missing=[3,4,5]`,链头
`open: 缺段未闭合,末端链值待核对`,交付 withheld:

```
已确认:  #1 st1.e0.p0  #2 st2.e0.p0  #3 st2.e0.p1
无法确认:
  st1.e0.p1  missing(本运行证据中无此帧)
  st1.e1.p2  blocked(前序 st1.e0.p1 未确认)
  st1.e1.p3  blocked(同上)
  st1.e1.p5  blocked(同上)
  st2.e1.p2  missing
  st2.e1.p3  missing
  st2.e1.p5  blocked(前序 st2.e1.p2 未确认)
```

**step2(补段到达)** —— 补段重复投递一次(验证去重),回放带
`--prior step1` 清单:判定 COMPLETE,确认 10 帧,缺口归零,链头
`verified`,交付 ok。

- **保留原确认号**:step1 的 #1/#2/#3 在 step2 中仍是 #1/#2/#3
  (fh 相同、号相同,核验 D11 通过)—— 已给下游的帧不重发、不改号;
- **去重**:重复投递的补段被识别为重复(同 fh),忽略,不产生新确认号;
- 新确认号 #4–#10 只发给补段闭合后新可确认的帧。

## 案例 03:错接 —— 另一运行的同号帧不得填入

主证据同案例 02(缺 seq 3,4,5),外来帧取自另一次真实运行 edge-02
的同号段(帧号、槽位、动作完全对应,但读数与链值属于另一现场)。

| 子案例 | 构造 | 结果 |
|---|---|---|
| 3a 外来补段 | edge-02 原样同号段 | foreign=3,逐条列出;缺口仍在;INCOMPLETE,交付 withheld |
| 3b 合流错接 | 外来帧混入同一日志 | 同上:外来帧被识别列出,不得填入缺口 |
| 3c 伪造 run_id | 外来帧改挂本运行 run_id | unexplainable=3:hash-mismatch(帧内容与链值不符)+ chain-break;另有 sample-mismatch(应为本现场读数 541,实为 149)。**同一现场完整帧与无法解释的帧并存**(3 帧已确认、3 帧无法解释) |
| 3d 重算链(边界) | 攻击者把外来帧的 prev/fh 重算接到本链上 | 见下方边界分析 |
| 3e 篡改运行目录 | 错接段冒充本运行证据,伪造/不重写清单 | 独立核验拒绝:不改清单→E1 FAIL;重写清单→E4 FAIL(链到不了 capture.chain_head) |

**3d 边界分析(forge-full)**:若攻击者掌握链式格式并重算外来帧的
prev/fh,单帧层面有 1 帧伪造的 RECONNECT 进入 confirmed(它满足
槽位表与 zero 角色,且链上自洽)—— 这是纯哈希链的已知边界。但运行级
防线仍然拦截交付:

1. 其余外来帧带真实读数,与本次现场不符 → unexplainable(sample-mismatch);
2. 链末端到不了 capture.chain_head → `chain_head=open`;
3. 判定 INCOMPLETE + unexplainable>0 → **交付 withheld**;
4. 独立核验 E4(链必须闭合到 capture 清单的 chain_head)同样拒绝。

结论:单帧不可尽信,**运行级锚点(capture.chain_head)+ 现场读数绑定 +
交付闸门**共同保证错接无法形成可交付清单。要伪造出可交付清单,攻击者
必须同时伪造观测器封存的 capture.json —— 而那已超出"错接/补段"范畴,
属于伪造整个观测现场,且仍过不了 E1/E4 的清单核验。

## 案例 04:两读者(实时 + 延迟)

对一次 paced 运行(每帧 200ms、段卷 700B,runs/live-edge)同时跑两个
跟随式读者;reader-late 中途被 SIGSTOP 1.2s 模拟停滞。

- **延迟侧不拖停另一侧**:实时读者最大确认延迟 341.4ms
  (帧 1 受启动竞争影响;其余帧 11.8–135.7ms,均远小于停滞时长),
  停滞期间实时读者继续确认,无任何阻塞;
- **清单一致**:两读者 list_sha256 相同(10 帧,逐字节一致);
- **总量不突破**:两读者各自累计的 `归档+待核对` 峰值均为
  **3103 / 49152 字节**(约 6.3%);
- 两读者的 downstream.json 均通过 verify.py 全部 12 项核验。

架构保证:观测器只写不读读者状态;读者各自持游标、独立累计预算,
因此任何一侧的停滞都无法传导到另一侧或写者。

## 汇总:证据总量与只读校验

```
cases/00-terminal                  165 B
cases/01-modes                  11,599 B
cases/02-gap-then-filled        15,294 B
cases/03-mis-spliced            51,137 B   (含 4 套错接变体+2 套篡改目录,整体目录;
                                            单次"归档+待核对"由 D12 单独核算,均 ≤48KiB)
cases/04-two-readers            16,463 B
runs/normal-01                   4,019 B
runs/edge-01                     5,357 B
runs/edge-02                     5,357 B
runs/early-01                    4,362 B
runs/live-edge                   5,819 B
```

每次核验的"归档+待核对"由 D12 逐项核算(最大一次 8,585 / 49,152 字节)。

原程序只读:

```
$ sha256sum -c elf.sha256.before
/workspace/.task-inputs/lab-02.elf: OK
```

交付前快照、观测时现算(capture.json)、核验器 E6 现算、结尾终验,
四处 sha256 一致:`936c5098…6240b0a`,原程序自始至终未被修改。

## 判定依据速查

- **重接 vs 提前结束**:记录中有无 RECONNECT(1,2)/e1 帧(重接),
  或该站终结帧缺失(提前结束,stN.term 无法确认);终端输出两者相同。
- **补段能否消除缺口**:链是否逐帧闭合到 capture.chain_head —
  同次运行的补段必然闭合;他运行的同号帧链值接不上,永远填不进。
- **已确认帧**:补段前后 conf_no 不变(不重发、不改号);重复投递去重。
- **无法解释帧**:逐条给出原因(链断裂/哈希不符/读数与现场不符/槽位冲突),
  与完整帧并列输出,互不掩盖。
