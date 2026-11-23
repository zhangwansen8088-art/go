# 真实链路演练清单

从「一条真实消息」走到「启用的人格版本」，全程用真实模型、真实数据。
按顺序做，每一步都有**预期结果**和**失败先查什么**。

预计 30–50 分钟，其中模型调用占大半。

---

## 0. 前置检查

```bash
docker ps                        # 能起容器（Postgres）
curl -s http://127.0.0.1:11434/api/tags | head -5   # 本地 Ollama 在线
ollama list | grep -E "gemma|qwen"                  # 至少有一个能对话的模型
```

本清单用 `gemma4:12b-it-q4_K_M`（非思考模型，行为稳定）。
用思考型模型（DeepSeek V4 等）时要额外设 `MEM_LLM_REASONING_EFFORT=low`，
否则输出预算会被思考吃光、正文为空。

---

## 1. 起数据库（临时用，退出即删）

```bash
docker run -d --name sa-live-pg \
  -e POSTGRES_USER=super_agent -e POSTGRES_PASSWORD=pgpass \
  -e POSTGRES_DB=super_agent -p 55440:5432 postgres:16-alpine
# 等它就绪
until docker exec sa-live-pg pg_isready -U super_agent -d super_agent >/dev/null 2>&1; do sleep 1; done
echo READY
```

**预期**：打印 `READY`
**失败先查**：`docker logs sa-live-pg | tail -20`

---

## 2. 建表

```bash
cd backend
export DATABASE_URL="postgresql+psycopg://super_agent:pgpass@127.0.0.1:55440/super_agent"
uv run alembic upgrade head
```

**预期**：最后一行是 `Running upgrade 0007 -> 0008`
**失败先查**：`DATABASE_URL` 端口/密码是否与第 1 步一致

---

## 3. 起三个进程（缺一不可）

后端要三个进程同时跑：API、Worker（执行任务）、Relay（派发任务）。
**只起 API 的话，导入的消息永远不会被分析**——这是第一次演练最容易踩的坑。

```bash
# 终端 1：API（同时托管前端）
cd backend
export DATABASE_URL="postgresql+psycopg://super_agent:pgpass@127.0.0.1:55440/super_agent"
export REDIS_URL="redis://127.0.0.1:6399/0"          # 没有 Redis 也行，会退回数据库轮询
export MODEL_BASE_URL="http://127.0.0.1:11434/v1"
export MODEL_NAME="gemma4:12b-it-q4_K_M"
export MODEL_API_KEY=""
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

```bash
# 终端 2：Worker（同一个出口变量）
cd backend && export DATABASE_URL=… REDIS_URL=… MODEL_BASE_URL=… MODEL_NAME=… && uv run python -m app.worker_main
```

```bash
# 终端 3：Relay
cd backend && export DATABASE_URL=… && uv run python -m app.relay_main
```

**预期**：`curl -s localhost:8000/health` 返回 200；Worker/Relay 日志里没有报错循环
**失败先查**：三个进程的 `DATABASE_URL` 必须完全一致；Worker 连不上 Redis 时日志会提示已退回数据库轮询（正常）

---

## 4. 建用户与数据源

```bash
curl -s -X POST localhost:8000/api/users \
  -H 'Content-Type: application/json' -d '{"email":"live@example.com"}'
# => {"id":1,"email":"live@example.com"}

curl -s -X POST localhost:8000/api/data-sources \
  -H 'Content-Type: application/json' \
  -d '{"user_id":1,"kind":"telegram","label":"Telegram 演练"}'
# => {"id":1,"kind":"telegram","label":"Telegram 演练"}
```

**失败先查**：重复 email 会返回 409（不是错误，换一个邮箱即可）

---

## 5. 接入 Telegram（本机无需公网）

1. Telegram 里找 **@BotFather** → `/newbot` → 拿到 `123456:ABC...`
2. 自己定一个 secret：`openssl rand -hex 24`

```bash
export TELEGRAM_BOT_TOKEN=123456:ABC...
export TELEGRAM_SECRET_TOKEN=<上面那个随机串>
```

把这四个变量补进**第 3 步的 API 与 Worker 终端**（重启它们）：

```bash
TELEGRAM_BOT_TOKEN=... TELEGRAM_SECRET_TOKEN=... TELEGRAM_USER_ID=1 TELEGRAM_SOURCE_ID=1
```

然后起轮询：

```bash
cd tools/telegram
TELEGRAM_BOT_TOKEN=... TELEGRAM_SECRET_TOKEN=... \
TELEGRAM_WEBHOOK_URL=http://127.0.0.1:8000/api/gateways/telegram/webhook \
./poll.py
```

**预期**：`polling -> http://127.0.0.1:8000/...`
**失败先查**：后端 API 终端此时应能访问；不要同时开 webhook（Telegram 只保留一种投递方式）

---

## 6. 发一条真实消息

用手机或 Telegram 桌面版给这个 bot 发几句**有信息量**的话，例如：

> 明天下午三点在楼下等你，记得带伞。

```bash
curl -s "localhost:8000/api/events?user_id=1" | head -c 400
```

**预期**：能看到该事件，`status` 从 `received` → `analyzing` → `ready`
**失败先查**：
- 一直是 `received` → Worker 没起（回第 3 步）
- `analysis_failed` → 看 Worker 日志；确认模型名可用
- 没有事件 → API 终端有没有收到 POST；secret 是否一致（不一致是 403）

---

## 7. 生成候选回复

```bash
curl -s -X POST "localhost:8000/api/replies/1/replies?user_id=1" -i | head -5
# => 202 Accepted，响应里带着 request_id

sleep 30 && curl -s "localhost:8000/api/replies/1/replies?user_id=1"
```

**预期**：返回 3 条候选回复，切题、口吻自然
**失败先查**：任务失败会在事件/回复接口里体现；看 Worker 日志

---

## 8. 反馈一条候选

```bash
curl -s -X POST localhost:8000/api/feedback \
  -H 'Content-Type: application/json' \
  -d '{"user_id":1,"candidate_id":1,"action":"accepted"}'
```

**预期**：`200`；若该候选背后有可提炼的内容，会生成一条**记忆提案**
**注意**：记忆永远不会自动写入，必须人工审核（第 9 步）

---

## 9. 审核记忆

```bash
curl -s "localhost:8000/api/memories/proposals?user_id=1"
# 拿到 proposal id 后：
curl -s -X POST "localhost:8000/api/memories/proposals/1/review" \
  -H 'Content-Type: application/json' -d '{"user_id":1,"action":"approved"}'
```

**预期**：返回 `{"status":"approved","memory_id":N,...}`
**失败先查**：`action` 只能是 `approved` 或 `rejected`；别人家的提案返回 404

---

## 10. 蒸馏人格版本

至少需要 **3 条**已分析（`ready`）的事件——所以第 6 步多聊几句。

```bash
curl -s -X POST "localhost:8000/api/persona/distill" \
  -H 'Content-Type: application/json' -d '{"user_id":1}' -i | head -5   # 202 + task id
sleep 120
curl -s "localhost:8000/api/persona/versions?user_id=1"
curl -s "localhost:8000/api/persona/versions/1?user_id=1"
```

**预期**：版本 `status=ready`，claims 按四个维度分开，每条都带证据
**失败先查**：`building` 一直不动 → Worker/Relay；`failed` 看错误字段

**质量自查**（重要）：逐条看 claim——
- 同一条结论是否只出现在一个维度？
- personality 维度是「概括判断」还是原句照搬？
- 有没有明显错误的归类？

---

## 11. 启用版本，验证它真的起作用

```bash
curl -s -X POST "localhost:8000/api/persona/versions/1/activate" \
  -H 'Content-Type: application/json' -d '{"user_id":1}'
# 再发一条新消息，等分析完成后生成回复
```

**预期**：新回复的口吻与蒸馏出的人格一致
**失败先查**：`activate` 是否 200；版本是否 `ready`

---

## 12. 核对用量

```bash
FROM=$(date -u +%Y-%m-01); TO=$(date -u +%F)
curl -s "localhost:8000/api/usage?user_id=1&from=$FROM&to=$TO" | python3 -m json.tool | head -20
```

**预期**：`total_calls` 与刚才的操作次数大致吻合（分析 1 次/条、回复 1 次、蒸馏 4–5 次）
也可打开 <http://127.0.0.1:8000> 用前端「用量」面板按月查看。

---

## 13. 撤销数据源（演练收尾）

```bash
curl -s -X POST localhost:8000/api/data-sources/1/revoke \
  -H 'Content-Type: application/json' -d '{"user_id":1}'
```

**预期**：`{"id":1,"revoked_at":"..."}`；再发 Telegram 消息会**不再入库**（轮询日志显示 `imported: 0` 或 403 拒绝）
**注意**：撤销不删除已导入的事件

---

## 14. 清理

```bash
docker rm -f sa-live-pg
# 三个终端 Ctrl-C；如果跑过轮询，也 Ctrl-C
```

---

## 常见问题对照

| 现象 | 先查 |
|---|---|
| 消息一直 `received` | Worker 是否在跑（第 3 步） |
| `analysis_failed` | Worker 日志；模型名/地址是否可用 |
| Telegram 403 | `TELEGRAM_SECRET_TOKEN` 两边是否一致 |
| 回复一直等不到 | Worker + Relay 是否都在；看任务状态 |
| 蒸馏 `building` 不结束 | 蒸馏要跑 4–5 次模型调用，12B 本地模型约 5–10 分钟 |
| 用量为 0 | 记账只统计成功的模型调用；确认 Worker 与 API 是同一数据库 |
