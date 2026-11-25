# tools

## acceptance.py

线上只读验收：用你自己的账号把登录、系统状态、事件、搜索、详情、对话、
记忆、用量、导出、退出逐项跑一遍。凭据只放在环境变量里：

```bash
ACCEPT_EMAIL=you@example.com ACCEPT_PASSWORD='...' python3 tools/acceptance.py
```

## preflight.py

收尾预检（《代码审查风险清单》中可机械检查的部分）：

```bash
python3 tools/preflight.py
```

检查五类问题：httpx 调用缺 timeout、遗留 console/print/TODO、受控文件里的疑似密钥、
`.env.example` 里“可选数字配置为空但未做空值处理”、前端用户内容是否经 `esc()` 或
`textContent` 进入 DOM（调用 `tools/check_escape.py`）。只做静态扫描，不替代测试与冒烟。
