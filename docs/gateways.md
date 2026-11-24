# 接入 WhatsApp / Facebook Messenger / Telegram

WhatsApp 与 Messenger 属 Meta，用的是一套东西：同一个 App、同样的 webhook
规则，只是 payload 结构和发送接口不同。Telegram 是独立的 Bot API，而且**支持
长轮询**——不需要公网地址，本机就能跑。

对应接口：`/api/gateways/{whatsapp|facebook|telegram}/*`。

## 前提

- 一个 Meta 开发者账号和 App（developers.facebook.com）
- **公网 HTTPS 地址**：Meta 必须能回调到你。本机开发可用内网穿透；生产用
  compose 里的 Caddy，把域名指向它
- 一个已导入用的数据源：`POST /api/data-sources` 创建一个，记下 `source_id`

## 配置（.env）

```bash
WHATSAPP_APP_SECRET=        # App 设置 → 基本 → 应用密钥
WHATSAPP_VERIFY_TOKEN=      # 你自己定的一串随机字符，填到 Meta 后台
WHATSAPP_PHONE_NUMBER_ID=   # WhatsApp → API 设置 → 电话号码 ID
WHATSAPP_ACCESS_TOKEN=      # 临时或永久访问令牌
WHATSAPP_USER_ID=1          # 消息归属的用户
WHATSAPP_SOURCE_ID=1        # 消息归属的数据源

FACEBOOK_APP_SECRET=
FACEBOOK_VERIFY_TOKEN=
FACEBOOK_PAGE_ACCESS_TOKEN=
FACEBOOK_USER_ID=
FACEBOOK_SOURCE_ID=
```

只填一个平台也可以，另一个平台不填时它的 webhook 返回 404。

## Meta 后台怎么填

| 项 | 值 |
|---|---|
| Callback URL（WhatsApp） | `https://你的域名/api/gateways/whatsapp/webhook` |
| Callback URL（Messenger） | `https://你的域名/api/gateways/facebook/webhook` |
| Verify Token | 与 `*_VERIFY_TOKEN` 一致 |

保存时 Meta 会发一次 GET 握手，本系统校验 token 后原样返回 `hub.challenge`。
之后每条消息以 POST 送达，带 `X-Hub-Signature-256` 签名；签名不对直接 403，
不会写入任何数据。

## 消息进来之后

- 存成事件（`sender` = 对方平台 ID），并自动排队做分析，和导入文件完全一样
- 同一投递被 Meta 重试不会重复入库（按 时间+发送人+正文 生成 `external_id`）
- 只收文本：图片、语音、贴纸、已读状态都会被跳过

## 把回复发回去

```bash
curl -X POST https://你的域名/api/gateways/whatsapp/send \
  -H 'Content-Type: application/json' \
  -d '{"to":"85212345678","text":"明天下午三点见"}'
```

- `to` 是对方平台 ID（WhatsApp 的 wa_id / Messenger 的 PSID）
- 平台拒绝时返回 **502**，detail 里是 Graph API 的错误
- **WhatsApp 有 24 小时会话窗口**：距对方最后一条消息超过 24 小时，自由文本会被
  拒绝（错误码 131047），需要对方先回一句或改用已审核模板。Messenger 无此限制

## Telegram

两条路二选一：长轮询（本机可用，不需要公网）或 webhook（服务器部署）。

```bash
# .env
TELEGRAM_BOT_TOKEN=123456:ABC...
TELEGRAM_SECRET_TOKEN=<自己定的随机串>
TELEGRAM_USER_ID=1
TELEGRAM_SOURCE_ID=1

# 本机：长轮询
export TELEGRAM_BOT_TOKEN=... TELEGRAM_SECRET_TOKEN=...
./tools/telegram/poll.py

# 服务器：注册 webhook
curl "https://api.telegram.org/bot<TOKEN>/setWebhook" \
  -d "url=https://你的域名/api/gateways/telegram/webhook" \
  -d "secret_token=<同一个随机串>"
```

- Telegram 不签 body，鉴权靠 `X-Telegram-Bot-Api-Secret-Token` 头，不匹配直接 403
- 轮询与 webhook 不能同时开（Telegram 只保留一种投递方式）
- 细节见 [tools/telegram/README.md](../tools/telegram/README.md)

## 图片消息（可选，OCR）

默认忽略图片。配置一个 OCR 边车后，图片会被识别成文字再入库。

**服务器部署**：compose 里已有 `ocr` 服务（Tesseract + 中文模型），api 通过
`OCR_BASE_URL=http://ocr:8790` 访问，无需额外操作；删掉该服务即关闭。

**本机开发**（macOS Vision，识别质量更好）：

```bash
./tools/ocr/run.sh                        # 首次会自建 venv，监听 127.0.0.1:8790
# .env
OCR_BASE_URL=http://host.docker.internal:8790   # 后端跑在 Docker 里时
# 或本机直跑后端时：OCR_BASE_URL=http://127.0.0.1:8790
```

- 用的是 macOS 自带 Vision 框架：离线、免费、无需 API Key，中英文都认
- 存进事件的内容形如 `[图片] 外婆：明天有雨，记得带伞`
- 边车没起或识别失败时，这条消息被跳过（webhook 仍回 200，Meta 不会反复重试）
- 语音不做：本机没有 ASR，需要另装 whisper 或接云端

## 语音消息（可选，转写）

默认忽略。配置语音转写边车后，语音会被转成文字再入库。

**服务器部署**：compose 里已有 `asr` 服务（faster-whisper small，模型打进镜像），
api 通过 `ASR_BASE_URL=http://asr:8791` 访问。

**本机开发**（whisper.cpp）：

```bash
brew install whisper-cpp ffmpeg
mkdir -p tools/asr/models && cd tools/asr/models
curl -L -o ggml-large-v3-turbo-q5_0.bin \
  https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo-q5_0.bin
cd - && ./tools/asr/run.sh                    # 127.0.0.1:8791

# .env
ASR_BASE_URL=http://host.docker.internal:8791
```

- 模型 547 MB（MIT 许可），已被 `.gitignore` 忽略
- 存进事件的内容形如 `[语音] 明天下午三点在楼下等你,记得带伞。`
- 本机实测：3 秒中文语音端到端约 7 秒
- 边车没起或转写失败时跳过该条消息（webhook 仍回 200）

## 已知限制

- 只处理文本、图片、语音；贴纸等其他媒体忽略
- 语音只认中文（边车里 `-l zh`，可改），背景噪音大时效果明显下降
- 不做消息去重以外的状态同步（已读、删除不会回传）
- 群聊：WhatsApp 群消息不在 Cloud API 的常规 webhook 覆盖范围内
