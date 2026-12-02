# 线程等待时段核查台

给值班员用的网页：从同一次**双核 ftrace 采集**的 CSV 摘录里，查出某线程在某个
切入时段之前到底等了多久 CPU、等待的起止时刻、以及它最终切入哪个核；对证据不全
的时段明确标成**待核对**，不硬算。

## 启动

```sh
docker compose up --build      # 打开 http://localhost:8000
```

数据落在 `./data/waits.db`（SQLite，WAL），容器重启不丢。

本机不装 Docker 时也能跑：

```sh
python3 -m pip install -r requirements.txt
uvicorn app.main:app --port 8000
```

## 数据模型

一次采集一个 `capture id`（默认 `demo`）。每次上传是一份**单核摘录**，带：

- `core`：`0` 或 `1`；CSV 每行的 `cpu` 必须与之一致，否则整份拒收。
- `covered_start` / `covered_end`：统一单调时钟（秒）下这份摘录声称完整的范围。
- `gaps`：范围内丢记录的区间，如 `2.1-3.2`（可逗号分隔多个）。

CSV 必填表头：

```
cpu,ts,task,pid,event,prev_state,next_task,next_pid
```

- `sched_switch`：`task/pid` 是被切出的线程，`prev_state` 是它切出后进入的状态，
  `next_task/next_pid` 是切入的线程。
- `sched_wakeup` / `sched_waking`：`task/pid` 是被唤醒的线程。
- 其它事件行跳过；结构错误（时间戳非数、缺列、cpu 对不上）整份拒收。

### 覆盖与丢档

每核的覆盖是各摘录的**并集**：任何一份摘录覆盖到的区间都算有证据。声明为丢记录的
区间如果被另一份补档摘录盖住，就不再是洞。这与"改指定有效集"的语义一致——按有效
集重新判定，而不是被旧摘录的 gap 永久拉黑。

## 判定规则

选线程 + 切入记录（候选列表里的每条切入都带一个不透明 `id`，锁定**具体那一条**
switch 记录，连同所在核；同一时刻两核各有一条切入时也不会互相顶替）：

- **列表点选**：网页把候选的 `id` 作为 `cut_in_id` 提交，后端在**同一份已提交数据**里
  先确认该记录是否还在、再找等待起点并核对两核覆盖，结果必然对应选中的那条切入。
- **手填时刻 / 旧 API（只给 `ts`）**：规则不变——取该线程最近一次
  `next_task = 本线程` 且 `ts <= 给定时刻` 的 switch；同刻多核时按记录顺序取一条，
  调用方不区分具体哪条。

等待计时规则：

1. **切出时仍可运行**（`prev_state ∈ {R, R+}`）→ 从切出时刻开始计等待。
2. **睡眠**（`S/D/I…`）→ 从睡眠后的**首次** `sched_wakeup` 开始计时；若该唤醒发生在
   另一核，照样算起点，结果里注明 `wake_core`。睡眠期间其它 wakeup 不算。
3. **两核证据完整性**：起点到切入的整段，必须在**核 0 和核 1**的覆盖范围内、且不
   与任何丢记录区间相交，才给 `duration_ms`；否则 `status=needs_review`，`duration_ms`
   为 `null`，`review_reason` 取 `no-channel-evidence` / `lost-records` /
   `missing-coverage` / `no-start-evidence` / `no-switch-in-evidence`。
4. **按段判定**：某核缺档只污染与它相交的等待段；同一线程另一段证据完整的等待仍然
   正常计时。

切入核 = 该 switch 的 `cpu`（`target_core`），也就是结果里报告的"切入的核"。

## 上传 / 补档 / 替换

- **补传缺段**：上传同核、不同范围（如 `2.1-3.2`）→ 并档，洞被补上。
- **整份替换同核同一时段**：`covered_start/end` 完全相同 → 旧行在插入新行的**同一事务**
  中退休；查询方读旧快照。
- **失败保留旧档**：解析失败 / 结构错误 → 422，事务回滚，旧档原样可用。
- **更新期间照常查询**：SQLite WAL + 每条查询独立连接；提交前读方看旧集，提交后看
  新集并重新判定（覆盖范围和事件一起重算）。

### 换档后已选切入记录怎么处理

网页上传成功（换档）后会**清掉页面上的旧结果并提示重新选择**，因为旧结果描述的是上一
版摘录。随后对选中记录的每次查询都拿 `cut_in_id` 到当前已提交数据里核对：

- **记录还在**（哪怕原整档已替换、只剩某份重叠补档里的同一条副本）→ 用**当前证据**
  重新计算等待起点与两核覆盖，返回最新判定。
- **记录被删或被改写**（switch 行的任一字段变化即视为另一条记录）→ 返回
  `409 cut-in-stale`，**不会**悄悄改答更早或同刻的另一次切入；网页提示"请重新选择"、
  清空选择并刷新候选列表。
- 手填 `ts` 的调用不锁定记录，仍按"不晚于该时刻的最近一次切入"的旧规则应答。

## 样例（可试跑补档）

```sh
docker compose up --build -d
./samples/seed.sh                       # 灌 core0_full + core1_full（core1 声明丢了 2.1-3.2）
curl -s 'localhost:8000/api/captures/demo/waits?thread=worker&ts=5.3'
#   -> needs_review / lost-records
curl -sS -X POST localhost:8000/api/captures/demo/segments \
  -F core=1 -F covered_start=2.1 -F covered_end=3.2 -F gaps= \
  -F file=@samples/core1_patch_2.1-3.2.csv
curl -s 'localhost:8000/api/captures/demo/waits?thread=worker&ts=5.3'
#   -> timed, 4600 ms（首次唤醒在 cpu1 的 0.70；5.30 切入 cpu1）
```

`samples/core1_replacement.csv` 是另一种走法：同核同范围 `0-8` 整份替换，一步补掉洞。

样例里的 `worker`：0.20 在核 0 睡眠 → 0.70 在核 1 被唤醒 → 5.30 在核 1 切入。

### 同刻切入 + 跨页换档样例

```sh
docker compose up --build -d
./samples/demo_sameinstant.sh           # 端到端跑下面两个场景，全程真实 HTTP
```

`sameinstant_*.csv` 构造了 `worker` 在 **5.0s 同时切入核 0 和核 1** 的数据，脚本演示：

- 场景 A：候选里两条 5.0 切入各有独立 `id`，点核 0 查核 0、点核 1 查核 1，互不串；
  手填 `ts=5.0` 仍走"最近一次不晚于该时刻"的旧规则。
- 场景 B：另一页换档——整份替换后用重叠补档把同一条记录加回来（只剩补档副本也照算）、
  再用同范围补档删掉它（`409 cut-in-stale`，不回退更早切入）、以及把该时刻切入改写
  （同样 `409`，改写后的新记录有自己的新 `id`）。

## HTTP 接口

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/` | 值班页 |
| POST | `/api/captures/{cid}/segments` | 上传/补传/替换一份单核摘录 |
| GET | `/api/captures/{cid}/segments` | 当前有效档 |
| GET | `/api/captures/{cid}/threads` | 出现过的线程 |
| GET | `/api/captures/{cid}/cut-ins?thread=&pid=` | 切入候选（新到旧），每条带不透明 `id` |
| GET | `/api/captures/{cid}/waits?thread=&pid=&cut_in_id=` | **点选**：按锁定的具体切入记录判定 |
| GET | `/api/captures/{cid}/waits?thread=&pid=&ts=` | **手填/旧 API**：最近一次 `ts` 不晚于给定时刻的切入 |

`cut_in_id` 对应的记录已删除或被改写时，`waits` 返回 `409`：

```json
{"detail": {"code": "cut-in-stale", "reason": "cut-in-not-in-evidence",
            "message": "所选切入记录已被删除或改写，请重新选择后再查询。"}}
```

## 测试

```sh
python3 -m pytest tests -q
```
