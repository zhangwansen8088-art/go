# 接入 WhatsApp / Facebook Messenger

两个平台都属 Meta，用的是一套东西：同一个 App、同样的 webhook 规则，只是
payload 结构和发送接口不同。系统里对应 `/api/gateways/whatsapp/*` 与
`/api/gateways/facebook/*` 两组接口。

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

## 已知限制

- 只处理文本消息，媒体消息忽略
- 不做消息去重以外的状态同步（已读、删除不会回传）
- 群聊：WhatsApp 群消息不在 Cloud API 的常规 webhook 覆盖范围内
