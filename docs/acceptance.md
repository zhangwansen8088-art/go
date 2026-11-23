# V1 验收记录（设计文档 §11）

日期：2026-11-23
分支：`feat/v1-implementation`（HEAD = `178c0a9`）
测试文件：`backend/tests/e2e/test_full_chain.py`

> 本文是**独立复跑**的结果。执行者没有参与此前的实现，按 §11 原文逐条核对“测试是否真的测了那句话”。
> 与旧版记录相比，唯一结论变化：**#10 已修好并通过**；新发现 **#11 的“日志”一半是空断言（vacuous）**，按“测试必须真的测到”的口径记为失败。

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
| 11 | 模型密钥不出现在前端产物与日志 | `test_criterion_11_model_key_absent_from_frontend` | ❌ **fail（日志一半空断言）** |
| 12 | 人格蒸馏产出可追溯的版本（`ready`，每条 claim 绑定≥1 event） | `test_criterion_12_distillation_produces_ready_version_with_evidence` | ✅ pass |
| 13 | 材料未变时重复蒸馏不产生新版本 | `test_criterion_13_repeat_distill_keeps_one_version` | ✅ pass |
| 14 | 蒸馏失败不影响当前生效版本 | `test_criterion_14_failed_distillation_keeps_active_version` | ✅ pass |
| 15 | 生成候选时确实用了人格块（system prompt 中人格块长度 > 0） | `test_criterion_15_persona_block_changes_the_system_prompt` | ✅ pass |
| 16 | 没有生效版本也能生成候选（非空） | `test_criterion_16_generation_works_without_a_persona` | ✅ pass（状态码口径见下） |
| 17 | 人格版本可回退（v2 → v1 后生成用 v1 内容） | `test_criterion_17_switching_persona_version_changes_generation` | ✅ pass |
| 18 | 供应商 429 不会把任务打成失败，且不增加 attempts | `test_criterion_18_rate_limit_then_success` | ✅ pass |
| 19 | 用量可查（10 条事件全分析 → 10 次调用与对应 token） | `test_criterion_19_usage_reports_ten_analysis_calls` | ✅ pass |

**合计：18 pass / 1 fail（共 19 条）。失败项：#11。**

---

## #10 复跑证据（已修好，且是为正确的原因通过）

四个提交里 `c4f4995 feat: render approved memories into the reply prompt` 是真正的实现改动（`generate_reply.py` +149 行、`reply_candidate.py` 注释），不是改测试。验收文件在 `914e441..HEAD` 之间**只改了 docstring**，断言一行没动——原来失败的 `memory_id in row.used_memory_ids` 断言原样保留，现在通过。

我没有只信 `10a` 的 `used_memory_ids` 断言（它本身只查 id，不查 prompt 里到底有没有文字）。我另写了一个临时探针（跑完即删，验收文件 md5 复原为 `182e9a01fe4118cbbb617da7bcbad1e7`）验证了 §11.10 和 §9.1 的**字面要求同时成立**：

- 批准一条短记忆 `用户习惯用简短的句子确认约见时间。` + 一条超预算的巨型记忆；
- 生成后抓取真实发往桩的 `reply` 请求，`system` prompt 里**确实包含短记忆的原文**；
- 该候选的 `used_memory_ids == [短记忆id]`（**恰好**等于实际发送的 id，不多不少）；
- 超预算那条**整条被跳过**（`XXXXXXXXXX` 不在 prompt，id 也不在 `used_memory_ids`）——符合“按记忆边界截断、只记录实际发送的 id”。

`10b`（无记忆 → 空数组）单独看是弱断言（去掉功能恒过），但 #10 的正向关键断言由 `10a` + 上述探针真正覆盖，所以 #10 记 pass。

## #11 失败详情（本次新发现）

**验收原文**：模型密钥不出现在**前端产物与日志**。

**测试实际断言**：
1. 前端：遍历 `frontend/` 下所有非二进制文件，断言 `sk-e2e-SECRET-...` 不出现——**这一半是真的**。前端是纯静态 `index.html/app.js/style.css`，无构建步骤、不读环境变量，扫描即覆盖“前端产物”。
2. 日志：`caplog.at_level(DEBUG)` 捕获日志记录，断言密钥不出现——**这一半是空断言**。

**为什么是空的（实测）**：`alembic/env.py` 调 `fileConfig()`，而 `alembic.ini` 未设 `disable_existing_loggers`，默认 `True`；`client` fixture 先跑 `alembic_runner.upgrade("head")`，把**导入期就创建好的应用 logger 全部禁用**。实测探针（跑完即删）得到：

```
app.model_gateway logger: disabled=True  effective_level=WARNING
caplog 只捕获到「经 root logger」发出的记录，warn 到 app.model_gateway 的记录一条没进 caplog
```

也就是说：**如果模型网关或某个 workflow 用 `logging.getLogger(__name__)` 把密钥写进日志，caplog 抓不到，本测试照样通过。** 这正是“删掉功能也照样通过”的情形。密钥唯一所在模块 `app/model_gateway.py` 的 logger 恰恰是被禁用的那个。

**本仓库自己的反思日志已两次记录此坑**（`reflection_logs.json`：`2026-11-23T00:00:00Z` 与 `2026-11-23T01:28:30Z`，“alembic 的 fileConfig(disable_existing_loggers=True) …… caplog 捕获为空”）。本条测试仍未绕开它。

**人工补充核对（说明事实、但不改判定）**：`grep` 全 `app/` 的所有 `logger.*` 调用，没有任何一处把 `api_key` / `Authorization` / `headers` / settings 插进日志；密钥只在发往模型的 `Authorization: Bearer` 头里。所以“密钥当前确实没进日志”这个事实成立，但**这一事实是人工看代码得出的，测试本身证明不了**。按“测试必须真的测到那句话”的口径，#11 记 fail；若要修，应像反思日志建议的那样在 `app.model_gateway` logger 上直挂 Handler（并 monkeypatch 恢复 `disabled`），而不是用 caplog。

## #16 口径说明（记 pass，但字面有出入）

§11 原文“点生成，返回 200 且候选非空”。实现里 `POST /api/events/{id}/replies` 是**异步**契约，返回 `202 {request_id}`（设计 §8 第 525 行也只写“返回 `{request_id}`”，未规定同步 200——**同一份设计文档自相矛盾**）。测试对 POST 接受 `200/202`，并在 worker 处理后断言 `GET .../replies` 返回 200 且候选非空。

按“用户可见结果”看，#16 的实质（无生效版本也能生成非空候选）被真实测到，记 pass。但**若严格按“POST 返回 200”逐字读，实现返回的是 202**——这是文档措辞问题，非功能缺失，特此单列。

## 其它不属于 19 条、但影响“全部为真”的发现

1. **#10 的修复是真实的**，`used_memory_ids` 现在是真实审计（只记实际发送的 id），不是恒 `[]`。（对应提交 `c4f4995`）
2. **`MEM_LLM_TIMEOUT` 现已实现**（提交 `1b88d95`）：`app/model_gateway.py` 新增 `TIMEOUT_ENV = "MEM_LLM_TIMEOUT"` 与 `_resolve_timeout()`（显式参数 → 环境变量 → 默认 120s）。旧版记录里“未实现”的问题已消失。
3. **`DELETE /api/events/{id}` 现已实现**（提交 `4b71ba5`，`app/api/events.py:330` 软删除，返回 204）。旧版记录里 §8 接口缺失的问题已消失。
4. **#9 仍靠直接改 `data_sources.revoked_at` 模拟撤销**（无撤销来源的 HTTP 端点）。这不影响 #9 的验收语义（撤销后导入返回 403 的确测到了），但 §8 若要“撤销来源”的 API，仍缺。

## 第 5 步：真实模型运行（本地 Ollama）

**环境**：本机 Ollama 已在线（`/api/tags` 与 `/v1/models` 均 HTTP 200，`gemma4:12b-it-q4_K_M` 在列），OpenAI 兼容端点 `http://127.0.0.1:11434/v1`；未用云端。

**命令**：

```bash
cd backend
REAL_MODEL=1 MEM_LLM_MAX_TOKENS=8192 MEM_LLM_TIMEOUT=900 \
  TESTCONTAINERS_RYUK_DISABLED=true \
  .venv/bin/python -m pytest tests/e2e/test_full_chain.py::test_real_model_analysis_generation_and_distillation -q -s
```

**结果：`1 passed in 318.30s (0:05:18)`**，走生产 `Gateway` + 三个真实 workflow（分析 / 生成 / 蒸馏），不是桩。

| 阶段 | 真实产出 | 判断 |
|---|---|---|
| 分析 | summary=`询问明天下午三点是否可以见面。` intent=`预约见面` | ✅ 正确、可用 |
| 生成 | `['可以的，明天下午三点见。', '明天下午三点不太方便，换个时间可以吗？', '好的，具体在哪里见面？']` | ✅ 切题、口吻自然，含一条合理改约，无编造 |
| 蒸馏 | `version=1 status=ready`，8 条 claim（procedure / interaction×3 / memory×2 / personality×2） | ✅ 可用；claim 均来自真实材料 |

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
