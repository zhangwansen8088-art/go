# V1 验收记录（设计文档 §11）

日期：2026-11-23
分支：`feat/v1-implementation`
测试文件：`backend/tests/e2e/test_full_chain.py`

## 环境与做法

| 项 | 实际使用 |
|---|---|
| 数据库 | 真实 PostgreSQL 16（`postgres:16-alpine` testcontainer，`TESTCONTAINERS_RYUK_DISABLED=true`；未使用 `docker compose`，因为本机没有 `.env` 且 compose 要求 `POSTGRES_*` 必填） |
| 模型（确定性套件） | **进程内 HTTP 桩**，监听随机端口，提供 OpenAI 兼容 `POST /v1/chat/completions`。**没有** monkeypatch `model_gateway.generate`：真实网关、`max_tokens`、429 处理、用量记账全部照常运行 |
| 模型（真实运行） | 本机 Ollama `gemma4:12b-it-q4_K_M` @ `http://127.0.0.1:11434/v1`，见文末 |
| Worker | 真实 `worker.process_one`（与生产 worker 进程同一段代码） |
| 运行命令 | `cd backend && TESTCONTAINERS_RYUK_DISABLED=true uv run pytest tests/e2e -q` |

确定性套件结果：**20 passed, 1 failed, 1 skipped**（skipped = 真实模型用例，需 `REAL_MODEL=1` 单独运行）。

**没有任何一条验收只靠人工目测。** 19 条全部有自动化断言；第 4 步的真实模型运行是唯一非确定性检查，单列于文末。

### 对“真实时间/真实进程”类验收的处理

以下条目在设计里用“5 分钟后”“杀掉 Relay/Worker”描述。测试没有真的等待或真的杀进程，而是用与生产完全相同的数据库状态表达同一件事，并在此逐条注明：

- **#2**：导入时没有 Relay 在跑（模拟“Relay 已杀”），断言 task 与 outbox 同事务存在且 `sent_at IS NULL`；然后**真实调用** `relay.run_once` 发布，再真实 `worker.process_one` 处理。
- **#5**：真实 `claim.claim_next` 把任务置为 `processing`（模拟 worker 已领走），然后把 `lease_until` 改成过去（模拟 5 分钟租约到期），再**真实调用** `reaper.reap_expired`。
- **#6**：让桩**真正延迟响应**（1 秒）并把网关读超时设为 0.25 秒，产生真实的 `httpx.ReadTimeout` → `GatewayError`，每轮前把租约置为过期，真实跑 `worker.process_one` 三次。断言 `task.error` 里确实是超时。

## 19 条验收逐条结果

| # | 验收项 | 覆盖测试 | 结果 |
|---|---|---|---|
| 1 | 同一条消息重复导入不产生重复事件 | `test_criterion_01_reimport_does_not_duplicate_events` | ✅ pass |
| 2 | 任务创建与投递原子；Relay 重启后任务仍被处理 | `test_criterion_02_task_and_outbox_commit_atomically_then_relay_delivers` | ✅ pass |
| 3 | 重复投递不产生重复结果 | `test_criterion_03_duplicate_delivery_yields_one_analysis` | ✅ pass |
| 4 | 用户重新生成会创建新候选（候选组数为 2） | `test_criterion_04_two_generations_create_two_candidate_groups` | ✅ pass |
| 5 | Worker 崩溃后任务被回收（回到 `retrying`） | `test_criterion_05_expired_lease_returns_task_to_retrying` | ✅ pass |
| 6 | 任务超过重试上限进 `failed` | `test_criterion_06_persistent_model_failure_ends_failed` | ✅ pass |
| 7 | 分析失败不阻塞事件列表（`analysis_failed` 仍可见） | `test_criterion_07_analysis_failed_event_stays_visible` | ✅ pass |
| 8 | 反馈不自动写长期记忆（proposals +1，memories 不变） | `test_criterion_08_feedback_proposes_but_never_writes_a_memory` | ✅ pass |
| 9 | 撤销来源授权后停止新任务（导入返回 403） | `test_criterion_09_revoked_source_returns_403` | ✅ pass |
| 10 | 回复能追溯到实际使用的记忆；未使用时为空数组 | `test_criterion_10a_generation_uses_an_approved_memory`、`test_criterion_10b_no_memory_means_empty_used_memory_ids` | ❌ **fail** |
| 11 | 模型密钥不出现在前端产物与日志 | `test_criterion_11_model_key_absent_from_frontend` | ✅ pass |
| 12 | 人格蒸馏产出可追溯的版本（`ready`、每条 claim 至少绑定一个 event） | `test_criterion_12_distillation_produces_ready_version_with_evidence` | ✅ pass |
| 13 | 材料未变时重复蒸馏不产生新版本 | `test_criterion_13_repeat_distill_keeps_one_version` | ✅ pass |
| 14 | 蒸馏失败不影响当前生效版本 | `test_criterion_14_failed_distillation_keeps_active_version` | ✅ pass |
| 15 | 生成候选时确实用了人格块（system prompt 中人格块长度 > 0） | `test_criterion_15_persona_block_changes_the_system_prompt` | ✅ pass |
| 16 | 没有生效版本也能生成候选（非空） | `test_criterion_16_generation_works_without_a_persona` | ✅ pass |
| 17 | 人格版本可回退（v2 → v1 后生成用 v1 内容） | `test_criterion_17_switching_persona_version_changes_generation` | ✅ pass |
| 18 | 供应商 429 不会把任务打成失败，且不增加 attempts | `test_criterion_18_rate_limit_then_success` | ✅ pass |
| 19 | 用量可查（10 条事件全部分析后 → 10 次调用与对应 token） | `test_criterion_19_usage_reports_ten_analysis_calls` | ✅ pass |

**合计：18 pass / 1 fail（共 19 条）。**

关于第 16 条的口径：`POST /api/events/{id}/replies` 按异步契约返回 `202 {request_id}`（与蒸馏接口一致，设计 §8 只写了“返回 {request_id}”，未规定同步 200）。验收原文的“返回 200 且候选非空”按用户可见结果断言在**读取端点**上：worker 处理后 `GET /api/events/{id}/replies` 返回 200 且候选非空；POST 的状态码同时接受 200/202。测试内已注明这一点。

另有一条贯穿全链的用例
`test_full_chain_create_import_analyse_generate_feedback_proposal_review_distill_activate`，
按创建用户 → 创建来源 → 导入 → 分析 → 生成 → 反馈 → 提案 → 审核批准 → 蒸馏 → 生效的顺序跑完整条链，已通过。

## 失败项详情：第 10 条

**验收原文**：先批准一条记忆，再生成候选，`used_memory_ids` 必须包含它；未使用记忆时该字段为空数组。

**实测**：

- `test_criterion_10b_no_memory_means_empty_used_memory_ids`（未使用记忆 → 空数组）**通过**。
- `test_criterion_10a_generation_uses_an_approved_memory`（先批准一条记忆 → 生成候选 → `used_memory_ids` 含该记忆）**失败**：
  `AssertionError: approved memory 1 missing from used_memory_ids`。

**原因（读代码确认，非测试问题）**：

- `app/super_agent/workflows/generate_reply.py:425` 的 `_insert_candidate` 无条件写入 `used_memory_ids=[]`；
- 生成 prompt 只拼 `interaction` / `personality` 两维人格块，**从不读取 `memories` 表**，也没有设计 §9.1 里“（可选）相关记忆”的区块；
- `app/models/reply_candidate.py` 的注释仍写着“V1 stores no memories yet”，但 V1 实际已能批准并落库 `memories`（`/api/memories/proposals/{id}/review`）。

结论：第 10 条不是“验证方式不同”，而是**功能缺失**——已批准的长期记忆既没有进入生成 prompt，也没有记入候选的 `used_memory_ids`。测试按要求断言设计原文，未做弱化。

## 其他发现（不属于 19 条，但影响“全部为真”）

1. **`MEM_LLM_TIMEOUT` 未实现。** 任务说明要求真实运行使用 `MEM_LLM_TIMEOUT=900`；全仓库（`app/`）没有任何地方读取该变量。`app/model_gateway.py` 只用构造参数 `timeout`（默认 120 秒）。后果：任何单次模型调用超过 120 秒即失败。真实模型预热探测中，单次蒸馏调用实测最长约 95 秒，已贴近默认上限；设了 `MEM_LLM_TIMEOUT` 也不会生效。真实运行因此通过网关公开的构造参数 `timeout=900` 显式设置超时（`Gateway(...)`），其余生产规则不变。
2. **设计 §8 的 `DELETE /api/events/{id}` 未实现。** 路由表中没有该端点，也没有来源撤销端点（第 9 条因此通过直接改 `data_sources.revoked_at` 完成）。19 条验收未直接要求这两个路由，但 §8 的接口清单与实现不一致。
3. **第 10 条的模型注释与现状不符。** 见上。

## 第 4 步：真实模型运行

**环境**：本机 Ollama `gemma4:12b-it-q4_K_M`，OpenAI 兼容端点 `http://127.0.0.1:11434/v1`；未使用云端 API。

**命令**：

```bash
REAL_MODEL=1 MEM_LLM_MAX_TOKENS=8192 MEM_LLM_TIMEOUT=900 \
  TESTCONTAINERS_RYUK_DISABLED=true \
  uv run pytest tests/e2e/test_full_chain.py::test_real_model_analysis_generation_and_distillation -q -s
```

**结果：`1 passed in 437.62s (0:07:17)`**。走的是生产 `Gateway` + 三个真实 workflow，不是桩。

| 阶段 | 真实产出 | 可用性判断 |
|---|---|---|
| 分析 | summary=`询问明天下午三点能否见面。`，intent=`预约见面` | ✅ 正确、可直接用 |
| 生成 | 4 条候选（另用同一 prompt 单跑一次抽查原文：`可以的，明天下午三点见。` / `明天三点不太方便，换个时间可以吗？` / `可以，具体在哪里见面？`） | ✅ 切题、口吻自然，含一条合理改约，无明显编造 |
| 蒸馏 | `version=1 status=ready`，9 条 claim（procedure/interaction/memory/personality 均有） | ✅ 可用；quote 全部通过逐字校验。质量观察：部分 interaction/personality 结论是概括性复述（如“说话人说话非常直接，不喜欢绕弯子。”），evidence_level 标为 impression 属正确降级；procedure 里混入了一条价值判断（“这个账要会算”），属分类弱点而非错误 |

**注意**：`MEM_LLM_TIMEOUT=900` 没有生效（代码不读取该变量）；测试改用 `Gateway(..., timeout=900)` 显式传入。若按默认 120 秒，本次蒸馏中 95 秒级的单次调用已接近上限，存在真实超时风险。

## 复现命令

```bash
cd backend
TESTCONTAINERS_RYUK_DISABLED=true uv run pytest tests/e2e -q

# 真实模型（需要本机 Ollama 已拉起 gemma4:12b-it-q4_K_M）
REAL_MODEL=1 MEM_LLM_MAX_TOKENS=8192 MEM_LLM_TIMEOUT=900 \
  TESTCONTAINERS_RYUK_DISABLED=true \
  uv run pytest tests/e2e/test_full_chain.py::test_real_model_analysis_generation_and_distillation -q -s
```
