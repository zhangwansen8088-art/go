# tools

## acceptance.py

线上只读验收：用你自己的账号把登录、系统状态、事件、搜索、详情、对话、
记忆、用量、导出、退出逐项跑一遍。凭据只放在环境变量里：

```bash
ACCEPT_EMAIL=you@example.com ACCEPT_PASSWORD='...' python3 tools/acceptance.py
```
