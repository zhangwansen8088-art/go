# Video sidecar image: ffmpeg for frame extraction, plus the two HTTP clients
# that reach the existing OCR and ASR sidecars.
#
# It deliberately does NOT bundle OCR or ASR: both already run as their own
# services. Bundling them would mean rebuilding a 1.4 GB image to change a font,
# and would put the video and speech models in competition for the same two
# cores under one memory cap.
FROM python:3.12-slim

# ffmpeg: decode and seek. fonts-dejavu-core: the generated test clip's
# drawtext. No OpenCV — six fixed seeks do not need it, and it is ~600 MB.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir "httpx==0.28.1" pytest

COPY video_core.py video_server.py sidecar_clients.py voice_transcode.py /app/
COPY test_video_server.py test_video_routing.py /app/

WORKDIR /app

# The image's own check: the ffmpeg tests must pass before this image ships.
# They are the only place the real ffmpeg arguments are exercised.
RUN python -m pytest -q /app/test_video_server.py /app/test_video_routing.py

EXPOSE 8792
CMD ["python", "video_server.py"]