# OCR sidecar image: Tesseract with the Chinese model, no model download.
FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-chi-sim ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY ocr_server.py /app/ocr_server.py
WORKDIR /app
EXPOSE 8790
CMD ["python", "ocr_server.py"]
