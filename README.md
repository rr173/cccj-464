# 专色周转后端（spotink）

给多家印厂做专色周转的 HTTP 后端：配色员维护控制网，制版员按专色
**先签后开机**，系统给出同一工单全部专色**同时可生产**的配方、采用的
测量及其剩余余量。纯 Python 标准库（`http.server` + `sqlite3`），无第三方依赖。

## 运行

```bash
python3 run_server.py --db /tmp/spotink.db --port 8077   # 启动服务
python3 sample.py                                        # 另开终端：跑数值样例（真实 HTTP 调用）
python3 -m unittest test_spotink                         # 单元测试（含单纯形法对拍）
```

## 领域模型与需求映射

- **控制网**：纸张 + 印机 + 3 种油墨。配色员提交若干**已测控制点**
  （三墨配比 + 实测 Lab + 各通道误差盒）与**三角单元**（3 个控制点）。
- **合法配方**：落在某三角单元内的点，按参与点的重心权重做**区间插值**，
  得到的整个误差盒（每通道 `[Σλᵢ·loᵢ, Σλᵢ·hiᵢ]`）必须完整落入目标允许盒。
  这是线性约束，用自带的两阶段单纯形法（Bland 规则）精确求解，
  目标函数为最大化最小色值余量。
- **同时可生产**：同一工单全部待签专色联合求解——色值盒约束之外，
  各色 `用量 × 配方墨量比例` 按油墨汇总后不得超过印厂承诺的可用量
  （供料批 open 余量）。不能全部满足时，签出可同时生产的**极大子集**，
  其余给出**无解原因**（色域外/允许盒过窄，附最佳余量；或油墨不足，
  附各墨最低需求 vs 可用量）。
- **依据与用量同事务生效**：签出在同一事务里写入配方（采用的三角单元、
  测量点、权重、插值盒、余量）与锁料划拨（按供料批 FIFO）。
- **先签后开机**：未签出有效配方的目标开机返回 409；开机把锁料按比例
  核销为 consumed 并写入 `prints` 事实（只增不改）。
- **局部撤测/重测**：撤测只撤掉失去证明的**未印**配方并尝试重新分配
  （相邻三角单元能重新证明的继续放行）；重测更新测量值并重验所有用到
  该点的有效配方，仍成立的更新余量继续放行，同时自动重签待重签目标。
- **局部换批**：撤供料批时，未消耗的锁料尽量转移到其他 open 批；
  转移不足的未印配方撤销重签；**已印数量与用料是保留的事实，绝不
  因换批被当作未印再报**。
- **查工单**：`GET /workorders/{id}` 给出每项专色的已印、已锁未印、
  待重签数量与无解原因，以及工单级锁料/已耗/当前可用量。
- **并发一致**：每请求一个 `BEGIN IMMEDIATE` 事务 + 全局写锁，多工单
  同时锁料/撤测时依据与用量一起生效，已作出的开机结果重查一致。

## API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/nets` | 建控制网 `{name,paper,press,inks:[3]}` |
| POST | `/nets/{id}/points` | 提交控制点 `{points:[{weights,lab,err|err_minus/err_plus}]}` |
| POST | `/nets/{id}/triangles` | 定义三角单元 `{triangles:[[p1,p2,p3],...]}` |
| POST | `/nets/{id}/retract` | 局部撤测 `{point_ids:[...]}` |
| POST | `/nets/{id}/remeasure` | 重测 `{points:[{id,lab,err...}]}`（可复活撤测点） |
| GET  | `/nets/{id}` | 查控制网 |
| POST | `/supply` | 承诺供料批 `{ink,qty}` 或 `{batches:[...]}` |
| POST | `/supply/{id}/close` | 冻结供料批余量 |
| POST | `/supply/{id}/retract` | 撤批/换批（锁料转移，已耗保留） |
| GET  | `/supply` | 各批 locked/consumed/free 与可用量 |
| POST | `/workorders` | 工单 `{name,net_id,targets:[{name,center,tol|box_lo/box_hi,qty}]}` |
| POST | `/workorders/{id}/sign` | 签出（`{resign:true}` 强制重签未印部分） |
| POST | `/workorders/{id}/print` | 开机 `{target_id,qty}` |
| GET  | `/workorders/{id}` | 已印/已锁未印/待重签/无解原因/墨账 |

## 数值样例剧情（sample.py 实际输出）

1. 建网：白墨/品红墨/黄墨 + 7 控制点 + 6 三角单元；供料 白60/品红10/黄40。
2. WO1《教材封面》：浅粉 12kg、杏黄 10kg、荧光绿 6kg。签出报告：
   浅粉落 T1（权重 `[0.025,0.807,0.167]`，最小余量 0.66）、杏黄落 T3
   **同时**签出并锁料；荧光绿 `控制网内无可行配方`（最佳余量 −35.15）。
3. 浅粉开机 5kg：`部分已印`，已印 5.0、已锁未印 7.0，用料已核销。
4. WO2《海报》深品红 22kg 首签失败，原因带量：
   `品红墨 最低需求 17.48 > 可用 4.41`；补 20kg 后重签成功。
5. 撤测 P6：杏黄、深品红失去证明 → `待重签`（锁料释放）；浅粉已印 5kg 不动。
6. 撤测 P1：浅粉未印余量由相邻单元 T4 重新分配（权重 `[0.353,0,0.647]`），
   继续放行；已印 5kg 不动。
7. 撤品红墨首批（换批）：浅粉锁料转移到新批，状态仍 `部分已印`，
   已印 5kg 不当作未印再报。
8. 重测 P6（新值复活）：杏黄自动重签 `已锁未印`；深品红因品红墨不足
   保持 `待重签`（原因：`油墨可用量不足`）；再补 5kg 后签出。
9. 包装A/包装B 两工单多线程同时签出：各供料批 `free` 均不为负，
   WO1 已印 5kg 两次重查完全一致。

终态 WO1：浅粉 `部分已印`（5/12）、杏黄 `已锁未印`（10）、
荧光绿 `待重签`（色域外）；WO2 深品红 `已锁未印`（22，最小余量 1.04）。

---

# 成品隔离与出货召回（fg）

专色印完后，库房把同一工单的印张拆开重装。系统在原服务内新增一组
`/fg/*` 接口，办理入库、重装、占包出货、质检问题登记与召回。全部张号
用**连续段**表达，一次开机几十万张也只按段运算，不逐张展开。

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/fg/intakes` | 按本地开机回执入库 `{op_key,print_id,counted_sheets}`；每张回执只能一次 |
| GET  | `/fg/intakes` | 已入库回执清单 |
| POST | `/fg/repacks` | 重装 `{op_key,package_ids,outputs:[{segments:[{package_id,start,end}]}]}` |
| GET  | `/fg/repacks` | 重装记录（旧包 -> 新包） |
| GET  | `/fg/packages` | 全部纸包（在库/占包/已发货/已重装，含是否扣住） |
| GET  | `/fg/packages/{id}` | 单包按连续段列出：包内张号段 -> 回执与原始张号段 |
| GET  | `/fg/inventory` | 各状态包数/张数、当前扣住的包数与张数 |
| POST | `/fg/shipments` | 登记出货单并整单占包 `{op_key,recipient,package_ids}` |
| POST | `/fg/shipments/{id}/confirm` | 确认整单出货 `{op_key}` |
| GET  | `/fg/shipments`、`/fg/shipments/{id}` | 出货单与收件方、包件 |
| POST | `/fg/problems` | 质检问题 `{op_key,print_id,start,end,note?}`（原始张号段） |
| GET  | `/fg/problems` | 问题记录清单 |
| GET  | `/fg/recall?problem_ids=1,2` | 按一条或多条问题查召回（可重叠） |

## 关键语义

- **入库**：库房用本地开机回执号（`prints.id`）+ 实点成品张数登记，每张
  回执只能入库一次；生成唯一包号纸包，张号按出机顺序 `1..N`。原开机
  记录的用墨与委印份额不受影响（只读 `prints`）。
- **重装**：所选旧包必须全部未发货、未被出货单占用；`outputs` 按新包实际
  叠放顺序给出从旧包取出的连续张号段（段内顺序保持、首尾都含）。一次重装
  必须用完所有选中旧包、每张恰好出现一次；旧包退出库存（`state=repacked`），
  新包用新包号。可把被隔离包里的干净段取出单独成包。
- **按段追溯**：`fg_segments` 同时保存包内张号段与对应回执的原始张号段，
  查询包件即可看出它对应哪次开机的哪些原始张号。
- **占包/出货**：出货单指定收件方与一组现存纸包，登记后整单占包（`reserved`），
  确认时整单 `shipped` 并保留包件与收件方记录。含问题纸张的包不能占包或发货。
- **隔离**：质检按已入库回执 + 原始张号范围登记问题。任何**当前纸包**（在库或
  被待发单占用）只要含其中一张就整包扣住；重装后按新包实际张号重新判定
  （脏段新包仍扣住，干净段新包放行）。命中待发单中任一包 -> 该单作废
  （`state=void`）并释放整单所占的包；已确认发货保留，转入召回历史。
- **召回**：`GET /fg/recall` 列出当前受影响包、包内问题张号段与对应原始张号段，
  以及历史出货单、收件方、受影响包与张数。多条问题可重叠，包内按张号区间求并集，
  同一张只计一次。
- **并发定序**：质检登记与出货确认同时办理时，先登记问题则该单不能确认发货
  （作废后 `confirm` 409），先确认发货则该单必须出现在召回结果中。
- **原子与幂等**：所有写操作带办理号 `op_key`，同号同内容重放返回原结果，
  同号改内容 409。每个请求在 `BEGIN IMMEDIATE` 事务内执行，非法/冲突操作
  整体回滚，不留半成品；重启后出货与隔离事实仍在。
- **张数规模**：问题/取纸段都按闭区间存储与计算，几十万张的开机只产生少量
  段行，办理与查询不按总张数展开。

## 本地可复跑样例

```bash
python3 demo_finished_goods.py          # 自动起服务、跑完收掉
# 或手动起服务后只发请求：
python3 run_server.py --db /tmp/fg.db --port 8093
python3 demo_finished_goods.py http://127.0.0.1:8093
```

剧情覆盖：回执入库 -> 一次重装（混合取纸段、旧包退出）-> 一包确认出货、
两包占住待发单 -> 质检登记中间蹭脏段、整包扣住并作废待发单 -> 拆开问题包，
干净段重新占包发货 -> 补登重叠问题后按多条问题查召回（同一张只计一次）->
重送/改内容、重启后复查。

## 代码结构（新增）

```
spotink/fg.py                成品入库/重装/占包出货/问题隔离/召回（fg_* 表）
test_fg.py                   成品隔离与召回单元测试
demo_finished_goods.py       本地真实 HTTP 样例（含重启与幂等复查）
```

---

# 班次排产与报工（shift）

多台专色印机共用**一组洗车工**。系统在原服务内新增 `/shift/*` 接口：
调度员登记班次场地与批次、推进现场时钟、随时查班表（每项洗车/印刷的
起止格、实绩与未排入批次）；机长照班表在开始格报洗车/开机，报工走原有
配方、锁料与委印份额闸口。纯标准库，表为 `shift_*`，与原表同库同事务。

## 运行与本地样例

```bash
python3 -m unittest test_shift            # 23 个单元测试（含调度完备性对拍思路）
python3 demo_shift.py                     # 自动起服务（端口 8094）、跑完含重启收掉
# 或手动起服务后只发请求：
python3 run_server.py --db /tmp/shift.db --port 8094
python3 demo_shift.py http://127.0.0.1:8094
```

`demo_shift.py` 真实 HTTP 剧情覆盖两条必演主线：

1. **两台机争用洗车组**：P1/P2 初始都是 K 组，两批都要 K→R（有向工时
   2 格）；唯一洗车组把两笔洗车串行成 P1 `[0,2)`、P2 `[2,4)`，印刷分别
   `[2,5)`、`[4,6)`；按格推进时钟报工，同办理号重送取同一回执、改内容
   409，受管印机的原 `/workorders/{id}/print` 入口被 409 守卫挡住。
2. **已报洗车批次取消、同色后批照表开机**：P1 上 C1 的 R→B 洗车
   `[5,7)` 报工后 C1 取消；已报洗车作为实绩保留、P1 处于 B 组；后来的
   C2 同为 B 组，班表不再排洗车，印刷 `[7,9)` 直接报工成功并生成
   `prints` 回执与墨耗。

另覆盖：停用与已报占用重叠 409、时钟推进后陈旧开始格不能补报、
重启后班表/色组/办理号缓存仍在。

## 领域口径

- **一个班次**（`shift_state` 单行）：从 0 开始的整数时间格，最多 24 格；
  最多 3 台印机、8 个批次。区间 `[start,end)` 含开始格、不含结束格；
  洗车与印刷都不可拆分，工时均为正整数格。
- **印机与色组**：开班登记每机代号（必须等于控制网 `nets.press`）、
  初始色组、班内停用区间，以及**有向**洗车工时 `(from_color,to_color,slots)`
  （可按机登记覆盖全班通用矩阵）。批次印机不由批次填写，而取其工单控制网
  已指定的印机；未登记为受管印机的控制网不能登记批次。
- **批次**：对应一个未印完的工单专色（`target_id` 唯一，同一目标本班
  只能一批），注明本次开机用量 `qty`（kg，排产不提前扣量）、色组、
  连续印刷工时 `duration`、最早开机格 `earliest`、最晚完工格 `deadline`、
  优先级 `priority`（整数，越大越高；同优先级按登记先后）。印刷结束格
  `end <= deadline` 即按时，**恰好到期算按时**。
- **资源规则**：每台印机同一时间只干一项活；洗车同时占用印机与唯一
  洗车组（所有洗车区间全局互不重叠）。改色组必须在该批开印前按该机
  **当前色组直接**洗到该批色组（查有向工时，不经过中间色）；同色直接
  印；空等、停机、印刷都不改变色组，只有已报工洗车改变现场色组。
- **编排目标**：班表不持久化编排结果，每次查询/变动/报工/时钟推进都按
  当前状态确定性重算。选批按 `(优先级降序, 登记先后升序)` 做字典序
  最大化：贪心保证第一项排入情况有差异的高优先批次优先保住（可行性由
  “每机批次顺序全排列 + 链上最早放置 + 槽位回溯兜底”的完备搜索判定）；
  排入集合相同时任取满足规则的班表，本实现返回确定性规范解。未排入批次
  带 `reason`（窗口不足/缺少有向洗车工时/印机与洗车组争用）。
- **状态与报工**：`shift_reports` 只增保存已报工洗车/开机事实（办理号
  唯一、每批每类动作至多一条），视为按登记工时做完，实际占用区间与
  `prints.id` 开机回执保留。报工必须在**当前班表所列开始格**办理
  （`clock == item.start`，可在同一格连续办理多项互不冲突的操作；
  请求可带回 `start` 做一致性校验）；时钟只能向前推进，错过的开始格
  不能补报。
- **取消/停用交错**：可取消尚未开机（无 print 报工）的批次——即使它的
  洗车已报工：取消后该批退出编排，但已报洗车的色组效果与占用保留，
  惠及后续同色批次；仅安排未报的洗车没有任何效果。补登停用区间不得与
  任何已报工实际占用重叠，且开始格不得早于当前时钟。所有 HTTP 请求在
  `BEGIN IMMEDIATE` + 全局写锁内串行，交错结果可按一个实际受理顺序解释。
- **正式开机闸口**：班次开机报工内部以班表路径调用
  `core.print_target(via_shift=True)`，仍须满足已有有效配方、锁料核销与
  委印份额规则；只有开机成功才写 `shift_reports` 印刷实绩并回链
  `prints.id`，原有墨耗、委印扣量与本班开机实绩同一事务生效。班内
  已登记印机（受管印机）的原 `/workorders/{id}/print` 入口由
  `core.print_target` 守卫拒绝（409，提示走 `/shift/report`）；未登记
  印机继续按原方式开机。
- **幂等与重启**：所有写操作带 `op_key`（`shift_idem`），同号同内容
  重放返回原结果，同号改内容 409；全部状态在 SQLite，重启后班表、
  实绩、现场色组与办理号缓存均可继续使用。

## HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/shift` | 开班 `{op_key,slots?:24,presses:[{press,name?,initial_color}],wash_times:[{press??,from_color,to_color,slots}],downtimes?:[{press,start,end,note?}]}` |
| GET | `/shift`（或 `/shift/schedule`、`/shift/plan`） | 当前时钟/印机当前色组/全部批次与每项洗车印刷起止格、状态、实绩、未排入批次、优先级排名 |
| POST | `/shift/clock` | 推进现场时钟 `{op_key,slot}`（只能向前，0..slots） |
| POST | `/shift/batches` | 登记批次 `{op_key,target_id,qty,grams?,color,duration,earliest,deadline,priority,name?}` |
| POST | `/shift/batches/{id}/cancel` | 取消未开机批次 `{op_key}`（已报洗车允许） |
| POST | `/shift/downtimes` | 补登未来停用 `{op_key,press,start,end,note?}`（不得压已报占用） |
| POST | `/shift/washes` | 追加/更新有向洗车工时 `{op_key,wash_times:[...]}`（可带 `press`） |
| POST | `/shift/report` | 报工 `{op_key,batch_id,kind:'wash'\|'print',start?,grams?}`；开机成功回链 prints/委印回执 |
| GET | `/shift/reports` | 全部已报工洗车/开机实绩 |
| POST | `/shift/compare` | 按字典序比较两份安排 `{op_key?,plan_a:<id列表或班表>,plan_b:...}` |

`GET /shift` 返回的每个动作项形如
`{key:"wash:3"|"print:3", kind, batch_id, press_code, start, end, duration,
color_from, color_to, status:"planned"|"reported", report_id?, print_id?}`；
批次视图含 `planned_wash/planned_print/actuals/on_time/placed/unplaced_reason`，
顶层 `unplaced` 给出未排入批次与原因，`ranking` 给出字典序排名。

## 代码结构（新增）

```
spotink/shift.py             班次表结构使用 store.SCHEMA 的 shift_* 表；
                             开班/登记/时钟/取消/停用/报工/比较 + 确定性编排器
                             （每机顺序枚举 + 最早放置 + 槽位回溯完备兜底）与原入口守卫
test_shift.py                23 个单元测试（规则/争用/优先级/报工/取消/停用/
                             委印贯通/重启/进程内 HTTP）
demo_shift.py                本地真实 HTTP 样例（两车争洗车组 + 取消后同色续开 + 重启）
```

---

# 专色委印份额办理（comm）

```
spotink/solver.py   两阶段单纯形法 + 控制网联合配方搜索（区间插值 LP）
spotink/store.py    SQLite 表结构（prints/consumed 只增不改，fg_* 成品事实）
spotink/core.py     签出/开机/撤测/重测/换批/查询（开机含委印份额闸口）
spotink/server.py   HTTP 层（每请求一事务 + 全局写锁，hq/factory 两角色，/fg 与 /shift 接口）
spotink/fg.py       成品入库/重装/占包出货/质检隔离与召回
spotink/shift.py    班次排产与报工（shift_* 表、确定性编排器、时钟/报工/取消/停用/比较、原入口守卫）
spotink/comm/       委印份额办理（见下）
  crypto.py         可信节点密钥簿 + HMAC-SHA256 凭据签名/来源链核验
  schema.py         印厂 comm_* 表、总部 hq_* 表
  factory.py        印厂：拨付导入/绑定/开机扣份额/转出冻结/离线接收
  hq.py             总部：登记/拨付/乱序摄入/待核查续办/核账
run_server.py       入口（--role hq|factory --node-id --keybook）
sample.py           数值样例（真实 HTTP 调用，含断言）
demo_commission.py  三节点委印剧情（真实 HTTP，离线/乱序/重送/竞争）
demo_finished_goods.py  成品隔离与出货召回剧情（真实 HTTP，含重启/幂等）
demo_shift.py       班次排产报工剧情（两车争洗车组、取消后同色续开、重启）
test_spotink.py     单元测试（单纯形法 vs 顶点枚举对拍 300 组随机 LP）
test_commission.py  委印单元测试（双库/凭据链/离线/乱序/幂等/并发/重启）
test_fg.py          成品隔离与召回单元测试（重装/扣住/作废/召回去重/重启）
test_shift.py       班次排产报工单元测试（编排/优先级/报工闸口/委印/HTTP/重启）
```


总部登记**单色委印单**（固定色值允许盒 + 总量，正整数克），把份额分批
拨给印厂；各印厂与总部**独立运行、各用自己的数据库**，离线期间凭签名
凭据继续开机、互相转交或回交，总部事后按实印与明确收回的余量核账。

## 启动三节点（各一个进程、各一个 SQLite 库）

先准备共享密钥簿（只模拟可信节点，人工分发）：

```bash
echo '{"hq":"k-hq","f1":"k-f1","f2":"k-f2"}' > /tmp/keys.json
python3 run_server.py --role hq      --db /tmp/hq.db --port 8090 \
        --node-id hq --keybook /tmp/keys.json     # 总部核账
python3 run_server.py --role factory --db /tmp/f1.db --port 8091 \
        --node-id f1 --keybook /tmp/keys.json     # 甲厂（本地原系统+份额）
python3 run_server.py --role factory --db /tmp/f2.db --port 8092 \
        --node-id f2 --keybook /tmp/keys.json     # 乙厂
python3 demo_commission.py                        # 一键跑完完整剧情
```

不带 `--role/--node-id/--keybook` 时仍是原来的单机配色服务，旧接口不变。

## 关键语义与需求落点

- **绑定**：委印单只能绑定本地一项**尚未开机、允许盒相同**的工单专色；
  一项本地专色只绑一张委印单，一厂在同一委印单只用这一项
  （`POST /comm/bindings`，三条唯一性都在库内约束）。
- **开机双闸口、同事务生效**：受管目标走原 `/workorders/{id}/print`
  入口也强制份额检查，必须同时满足本地“先签后开机/锁料核销”和该厂持有
  份额；实印回执、墨耗核销、份额扣减在同一个 `BEGIN IMMEDIATE` 事务里
  一起生效或一起回滚。计量用正整数克 `grams`（1kg=1000g，整千克也可
  用原 `qty`）。非受管目标完全按原方式办理。
- **转出办成即冻结**：`POST /comm/handoffs` 一旦返回，发送方台账
  `sent_grams` 立即增加，重启或收方无应答都不回滚。转出按来源凭据拆成
  若干**份额子凭据（slice）**，内嵌父凭据原文并由转出方签名，收方在
  总部、原转出方都离线时也能凭密钥簿核验整条来源链。
- **一次性接收**：凭据 `cred_id` 全链唯一 + 库内 UNIQUE，指定收方
  `POST /comm/transfers/redeem` 只能接收一次；收方可随即再转出，链可
  多跳，环/重放/克数不闭合一律拒收。
- **总部乱序核账**：`POST /hq/intake` 批量接收迟到、乱序、重送的记录。
  来源（合法拨付/转交链）未齐的置 `pending` 待核查；任何新记录到达都会
  自动重放全部 pending，依据补齐即续办。实印核实后写入只增不改的
  `hq_prints`，**永久计入已印**；回交核实后份额进入总部可再拨池。
- **不可双花**：所有动用都落在具体来源凭据行上（`used/sent/returned`
  克数），写入前校验该行余量；同一份额不能同时实印、回收或被另一厂使用。
- **办理号幂等**：所有新写操作携带 `op_key`；同号同内容重放返回原结果，
  同号改内容 409 拒绝。总部事件可用 `event_uid` 去重，重送沿用原结论。
- **重启续办**：全部状态在 SQLite 落库，进程重启后冻结的份额、待核查
  记录、办理号缓存都在，可继续办理。

## HTTP 用法一览

### 总部（role=hq）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/hq/orders` | 登记委印单 `{op_key,name,box_lo/box_hi 或 center/tol,total_grams}` |
| POST | `/hq/allocations` | 拨付 `{op_key,order_id,factory,grams}`，返回可人工递送的签名凭据 |
| POST | `/hq/intake` | 批量接收 `{records:[{event_uid?,credential}]}`，逐笔 verified/pending/rejected |
| POST | `/hq/reprocess` | 主动重放待核查记录 |
| GET  | `/hq/orders/{id}` | 已确认实印/在途/可再拨/待核查/各笔实印的厂与本地回执 |
| GET  | `/hq/pending`、`/hq/events` | 待核查记录、全部事件流水 |

### 印厂（role=factory，同时保留全部原配色/工单接口）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/comm/allocations/import` | 导入总部拨付凭据 |
| POST | `/comm/bindings` | 绑定本地工单专色 `{op_key,order_id,target_id}` |
| POST | `/comm/transfers/redeem` | 离线核验并一次性接收转交凭据 |
| POST | `/comm/handoffs` | 转出/回交 `{op_key,order_id,kind:transfer\|return,to_node,grams}` |
| POST | `/workorders/{id}/print` | 原开机入口；受管目标须带 `op_key`+正整数 `grams` |
| GET  | `/comm/shares`、`/comm/handoffs`、`/comm/outbox` | 厂内可用份额、交接结果、待回传记录 |

## 核账口径（`GET /hq/orders/{id}`）

- `confirmed_printed_grams`：已确认实印（永久事实）；
- `outstanding_grams`：已拨但尚未确认实印或收回（各厂持有中的量）；
- `reallocatable_grams`：可再拨 = 订单未拨出量 + 已回交且总部持有的量；
- 恒等式：`总量 = 可再拨 + 在途 + 已确认实印`（回收持有的部分计入可再拨）。
