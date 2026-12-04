import base64
import io
import os
import re

import qrcode
from flask import Flask, jsonify, render_template, request

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024


def clean_color(value, fallback):
    value = (value or "").strip()
    return value if re.fullmatch(r"#[0-9a-fA-F]{6}", value) else fallback


def build_payload(data):
    kind = data.get("kind", "url")
    if kind in ("url", "text"):
        value = (data.get("value") or "").strip()
        if not value:
            raise ValueError("Bitte gib einen Link oder Text ein.")
        return value
    if kind == "wifi":
        ssid = (data.get("ssid") or "").strip()
        password = data.get("password") or ""
        security = data.get("security", "WPA")
        if not ssid:
            raise ValueError("Bitte gib den WLAN-Namen (SSID) ein.")
        if security not in ("WPA", "WEP", "nopass"):
            security = "WPA"
        esc = lambda s: s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace(":", "\\:")
        return f"WIFI:T:{security};S:{esc(ssid)};P:{esc(password) if security != 'nopass' else ''};;"
    if kind == "email":
        address = (data.get("email") or "").strip()
        if not address or "@" not in address:
            raise ValueError("Bitte gib eine gültige E-Mail-Adresse ein.")
        subject = (data.get("subject") or "").strip()
        body = (data.get("body") or "").strip()
        from urllib.parse import quote
        return f"mailto:{address}?subject={quote(subject)}&body={quote(body)}"
    if kind == "phone":
        phone = (data.get("phone") or "").strip()
        if not phone:
            raise ValueError("Bitte gib eine Telefonnummer ein.")
        return f"tel:{phone}"
    raise ValueError("Dieser QR-Code-Typ wird nicht unterstützt.")


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/health")
def health():
    return {"status": "ok", "service": "IronWolf QR"}


@app.post("/api/qr")
def generate_qr():
    try:
        data = request.get_json(silent=True) or {}
        payload = build_payload(data)
        if len(payload) > 3000:
            return jsonify(error="Der Inhalt ist zu lang (maximal 3.000 Zeichen)."), 400
        foreground = clean_color(data.get("foreground"), "#111827")
        background = clean_color(data.get("background"), "#FFFFFF")
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=12,
            border=4,
        )
        qr.add_data(payload)
        qr.make(fit=True)
        image = qr.make_image(fill_color=foreground, back_color=background).convert("RGB")
        output = io.BytesIO()
        image.save(output, format="PNG", optimize=True)
        encoded = base64.b64encode(output.getvalue()).decode("ascii")
        return jsonify(image=f"data:image/png;base64,{encoded}")
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except Exception:
        app.logger.exception("QR generation failed")
        return jsonify(error="Der QR-Code konnte gerade nicht erstellt werden."), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "3007"))
    app.run(host="0.0.0.0", port=port)
