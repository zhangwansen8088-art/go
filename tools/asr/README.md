# 语音转写边车（whisper.cpp）

把聊天里的语音消息转成文字，交给后端存成事件。跑在宿主机上，后端通过
`ASR_BASE_URL` 调用它。

## 一次性准备

```bash
brew install whisper-cpp ffmpeg
mkdir -p models && cd models
curl -L -o ggml-large-v3-turbo-q5_0.bin \
  https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo-q5_0.bin
```

模型 547 MB，**已被 .gitignore 忽略**，不入库。许可 MIT。

## 启动

```bash
./tools/asr/run.sh          # 127.0.0.1:8791
```

后端 `.env`：

```bash
ASR_BASE_URL=http://host.docker.internal:8791   # 后端在 Docker 里
# 或后端直跑本机：ASR_BASE_URL=http://127.0.0.1:8791
```

## 接口

```bash
curl -X POST http://127.0.0.1:8791/asr --data-binary @voice.ogg
# {"text": "明天下午三点在楼下等你,记得带伞。"}
```

- 入参是**原始音频字节**（ogg / m4a / mp3 都行，内部用 ffmpeg 转 16kHz 单声道 WAV）
- 返回 `{"text": ...}`；识别不出内容时返回空字符串
- `GET /health` 返回模型是否就绪

## 实测

本机 M5：一条 3 秒中文语音，端到端约 **7 秒**（含 ffmpeg 转码 + 模型加载后的推理）。
首次调用会慢一些（模型读入内存）。

## 限制

- 一次只转一条（串行），并发请求会排队
- 只认中文（`-l zh`）；要别的语言改 `asr_server.py` 里的 `-l` 参数
- 背景噪音大、多人同时说话的录音效果会明显下降
