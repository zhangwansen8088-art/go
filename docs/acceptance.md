# V1 验收记录（设计文档 §11）

日期：2026-11-23
分支：`feat/v1-implementation`（HEAD = `178c0a9`）
测试文件：`backend/tests/e2e/test_full_chain.py`

> 本文是**独立复跑**的结果。执行者没有参与此前的实现，按 §11 原文逐条核对“测试是否真的测了那句话”。
> 后续修正：**#11 的空断言已修好**——把 `caplog`（被 `alembic` 的 `fileConfig(disable_existing_loggers=True)` 架空）换成直挂 `app.model_gateway` logger 的收集 Handler，并临时注入假密钥确认该断言会失败后再移除；修好后 19 条全部通过。详见 `.superpowers/sdd/2026-11-23-super-agent-v1/criterion-11-report.md`。

## 环境与做法

| 项 | 实际使用 |
|---|---|
| 数据库 | 真实 PostgreSQL 16（`postgres:16-alpine` testcontainer，`TESTCONTAINERS_RYUK_DISABLED=true`）。每个用例前 `DROP SCHEMA public CASCADE; CREATE SCHEMA public` 再跑 Alembic head，所以绝对计数断言有效。**没有** skipped；DB 用例真的跑了 |
| 模型（确定性套件） | **进程内 HTTP 桩**，OpenAI 兼容 `/v1/chat/completions`。没有 monkeypatch `model_gateway.generate`：真实网关、`max_tokens`、429、用量记账照常运行 |
| 模型（真实运行） | 本机 Ollama `gemma4:12b-it-q4_K_M` @ `http://127.0.0.1:11434/v1`（见文末） |
| Worker / Relay | 真实 `worker.process_one`、真实 `relay.run_once`、真实 `claim.claim_next`、真实 `reaper.reap_expired` |
| 运行命令 | `cd backend && TESTCONTAINERS_RYUK_DISABLED=true .venv/bin/python -m pytest tests/e2e -q` |

确定性套件结果：**21 passed, 1 skipped**（skipped = 真实模型用例，需 `REAL_MODEL=1` 单独跑）。
21 条 = 19 条验收（#10 拆 10a/10b）+ 1 条贯穿全链用例，全部 pass。

关于“真实时间/真实进程”类条目的处理（沿用并已核对）：见 §11 用“5 分钟后”“杀掉 Relay/Worker”描述的条目，测试没有真的 sleep 或真的杀进程，而是用与生产相同的数据库状态表达同一件事（#2 无 Relay 导入后真实 `relay.run_once`；#5 真实 `claim_next` 后把租约置为过去再真实 `reap_expired`；#6 桩真实延迟 1s + 网关读超时 0.25s 产生真实 `httpx.ReadTimeout`）。

## 19 条验收逐条结果

| # | 验收项（§11 原文要点） | 覆盖测试 | 结果 |
|---|---|---|---|
| 1 | 同一条消息重复导入不产生重复事件 | `test_criterion_01_reimport_does_not_duplicate_events` | ✅ pass |
| 2 | 任务创建与投递原子；Relay 重启后任务仍被处理 | `test_criterion_02_task_and_outbox_commit_atomically_then_relay_delivers` | ✅ pass |
| 3 | 重复投递不产生重复结果（analysis 只有一条） | `test_criterion_03_duplicate_delivery_yields_one_analysis` | ✅ pass |
| 4 | 用户重新生成会创建新候选（候选组数为 2） | `test_criterion_04_two_generations_create_two_candidate_groups` | ✅ pass |
| 5 | Worker 崩溃后任务被回收（回到 `retrying`） | `test_criterion_05_expired_lease_returns_task_to_retrying` | ✅ pass |
| 6 | 任务超过重试上限进 `failed`（3 次） | `test_criterion_06_persistent_model_failure_ends_failed` | ✅ pass |
| 7 | 分析失败不阻塞事件列表（`analysis_failed` 仍可见） | `test_criterion_07_analysis_failed_event_stays_visible` | ✅ pass |
| 8 | 反馈不自动写长期记忆（proposals +1，memories 不变） | `test_criterion_08_feedback_proposes_but_never_writes_a_memory` | ✅ pass |
| 9 | 撤销来源授权后停止新任务（导入返回 403） | `test_criterion_09_revoked_source_returns_403` | ✅ pass |
| 10 | 回复能追溯到实际使用的记忆；未使用时为空数组 | `test_criterion_10a_generation_uses_an_approved_memory`、`test_criterion_10b_no_memory_means_empty_used_memory_ids`（+ 本次独立探针，见下） | ✅ **pass（已修好）** |
| 11 | 模型密钥不出现在前端产物与日志 | `test_criterion_11_model_key_absent_from_frontend` | ✅ **pass（空断言已修好，并已验证会红）** |
| 12 | 人格蒸馏产出可追溯的版本（`ready`，每条 claim 绑定≥1 event） | `test_criterion_12_distillation_produces_ready_version_with_evidence` | ✅ pass |
| 13 | 材料未变时重复蒸馏不产生新版本 | `test_criterion_13_repeat_distill_keeps_one_version` | ✅ pass |
| 14 | 蒸馏失败不影响当前生效版本 | `test_criterion_14_failed_distillation_keeps_active_version` | ✅ pass |
| 15 | 生成候选时确实用了人格块（system prompt 中人格块长度 > 0） | `test_criterion_15_persona_block_changes_the_system_prompt` | ✅ pass |
| 16 | 没有生效版本也能生成候选（生成请求返回 202 且候选非空） | `test_criterion_16_generation_works_without_a_persona` | ✅ pass（异步契约：POST 返回 202，见下） |
| 17 | 人格版本可回退（v2 → v1 后生成用 v1 内容） | `test_criterion_17_switching_persona_version_changes_generation` | ✅ pass |
| 18 | 供应商 429 不会把任务打成失败，且不增加 attempts | `test_criterion_18_rate_limit_then_success` | ✅ pass |
| 19 | 用量可查（10 条事件全分析 → 10 次调用与对应 token） | `test_criterion_19_usage_reports_ten_analysis_calls` | ✅ pass |

**合计：19 pass / 0 fail（共 19 条）。**

---

## #10 复跑证据（已修好，且是为正确的原因通过）

四个提交里 `c4f4995 feat: render approved memories into the reply prompt` 是真正的实现改动（`generate_reply.py` +149 行、`reply_candidate.py` 注释），不是改测试。验收文件在 `914e441..HEAD` 之间**只改了 docstring**，断言一行没动——原来失败的 `memory_id in row.used_memory_ids` 断言原样保留，现在通过。

我没有只信 `10a` 的 `used_memory_ids` 断言（它本身只查 id，不查 prompt 里到底有没有文字）。我另写了一个临时探针（跑完即删，验收文件 md5 复原为 `182e9a01fe4118cbbb617da7bcbad1e7`）验证了 §11.10 和 §9.1 的**字面要求同时成立**：

- 批准一条短记忆 `用户习惯用简短的句子确认约见时间。` + 一条超预算的巨型记忆；
- 生成后抓取真实发往桩的 `reply` 请求，`system` prompt 里**确实包含短记忆的原文**；
- 该候选的 `used_memory_ids == [短记忆id]`（**恰好**等于实际发送的 id，不多不少）；
- 超预算那条**整条被跳过**（`XXXXXXXXXX` 不在 prompt，id 也不在 `used_memory_ids`）——符合“按记忆边界截断、只记录实际发送的 id”。

`10b`（无记忆 → 空数组）单独看是弱断言（去掉功能恒过），但 #10 的正向关键断言由 `10a` + 上述探针真正覆盖，所以 #10 记 pass。

## #11 修复记录（空断言已修好并验证过会红）

**验收原文**：模型密钥不出现在**前端产物与日志**。

**原问题**：日志那一半是空断言。`alembic/env.py` 调 `fileConfig()`，`alembic.ini` 未设 `disable_existing_loggers`，默认 `True`，因此 `client` fixture 先跑 `alembic_runner.upgrade()` 时把导入期创建的 `app.model_gateway` logger 禁用了；`caplog` 走 root logger，看不到该模块的记录，无论它记什么日志断言都通过。密钥唯一所在的模块正好就是被禁用的那个。

**修法**：测试里把 `app.model_gateway` logger 临时 `disabled = False`、降低 level，并直挂一个收集 `logging.LogRecord` 的 `logging.Handler`（`finally` 中移除并恢复原 `disabled`/`level`）。收集后再断言记录文本不含密钥；并先断言“确实收到了记录”，避免收集为空时又变成空断言。前端那一半未改。

**已验证该断言会红**：临时在 `Gateway.generate` 里加一行 `logger.info("TEMPORARY PROBE key=%s", self.api_key)`，重跑 #11 得到 `AssertionError: assert 'sk-e2e-SECRET-6f1c9d2a' not in 'TEMPORARY PROBE key=sk-e2e-SECRET-6f1c9d2a ...'`，随后删除该临时行并复核 `grep` 无残留，重跑 #11 通过。

**当前代码事实**：`grep` 全 `app/` 的 `logger.*`，没有任何一处把 `api_key` / `Authorization` / `headers` / settings 写进日志；密钥只在发往模型的 `Authorization: Bearer` 头里。现在这一点由会红的测试真正保护。

## #16 口径说明（已与文档对齐）

`POST /api/events/{id}/replies` 是**异步**契约：返回 `202 {request_id}`，由 worker 异步生成（设计 §8 第 525 行只写“返回 `{request_id}`”，未规定同步 200）。因此 §11 的措辞已修正为“返回 202（含 `request_id`）且候选非空”，本条测试对 POST 断言 202 与 `request_id`，并在 worker 处理后断言 `GET .../replies` 返回 200 且候选非空。#16 的实质（无生效版本也能生成非空候选）被真实测到，记 pass。

## 其它不属于 19 条、但影响“全部为真”的发现

1. **#10 的修复是真实的**，`used_memory_ids` 现在是真实审计（只记实际发送的 id），不是恒 `[]`。（对应提交 `c4f4995`）
2. **`MEM_LLM_TIMEOUT` 现已实现**（提交 `1b88d95`）：`app/model_gateway.py` 新增 `TIMEOUT_ENV = "MEM_LLM_TIMEOUT"` 与 `_resolve_timeout()`（显式参数 → 环境变量 → 默认 120s）。旧版记录里“未实现”的问题已消失。
3. **`DELETE /api/events/{id}` 现已实现**（提交 `4b71ba5`，`app/api/events.py:330` 软删除，返回 204）。旧版记录里 §8 接口缺失的问题已消失。
4. **#9 靠直接写 `data_sources.revoked_at` 模拟撤销，不是调 API**：V1 没有“撤销来源”的 HTTP 路由，测试因此直接改数据库列来表达撤销，随后断言导入返回 403。读者不应把这一步误认为已验证某个撤销接口——被真正测到的是“撤销后导入返回 403”，撤销动作本身不是 API 测出来的。

## 第 5 步：真实模型运行（本地 Ollama）

**环境**：本机 Ollama 已在线（`/api/tags` 与 `/v1/models` 均 HTTP 200，`gemma4:12b-it-q4_K_M` 在列），OpenAI 兼容端点 `http://127.0.0.1:11434/v1`；未用云端。

**命令**：

```bash
cd backend
REAL_MODEL=1 MEM_LLM_MAX_TOKENS=8192 MEM_LLM_TIMEOUT=900 \
  TESTCONTAINERS_RYUK_DISABLED=true \
  .venv/bin/python -m pytest tests/e2e/test_full_chain.py::test_real_model_analysis_generation_and_distillation -q -s
```

**结果：`1 passed in 487.65s (0:08:07)`**（2026-11-23，mem-persona-v2 下复跑，见本节末尾对比），走生产 `Gateway` + 三个真实 workflow（分析 / 生成 / 蒸馏），不是桩。

| 阶段 | 真实产出 | 判断 |
|---|---|---|
| 分析 | summary=`张三在询问明天下午三点是否可以见面。` intent=`Meeting request` | ✅ 正确、可用 |
| 生成 | `['好的，明天下午三点没问题。', '明天下午三点我不太方便，能换个时间吗？', '可以的，我们要约在哪里见面？']` | ✅ 切题、口吻自然，含一条合理改约，无编造 |
| 蒸馏 | `version=1 status=ready`，6 条 claim（personality×1 / procedure×1 / interaction×2 / memory×2） | ✅ 可用；personality 是概括判断（「追求严谨准确，反感模糊不清的处理方式」），不是原句 |

**跨维度归属改动的效果**（mem-persona-v2，同一材料、同一本地模型）：

| | v1（维度内去重） | v2（跨维度归属） |
|---|---|---|
| claim 总数 | 10 | 6 |
| 「这个账要会算，别糊里糊涂。」 | 同时出现于 procedure / memory / personality | 只在 procedure |
| personality | 原句照搬（「周末我喜欢去爬山」「这个账要会算」） | 概括判断，无原句 |
| memory | 4 条，含已属 procedure 的句子 | 2 条事实（张三约明天三点见面 / 周末早上爬山） |

**注意**：该真实模型用例内部通过 `Gateway(..., timeout=900)` 显式设超时（不依赖调用方环境）；`MEM_LLM_TIMEOUT` 现在也确实能读到了（改动 2）。

## 复现命令

```bash
cd backend
# 确定性 19 条 + 全链
TESTCONTAINERS_RYUK_DISABLED=true .venv/bin/python -m pytest tests/e2e -q

# 真实模型（需本机 Ollama 已拉起 gemma4:12b-it-q4_K_M）
REAL_MODEL=1 MEM_LLM_MAX_TOKENS=8192 MEM_LLM_TIMEOUT=900 \
  TESTCONTAINERS_RYUK_DISABLED=true \
  .venv/bin/python -m pytest tests/e2e/test_full_chain.py::test_real_model_analysis_generation_and_distillation -q -s
```
