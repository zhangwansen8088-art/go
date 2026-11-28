# 联系人回填方案（历史事件 → contacts）

**状态：已在生产执行完毕（2026-11-28 12:26 CST）**
**前置：** 分支 `feat/auto-create-contact-on-first-message` 已上线（提交 `8f4c72a`/`b723b9f`/`ef27b1a`），新消息已能自动建档。
**生产形态：** 119.28.202.231 `/opt/super-agent`，Docker Compose。

## 0. 执行结果（真实数字，不要重跑）

| 项 | 改前 | 改后 |
|---|---|---|
| contacts | 0 | 7（id 2..8） |
| contact_accounts | 0 | 7 |
| events 已归属 | 0 / 27 | 27 / 27 |
| 孤儿外键 / 身份重复 | — | 0 / 0 |

- 备份：`/opt/super-agent/backups/super-agent-20261128T042536Z.sql.gz`（17180 字节，gzip + pg_dump 校验通过）
- 回滚脚本：`/opt/super-agent/contact_backfill_rollback-20261128.sql`
- 幂等已验证：第二次 dry-run 输出全 0
- 生产的 `backup.sh` 要用 `COMPOSE_FILE=docker-compose.deploy.yml` 跑，裸 `docker compose` 会因 caddy 缺 `SITE_ADDRESS` 报错

建出来的 7 个联系人：`张楚岚`(telegram)、`李四`(telegram)、`king`、`king（855968881667）`、`sen`、`test user name`(whatsapp)、facebook 一个无名字的（显示名即 handle）。两个 `king` 按 handle 分开建档，正是设计要的效果。

---

## 1. 为什么要回填

`contact_for_event_or_create` 只对新进来的消息生效。已经躺在 `events` 里的历史消息仍是 `contact_id IS NULL`，后果有三条：

- 自动回复对历史会话仍然短路（`auto_reply.py:206` "no contact"），要等对方再发一条才恢复；
- 从历史对话蒸馏出来的记忆没有归属人，只能当全局记忆；
- 控制台的联系人列表是空的，看不出有谁在跟自己说过话。

## 2. 关键判断：不做成 Alembic 迁移

迁移在容器启动时自动执行：

```
docker-compose.deploy.yml:83
  - alembic upgrade head && exec uvicorn app.main:app ...
```

把回填写成迁移的后果是：部署那一刻自动改历史数据，出错会把整个服务卡在启动阶段，而回填本来不需要跟 schema 变更同生共死。回填是一次性数据整理，按 `docs/plans` 的既有做法用独立脚本 + 人工执行，只在主会话确认后跑一次。

## 3. 回填规则

按 `(user_id, platform, handle)` 聚合，与运行时建档的键**完全一致**，这样回填过的发件人之后再来消息，走的是"查得到就复用"这条分支，不会又建一遍。

| 规则 | 取值 | 理由 |
|---|---|---|
| 只取私聊 | `chat_id IS NULL` | 群消息不建联系人，与 `_identity()` 一致 |
| 只取已知平台 | `data_sources.kind IN ('telegram','whatsapp','facebook')` | `import` 是文件导入，sender 是导出文件里的任意字符串，不保证是平台身份 |
| 排除软删除 | `events.deleted_at IS NULL` | 用户删掉的会话不该复活成联系人 |
| 排除已归属 | `events.contact_id IS NULL` | 重复执行必须无副作用 |
| 显示名 | 该 handle 最新一条非空 `sender_name`，没有就用 handle | 与 `_name_for` 一致 |
| 重名 | 追加 `（handle）` | 与 `_name_for` 一致，保证确定性 |
| 初始等级 | `auto_reply_level = 0` | 建档不等于授权自动回复 |

**一条也不改 `events` 以外的数据。** `memories.contact_id` 不动 —— 历史记忆没有证据说明它属于谁，按 `CLAUDE.md` 的铁规，没有证据的归属结论不自动应用。

## 4. 生产预演（只读，先跑这个）

在 `postgres` 容器里执行，只读，先看清楚会建多少个：

```bash
cd /opt/super-agent
docker compose exec -T postgres psql -U super_agent -d super_agent -P pager=off -c "
SELECT s.kind AS platform,
       count(DISTINCT (e.user_id, e.sender)) AS senders,
       count(*) AS messages
FROM events e
JOIN data_sources s ON s.id = e.source_id
WHERE e.deleted_at IS NULL
  AND e.chat_id IS NULL
  AND e.contact_id IS NULL
  AND s.kind IN ('telegram','whatsapp','facebook')
GROUP BY s.kind ORDER BY 2 DESC;
"
```

再把"会被并入同一个名字"的组列出来，确认加后缀后没有意外的重名：

```bash
docker compose exec -T postgres psql -U super_agent -d super_agent -P pager=off -c "
WITH ident AS (
  SELECT DISTINCT ON (e.user_id, s.kind, e.sender)
         e.user_id, s.kind AS platform, e.sender AS handle,
         NULLIF(btrim(coalesce(e.sender_name,'')),'') AS name
  FROM events e
  JOIN data_sources s ON s.id = e.source_id
  WHERE e.deleted_at IS NULL AND e.chat_id IS NULL
    AND e.contact_id IS NULL
    AND s.kind IN ('telegram','whatsapp','facebook')
  ORDER BY e.user_id, s.kind, e.sender, e.happened_at DESC
)
SELECT user_id, coalesce(name, handle) AS base_name, count(*) AS collides
FROM ident GROUP BY 1,2 HAVING count(*) > 1;
```

拿到这两个数字后再决定跑不跑。预期规模：单人自用，应该是几十个以内。

## 5. 执行（走服务器流程）

`服务器流程` 技能的第 1、2 步必须先做：备份 + 记改前现场。

```bash
# 1. 备份（用仓库自带的备份脚本，它会给 gzip -t 和 pg_restore -l 双重校验）
cd /opt/super-agent && ./scripts/backup.sh

# 2. 记改前现场
docker compose exec -T postgres psql -U super_agent -d super_agent -tAc \
  "SELECT 'contacts='||count(*) FROM contacts;"
```

回填用 `backend/tools/backfill_contacts.py` 执行，**不裸写 SQL。**

原因只有一个：名字去重规则必须和 `app.contacts._name_for` 一模一样。抄一份 SQL 出来就是第二个真相源，早晚会漂。脚本直接 import 那个函数，并且：

- 默认 `--dry-run`，只打印"将创建 N 个联系人"+ 名字清单，不写库；
- `--apply` 才真正写，整个回填在一个事务里，失败全滚；
- 结束时打印 `contact_id` 清单，同时写 `/tmp/contact_backfill_ids.json`，回滚就靠这份清单；
- 可重复执行：已归属的 `events.contact_id` 不为空，第二次跑是 0 条。

脚本跟 `feat/auto-create-contact-on-first-message` 分支走，是独立提交。

**脚本不在镜像里**：`backend/Dockerfile` 只 `COPY backend/app`，不含 `backend/tools`。回填是一次性人工操作，为它改镜像没有意义（每次部署都会把一次性工具永久塞进生产镜像）。改成从宿主机挂载、用一次性容器跑：

```bash
cd /opt/super-agent
run_backfill() {
  sudo docker run --rm --network super-agent_default \
    -v /opt/super-agent/backend/tools:/srv/tools:ro \
    --env-file .env \
    -e PYTHONPATH=/srv/super-agent/backend \
    -e DATABASE_URL="postgresql+psycopg://super_agent:$(grep -E '^POSTGRES_PASSWORD=' .env | cut -d= -f2-)@postgres:5432/super_agent" \
    super-agent-backend:prod python /srv/tools/backfill_contacts.py "$@"
}
run_backfill              # dry-run
run_backfill --apply --ids-out /tmp/contact_backfill_ids.json
```

要点：必须 `--network super-agent_default` 才能解析 `postgres` 主机名；必须显式给 `DATABASE_URL`，因为 `.env` 里那份指向的是 compose 内部地址而镜像里没有默认值；容器是 `--rm` 的，跑完不留痕。

## 6. 验证（三条硬证据）

```bash
# 6.1 联系人不再是 0
docker compose exec -T postgres psql -U super_agent -d super_agent -tAc \
  "SELECT count(*) FROM contacts;"

# 6.2 没有历史事件还挂着孤儿 contact_id，也没有身份重复
docker compose exec -T postgres psql -U super_agent -d super_agent -tAc "
SELECT count(*) FROM events e
LEFT JOIN contacts c ON c.id = e.contact_id
WHERE e.contact_id IS NOT NULL AND c.id IS NULL;"

docker compose exec -T postgres psql -U super_agent -d super_agent -tAc "
SELECT count(*) FROM (
  SELECT user_id, platform, handle FROM contact_accounts
  GROUP BY 1,2,3 HAVING count(*) > 1) d;"

# 6.3 抽样：某个 handle 的事件真的挂上了同一个 contact
docker compose exec -T postgres psql -U super_agent -d super_agent -P pager=off -c "
SELECT e.sender, count(DISTINCT e.contact_id) AS distinct_contacts, count(*) AS events
FROM events e WHERE e.deleted_at IS NULL AND e.chat_id IS NULL
GROUP BY e.sender ORDER BY 3 DESC LIMIT 10;"
```

第三条里 `distinct_contacts` 必须全是 1；出现 2 就是归属错了，立刻回滚。

## 7. 回滚

按脚本输出的 id 清单删，顺序不能反（`events.contact_id` 有外键）：

```sql
BEGIN;
UPDATE events SET contact_id = NULL
 WHERE contact_id IN (<从 /tmp/contact_backfill_ids.json 读出的 id>);
DELETE FROM contact_accounts WHERE contact_id IN (<同一批 id>);
DELETE FROM contacts WHERE id IN (<同一批 id>);
COMMIT;
```

或者整库回到备份：

```bash
cd /opt/super-agent && ls -lt backups/ | head   # 找到备份前的那个包
# 恢复走 deploy/restore-drill.sh 里验证过的那套命令
```

## 8. 边界与不做的事

- **不碰 `import` 源。** 文件导入的 sender 是任意字符串，回填会把它们当成平台身份；真要处理，是另一个决定。
- **不碰 `memories.contact_id`。** 没有证据的历史记忆保持全局，符合"没有证据不自动改"。
- **不碰群聊。** `chat_id IS NOT NULL` 一律跳过，语义和运行时一致。
- **不自动跑。** 不进迁移、不进启动脚本、不进 cron。生产数据整理必须有人按下执行。
- **不合并分支、不部署。** 这两步由主会话走服务器流程。

## 9. 执行顺序（整体）

1. 主会话确认本方案；
2. 提交回填脚本（`backend/tools/backfill_contacts.py` + 测试，测试库上跑 `--dry-run` 与 `--apply` 各一遍，验证幂等）；
3. 分支上线（部署由主会话走服务器流程）—— 这一步先做，保证新消息从此自动建档；
4. 生产备份 + 改前计数；
5. 生产 `--dry-run`，人工核对名字清单；
6. 生产 `--apply`；
7. 跑第 6 节三条验证，留输出；
8. 记档：做了什么、真实数字、回退用哪份备份。

**以上八步已于 2026-11-28 全部走完，结果见第 0 节。不要再跑一遍 —— 幂等虽然成立（第二次 0 条），但重复执行只会在生产上多一次无意义的写事务。**

## 10. 事后发现的两处操作细节

1. **`scripts/backup.sh` 必须带 compose 文件**：脚本里写的是裸 `docker compose`，而 `docker-compose.yml` 里有 caddy 服务要求 `SITE_ADDRESS`。生产用的是 deploy 文件，所以要 `COMPOSE_FILE=docker-compose.deploy.yml ./scripts/backup.sh`，否则报 `required variable SITE_ADDRESS is missing`。
2. **`--ids-out` 的落点**：脚本在 `--rm` 容器里跑，写 `/tmp/contact_backfill_ids.json` 会随容器销毁一起丢。要么挂一个宿主机目录进去（`-v /opt/super-agent/backups:/out -o /out/ids.json`），要么事后直接查 `contacts` 表的 id 范围。本次是在事后查出 id 2..8 并手写了回滚 SQL。
