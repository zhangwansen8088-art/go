# Telegram 网关

两种接法，二选一：

| 方式 | 需要 | 适合 |
|---|---|---|
| **长轮询**（`poll.py`） | 只要能出网 | 本机、内网、没域名 |
| **Webhook** | 公网 HTTPS 地址 | 服务器部署 |

两种方式最终都走同一个接口 `/api/gateways/telegram/webhook`，行为完全一致。

## 一、拿到 Bot Token 与 Secret

1. Telegram 里找 **@BotFather**，`/newbot` 建一个，拿到 `123456:ABC...`
2. 自己定一个随机串当 secret（例如 `openssl rand -hex 24`），两边都要填

后端 `.env`：

```bash
TELEGRAM_BOT_TOKEN=123456:ABC...
TELEGRAM_SECRET_TOKEN=<你定的随机串>
TELEGRAM_USER_ID=1          # 消息归属的用户
TELEGRAM_SOURCE_ID=1        # 消息归属的数据源（先 POST /api/data-sources 建一个）
```

## 二、用长轮询（推荐本机）

```bash
export TELEGRAM_BOT_TOKEN=123456:ABC...
export TELEGRAM_SECRET_TOKEN=<同一个随机串>
./tools/telegram/poll.py
```

脚本会调 `getUpdates` 拉消息，再转发给本机后端。日志里每条会打印导入条数。

> 注意：轮询和 webhook 不能同时开——Telegram 只保留一种投递方式。

## 三、用 Webhook（服务器）

```bash
curl "https://api.telegram.org/bot<TOKEN>/setWebhook" \
  -d "url=https://你的域名/api/gateways/telegram/webhook" \
  -d "secret_token=<同一个随机串>"
```

之后 Telegram 每条消息会带 `X-Telegram-Bot-Api-Secret-Token` 头，后端校验不通过直接 403。

## 发消息回去

```bash
curl -X POST https://你的域名/api/gateways/telegram/send \
  -H 'Content-Type: application/json' \
  -d '{"to":"42","text":"明天见"}'
```

`to` 是对方的 chat id（私聊里等于用户 id）。

## 支持的输入

- 文字
- 语音 → 走 `ASR_BASE_URL` 边车（见 tools/asr）
- 图片 → 走 `OCR_BASE_URL` 边车（见 tools/ocr）

群聊里 `sender` 记录的是发言人 id；频道消息记录频道 id。
