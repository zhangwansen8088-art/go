import json
import urllib.request


def post(name, url, path):
    data = open(path, "rb").read()
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/octet-stream"}
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            print(name, "->", json.load(r).get("text"))
    except Exception as exc:  # noqa: BLE001 - diagnostic output only
        print(name, "FAILED:", exc)


post("OCR", "http://ocr:8790/ocr", "/tmp/ocr-test.png")
post("ASR", "http://asr:8791/asr", "/tmp/asr-test.ogg")
