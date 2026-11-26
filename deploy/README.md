# super-agent 部署（119.28.202.231）

上线日期：2026-11-24　域名：https://zhangwansen.vip（应用内登录）

## 布局

```
/opt/super-agent/            代码 + .env(600) + docker-compose.deploy.yml
/opt/记忆与人格蒸馏/           pyproject 里的 ../../ 路径依赖，必须平级
```

## 服务

`docker compose -f docker-compose.deploy.yml`（**不用**默认 compose：它含 Caddy，会和宿主 nginx 抢 80/443）

| 容器 | 说明 | 内存上限 |
|---|---|---|
| postgres | 数据卷 `super-agent_pgdata` | 512m |
| redis | AOF，noeviction | 192m |
| api | 仅绑 `127.0.0.1:8000`，启动时跑 alembic | 512m |
| worker | 任务执行 | 768m |
| relay | outbox + 租约回收 | 256m |
| ocr | Tesseract + 中文模型，`http://ocr:8790` | 384m |
| asr | faster-whisper small int8，`http://asr:8791` | 1400m |
| minio | S3 兼容对象存储，媒体原件；控制台绑 127.0.0.1:9001 | 384m |

ocr/asr 是**媒体边车**：不发布端口，只被 api 通过服务名访问。镜像里自带
引擎与模型（ASR 在构建时下载权重），宿主机不需要装任何包；删掉这两个服务即可
完全回退。任一不可用时，对应类型的消息被跳过，webhook 仍回 200。

nginx 站点 `/etc/nginx/sites-available/super-agent` → 反代 8000；
`/api/gateways/*` 免登录（网关自带签名/密钥校验）；其余 `/api/*` 要登录会话，
`/api/auth/login` 与 `/api/auth/logout` 除外。静态页面本身公开，数据全在 API 后面。

## 常用命令

```bash
cd /opt/super-agent
sudo docker compose -f docker-compose.deploy.yml ps
sudo docker compose -f docker-compose.deploy.yml logs -f api worker
sudo docker compose -f docker-compose.deploy.yml up -d --build   # 更新代码后
```

更新流程：本机改代码并推 → `rsync` 到 `/opt/` → `up -d --build`。

## 冒烟（期望值）

```bash
curl https://zhangwansen.vip/health                  # 200
curl https://zhangwansen.vip/api/auth/me             # 401（未登录）
curl https://zhangwansen.vip/                       # 200（登录页）
curl https://max-kefu.com/                           # 200（客服回归）
```

## 回退

1. 停栈：`sudo docker compose -f docker-compose.deploy.yml down`（数据卷保留）
2. 撤站点：`sudo rm /etc/nginx/sites-enabled/super-agent && sudo systemctl reload nginx`
3. 客服 nginx 配置有备份：`/etc/nginx/sites-available/kefu.bak-<时间戳>`
4. 彻底清除：`down -v` 删数据卷（会丢所有聊天记录与人格版本）

## 巡检与告警

`/home/ubuntu/super-agent-monitor.sh` 每 5 分钟检查四项，出问题用 Telegram 通知：

| 检查 | 判定 |
|---|---|
| API 存活 | `http://127.0.0.1:8000/health` 5 秒内 200 |
| 容器状态 | `docker compose ps` 全部 running |
| 备份新鲜度 | 最新 dump 不超过 90 分钟 |
| 异地新鲜度 | bak 上最新 dump 不超过 180 分钟（rsync 失败时本地仍新，只有这里能发现） |
| 任务失败率 | 最近一小时失败任务 < 3 |

同样的故障只通知一次，恢复后再发一条「已恢复」。手工跑一次：`/home/ubuntu/super-agent-monitor.sh`；
日志 `/home/ubuntu/super-agent-monitor.log`，状态文件 `/home/ubuntu/super-agent-monitor.state`。

**安装注意**：`rsync` 覆盖脚本后会丢执行位，装完必须 `chmod +x`，否则 cron 报 Permission denied。

## 恢复演练

`/home/ubuntu/super-agent-restore-drill.sh` 每月 1 日跑一次（cron `17 4 1 * *`）：
取最新 dump → 在同一个 postgres 容器里建临时库 `drill_<时间戳>` → 还原 →
校验 `users` 行数 ≥1 且 `alembic_version` 存在 → 删除临时库。

生产库只读不碰；通过或失败都会发 Telegram，日志
`/home/ubuntu/super-agent-restore-drill.log`。手工跑一次：`/home/ubuntu/super-agent-restore-drill.sh`。
与备份脚本一样，rsync 后要 `chmod +x`。

## 注意

- Docker 原先 `disabled`，本次已 `enable --now`（开机自启）
- 证书由 certbot 管理，续期自动（`systemctl list-timers | grep certbot`）
- 模型走云端 `deepseek-flash`，`MEM_LLM_REASONING_EFFORT=low`（思考模型不吃光输出预算）
- 登录在应用内：`/api/*` 需会话 Cookie；账号在控制台「账号」页创建，
  首个密码用服务器上的 `python -m app.set_password <email>` 写入
- `.env` 必须设 `AUTH_SECRET`（随机 32+ 字符，用于签名会话 Cookie）；
  不设或留空时登录一律 503
- 改密码（含 `set_password` 重置）会把 `users.session_version` 加一，
  其它设备上的旧 Cookie 立即失效；改密码的这台会拿到新 Cookie 保持登录
- 登录失败限速在 API 进程内存里：同一 IP 15 分钟内错 5 次即 429（带
  `Retry-After`）。API 重启会清零；多副本部署时各副本各算各的
- 客户端 IP 取 nginx 设置的 `X-Real-IP`；不读 `X-Forwarded-For` 的首项，
  那是客户端自己填的
- 媒体原件（可选）：`.env` 设 `MEDIA_ACCESS_KEY`、`MEDIA_SECRET_KEY`（需 ≥8 位），
  可选 `MEDIA_BUCKET`（默认 super-agent-media）。api 启动时自动建桶；不设则图片/语音
  只保留 OCR/ASR 文本，原件读完即弃。数据卷 `super-agent_mediadata`，**备份需一并覆盖**
- 控制台「账号」页可把自己的数据导出为一个 JSON（`GET /api/export`，
  只含本账号的数据）
- 「账号」页可删除自己的账号（`DELETE /api/users/me`，要输当前密码）：
  连同消息、记忆、人格版本与相关任务一起删掉，无法恢复。**至少保留一个
  账号**，全部删光后只能进服务器用 SQL 重建
- 新消息提醒（可选）：`NOTIFY_ENABLED=true` + `NOTIFY_CHAT_ID=<Telegram chat>`，
  每条网关新消息发一条 Telegram（平台+发送人+预览）；`NOTIFY_QUIET_START/END`
  是本地时间的免打扰窗口（可跨零点，相等即关闭）。多账号部署必须设
  `NOTIFY_USER_ID`（同理摘要要设 `DIGEST_USER_ID`），否则所有账号的消息都会
  发进同一个 chat。改动后重建 `relay worker`
- 每日摘要（可选）：`.env` 里设 `DIGEST_ENABLED=true`、`DIGEST_CHAT_ID=<Telegram chat>`
  即开启，`DIGEST_HOUR=21`、`DIGEST_TIMEZONE=Asia/Shanghai` 控制时间；
  relay 每分钟查一次、按 `daily-digest:{user}:{日期}` 幂等只建一次任务，
  当天没有新消息就不发。改动后重建 `api relay worker`

- 每日记忆整理（可选）：`.env` 里设 `TIDY_ENABLED=true` 即开启，`TIDY_HOUR=23`
  （本地时间，跟 `DIGEST_TIMEZONE` 走，故意晚于摘要），`TIDY_USER_ID` 留空表示
  所有账号。relay 每分钟查一次、按 `daily-tidy:{user}:{日期}` 幂等只建一次任务；
  当天没有消息就不调模型。产物是**待审核候选**（`memory_proposals`），带
  `contact_id`（是谁的事）与 `conflict_memory_id`（与哪条已批准记忆可能冲突，
  只标记不覆盖）；批准时才写 `memories`，并把联系人一起带过去。改动后重建
  `relay worker`

- 自动回复（可选，高风险）：`AUTO_REPLY_ENABLED=true` 才启用，且**每个联系人**
  还要单独设级别（控制台「联系人」页「改自动回复」）：
  `0` 不自动 / `1` 只出草稿 / `2` 自动发送。默认全 0，等于没开。
  `AUTO_REPLY_HOURLY_CAP=5`（滚动一小时按 `outbound_messages` 里 sent 行计数）、
  `AUTO_REPLY_QUIET_START=22` / `AUTO_REPLY_QUIET_END=8`（本地时间，相等即关闭）。
  群聊永不自动回；静默时段、超出上限、或有待审核的冲突记忆时，一律降级为草稿，
  任务本身仍算成功。发送失败只记 `outbound_messages.status=failed`，**不重试**
  （重试等于给对方发第二条）。控制台手动发送也走同一张表，所以限额与审计覆盖两条路径

- 视频消息（可选）：`.env` 设 `VIDEO_BASE_URL=http://video:8792` 即开启。
  一条视频会被读成「6 张均匀抽帧的 OCR 文本 + 整条音轨的 ASR 文本」合成的一行，
  存进 `events.content`，后面的分析/记忆/回复照常消费。上限：**90 秒、25 MB**，
  超了只存原件不解析；同一时刻只处理一条（边车内有锁）。任一步失败都只写
  `[视频] （画面与音频都没能识读出内容）`，不影响入库。不设 `VIDEO_BASE_URL`
  时视频照常存档并写占位文本，**不解码**。改完重建 `api video`

## 备份覆盖范围（2026-11-26 更新）

每小时第 7 分跑 `super-agent-backup.sh`，现在覆盖两类源，**各自独立失败域**：

| 源 | 方式 | 本机 | 异地 |
|---|---|---|---|
| PostgreSQL | `pg_dump` gzip，保留 48 份 | `~/super-agent-backups/` | 同目录名，`--delete` 跟随轮转 |
| 媒体原件 | 卷 `super-agent_mediadata` 增量 `rsync` 快照 | `~/super-agent-media/` | 同目录名 |

媒体同步失败只记 `WARN`，不让数据库备份被判为失败；反之亦然。
媒体卷为空时不产生噪音，日志记 `0 files`。

**注意**：脚本必须由 cron 的 `ubuntu` 身份运行。用 `sudo` 手动跑会因 root 没有
对应的 `known_hosts` 而报 `Host key verification failed`——这不是脚本问题。

## 用量面板的预估金额

控制台「用量」页能显示预估花费，需要 `.env` 里两个单价：

```bash
MODEL_INPUT_PRICE_PER_M=0.30
MODEL_OUTPUT_PRICE_PER_M=1.20
MODEL_PRICE_CURRENCY=USD
```

价格只用于**显示估算**，不参与任何计费。DeepSeek 官方分高峰/空闲两档
（高峰为北京时间工作日 9–12、14–18），这里取高峰期价，避免低估。
改价格后重建 `api` 即可，不必动 `worker`/`relay`。

## 登录审计（2026-11-26 新增）

每次登录尝试都写一行 `login_attempts`：成功/失败、IP（nginx 的 `X-Real-IP`）、
User-Agent。**不存任何提交文本**——没有密码、没有哈希、没有请求体。

- 邮箱不存在时也记录，`user_id` 为空。这很重要：登录接口故意不告诉你账号是否存在，
  而运维需要分辨「输错密码」和「有人在撞库」。
- 控制台「账号」页可以看到自己最近 20 次登录。看到陌生地址就改密码 + 「登出其他设备」。
- `GET /api/auth/login-history?user_id=N` 需要登录，且只能查自己的；查别人的会被
  中间件以 403 拒绝。

**同期修复的安全问题**：鉴权中间件的公开路径原本用 `startswith` 匹配
`/api/auth/login`，导致 `/api/auth/login-history` 也被当成公开路由——未登录即可读取。
现已改为**精确路径集合**，只有网关（`/api/gateways/`）保留前缀匹配。
以后新增公开路由时务必确认没有更长路径共享同一前缀。

## 回复硬约束与登录告警（2026-11-26 新增）

**回复硬约束**：生成草稿时，提示词禁止报价格/折扣/退款/承诺/死线，并指示
「不能确认就表示去核实」。提示词只是请求，所以代码还会对模型输出做一次检查
（`filter_candidates`）：命中任何一条硬规则的草稿**不入库**，不会出现在可发送列表里。
如果全部候选都被拦，任务判为失败（而不是返回空列表），避免误以为模型没产出。

边界：这是**明确的**承诺（数字价格、折扣、退款、保证、固定日期），不是语气或暗示。
「你问的价格我核实一下」是问价格，放行；「给你打八折」是承诺，拦下。

**登录失败告警**：同一 IP 在 15 分钟内失败 5 次（限流阈值），发一条 Telegram，
按 IP 去重；登录成功后重置，下一次爆发会重新告警。需要 `NOTIFY_ENABLED=true`
和 `NOTIFY_CHAT_ID`。发送失败不会影响登录流程本身。

## 渠道接入（2026-11-26 新增）

每个账号可以在控制台「接入」页保存自己的 Telegram / WhatsApp / Messenger 凭据，
不需要登服务器改 `.env`。

**兼容规则**：数据库里**没有**该平台的记录 → 继续用 `.env` 的全局值，行为与之前
完全一致。上线不影响任何现有部署。有了记录但 `enabled=false` → 该渠道停用，
**不会**回落到 `.env`（否则「停用」在还有全局 token 的机器上没有意义）。

**加密**：所有凭据是**一个** Fernet 加密的 JSON 块，密钥在 `.env` 的
`CREDENTIAL_KEY`（44 字符）。生成：

```bash
docker compose -f docker-compose.deploy.yml exec -T api \
  python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

密钥丢失 = 已保存的渠道凭据无法解密，必须重填。轮换时把新旧密钥用逗号连起来
（新的在前），停用 `CREDENTIAL_KEY` 则渠道接口拒绝保存任何东西。

**接口**：
- `GET /api/channels?user_id=` — 三个平台的有效状态（`source` 为 database/env/none）
- `POST /api/channels` / `PATCH /api/channels/{platform}` — 保存；**省略字段即不修改**，
  空串才清空。响应只回 `…后四位` 和 `字段名_set`，永不回值。
- `POST /api/channels/{platform}/verify` — 真调平台，回显确认的身份
  （`@机器人名` / 号码 / 主页名），并把结果记在行上。
- `DELETE /api/channels/{platform}` — 删掉记录，回到 `.env` 回落。

**webhook 归属**：URL 里只有平台名，所以按「恰好一个账号启用该平台」定归属；
没有则回落 `.env` 的 `*_USER_ID`；**多个则拒绝**（返回 404），因为猜错会把 A 的
消息投进 B 的账号。

**注意**：请求体里敏感字段叫 `wa_credential` / `page_credential`，
存储时映射为 `access_token` / `page_access_token`，目的是让 OpenAPI 文档不含
凭据形状的字段名。

## 模型接入（2026-11-26 新增）

每个账号可以在控制台「接入」页的「模型」区块保存自己的 OpenAI 兼容端点。

**兼容规则**：没有记录 → 继续用 `.env` 的 `MODEL_BASE_URL` / `MODEL_NAME` /
`MODEL_API_KEY`，行为与之前一致。有记录 → 用数据库的，且**所有模型调用都真的走它**
（分析、回复生成、记忆提案、每日整理、人格蒸馏）。

**选择顺序**：标了默认的行 → 否则最早创建的一行 → 都没有则 `.env`。

**缓存**：每个账号的网关构建一次并复用；保存/删除模型会让该账号的缓存失效
（旧连接会被 `close`）。所以改完立刻生效，不用重启。

**接口**：
- `GET /api/models?user_id=` — 有效模型 + 该账号的所有配置行
- `POST /api/models` / `PATCH /api/models/{id}` / `DELETE /api/models/{id}`
- `POST /api/models/{id}/verify` — 真发一次 1-token 请求，回显是哪个模型应答

**密钥**：与渠道同样用 `CREDENTIAL_KEY` 加密，只回后四位；**省略即不修改**，
空串才清空。请求体字段叫 `api_credential`（存储为 `api_key`），保持 OpenAPI
文档不含凭据形状的字段名。本地模型（如 Ollama）可以不填密钥。

**注意**：`max_tokens` 留空表示用网关默认（`MEM_LLM_MAX_TOKENS`）。

