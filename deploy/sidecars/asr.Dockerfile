# Speech-to-text sidecar image: faster-whisper on CPU, model baked in.
#
# The model is downloaded at build time and then deleted from the HF cache's
# download links only in effect, not from disk — it is re-materialised on
# first load. Keeping it in the image means a restart never needs the network.
FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# faster-whisper 1.2.1 calls huggingface_hub's 0.x API; hub 2.x renamed a
# `metadata_errors` argument and loading then fails at startup.
RUN pip install --no-cache-dir "faster-whisper==1.2.1" "huggingface_hub<1"

COPY asr_server.py /app/asr_server.py
WORKDIR /app

# Fetch the weights during the build so the first message is not a 250 MB wait.
RUN python -c "from faster_whisper import WhisperModel; WhisperModel('small', device='cpu', compute_type='int8')"

EXPOSE 8791
CMD ["python", "asr_server.py"]
