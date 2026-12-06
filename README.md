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

## 代码结构

```
spotink/solver.py   两阶段单纯形法 + 控制网联合配方搜索（区间插值 LP）
spotink/store.py    SQLite 表结构（prints/consumed 只增不改）
spotink/core.py     签出/开机/撤测/重测/换批/查询（开机含委印份额闸口）
spotink/server.py   HTTP 层（每请求一事务 + 全局写锁，hq/factory 两角色）
spotink/comm/       委印份额办理（见下）
  crypto.py         可信节点密钥簿 + HMAC-SHA256 凭据签名/来源链核验
  schema.py         印厂 comm_* 表、总部 hq_* 表
  factory.py        印厂：拨付导入/绑定/开机扣份额/转出冻结/离线接收
  hq.py             总部：登记/拨付/乱序摄入/待核查续办/核账
run_server.py       入口（--role hq|factory --node-id --keybook）
sample.py           数值样例（真实 HTTP 调用，含断言）
demo_commission.py  三节点委印剧情（真实 HTTP，离线/乱序/重送/竞争）
test_spotink.py     单元测试（单纯形法 vs 顶点枚举对拍 300 组随机 LP）
test_commission.py  委印单元测试（双库/凭据链/离线/乱序/幂等/并发/重启）
```

---

# 专色委印份额办理（comm）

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
