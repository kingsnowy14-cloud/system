import base64
import io
import os
import re

import qrcode
from PIL import Image, ImageDraw, ImageFont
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
        from urllib.parse import quote
        return f"mailto:{address}?subject={quote((data.get('subject') or '').strip())}&body={quote((data.get('body') or '').strip())}"
    if kind == "phone":
        phone = (data.get("phone") or "").strip()
        if not phone:
            raise ValueError("Bitte gib eine Telefonnummer ein.")
        return f"tel:{phone}"
    raise ValueError("Dieser QR-Code-Typ wird nicht unterstützt.")


def hex_rgb(value):
    value = value.lstrip("#")
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))


def wolf_mark(draw, cx, cy, size, color):
    # Geometric wolf-head emblem, drawn into the quiet center of the QR.
    s = size
    points = [
        (cx - .46*s, cy - .42*s), (cx - .13*s, cy - .31*s),
        (cx, cy - .40*s), (cx + .13*s, cy - .31*s),
        (cx + .46*s, cy - .42*s), (cx + .36*s, cy + .08*s),
        (cx + .18*s, cy + .34*s), (cx, cy + .46*s),
        (cx - .18*s, cy + .34*s), (cx - .36*s, cy + .08*s)
    ]
    draw.polygon(points, fill=color)
    draw.polygon([(cx-.29*s,cy-.22*s),(cx-.10*s,cy-.10*s),(cx-.18*s,cy+.04*s)], fill=(255,255,255))
    draw.polygon([(cx+.29*s,cy-.22*s),(cx+.10*s,cy-.10*s),(cx+.18*s,cy+.04*s)], fill=(255,255,255))
    draw.polygon([(cx-.13*s,cy+.12*s),(cx+.13*s,cy+.12*s),(cx,cy+.30*s)], fill=(255,255,255))


def make_branded_qr(payload, foreground, background, prompt):
    # Natural-language design wishes select safe, scan-friendly visual presets.
    p = (prompt or "").lower()
    fg, bg = foreground, background
    # Motif prompts select an automatic, scan-friendly color identity.
    if any(w in p for w in ("dino", "dinosaur", "urzeit", "dschungel")):
        fg, bg = "#245B32", "#F2F8E8"
    elif any(w in p for w in ("raumschiff", "spaceship", "sci-fi", "space ship")):
        fg, bg = "#244D78", "#EDF5FC"
    elif any(w in p for w in ("weltraum", "galaxie", "galaxy", "kosm", "universum")):
        fg, bg = "#493477", "#F4F0FF"
    elif any(w in p for w in ("cyberpunk", "neon")):
        fg, bg = "#075C70", "#EAFBFF"
    elif any(w in p for w in ("fantasy", "drache", "dragon")):
        fg, bg = "#743A22", "#FFF4E9"
    if any(w in p for w in ("neon", "cyan", "türkis", "turquoise")):
        fg, bg = "#087F91", "#F1FCFD"
    if any(w in p for w in ("blau", "blue", "eis", "ice")):
        fg, bg = "#145A9C", "#F1F7FF"
    if any(w in p for w in ("rot", "red", "feuer", "fire")):
        fg, bg = "#A51C30", "#FFF4F4"
    if any(w in p for w in ("grün", "green", "lime")):
        fg, bg = "#176B3A", "#F1FFF5"
    if any(w in p for w in ("lila", "violett", "purple", "pink")):
        fg, bg = "#6335A0", "#FAF4FF"
    if any(w in p for w in ("gold", "golden", "gelb", "yellow")):
        fg, bg = "#73500D", "#FFFAE9"

    dark, light = hex_rgb(fg), hex_rgb(bg)
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_H,
        box_size=1,
        border=0,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    n = len(matrix)
    module = max(8, min(16, 720 // (n + 8)))
    quiet = module * 4
    qr_size = n * module
    top = 168
    bottom = 132
    width = qr_size + quiet * 2
    height = top + qr_size + quiet * 2 + bottom
    canvas = Image.new("RGB", (width, height), light)
    draw = ImageDraw.Draw(canvas)

    # Header panel and studio wordmark.
    draw.rounded_rectangle((quiet, 24, width-quiet, 132), radius=28, fill=dark)
    try:
        font_big = ImageFont.truetype("DejaVuSans-Bold.ttf", 30)
    except Exception:
        font_big = ImageFont.load_default()
    try:
        font_small = ImageFont.truetype("DejaVuSans.ttf", 15)
    except Exception:
        font_small = ImageFont.load_default()
    cx = width // 2
    wolf_mark(draw, cx, 68, 42, (255,255,255))
    title = "IRONWOLF STUDIOS"
    box = draw.textbbox((0,0), title, font=font_big)
    draw.text((cx-(box[2]-box[0])/2, 111), title, font=font_big, fill=(255,255,255))

    x0, y0 = quiet, top + quiet
    # Rounded modules; finder patterns are retained as crisp, high-contrast squares.
    finder = lambda x,y: (x < 7 and y < 7) or (x >= n-7 and y < 7) or (x < 7 and y >= n-7)
    for y, row in enumerate(matrix):
        for x, bit in enumerate(row):
            if not bit:
                continue
            x1, y1 = x0 + x*module, y0 + y*module
            if finder(x,y):
                draw.rectangle((x1, y1, x1+module-1, y1+module-1), fill=dark)
            else:
                radius = module // 3 if any(w in p for w in ("rund", "round", "soft", "smooth")) else module // 8
                draw.rounded_rectangle((x1, y1, x1+module-1, y1+module-1), radius=radius, fill=dark)

    # White logo plate over the QR center; H-level correction reserves redundancy.
    plate = module * 7
    midx, midy = width//2, y0 + qr_size//2
    draw.rounded_rectangle((midx-plate//2, midy-plate//2, midx+plate//2, midy+plate//2), radius=module, fill=light, outline=dark, width=max(2,module//5))
    wolf_mark(draw, midx, midy, plate*.68, dark)

    # Branded footer sits outside the scannable matrix.
    footer_y = y0 + qr_size + quiet + 28
    footer = "MADE WITH IRONWOLF STUDIOS"
    box = draw.textbbox((0,0), footer, font=font_small)
    draw.text((cx-(box[2]-box[0])/2, footer_y), footer, font=font_small, fill=dark)
    return canvas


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
        if len(payload) > 2500:
            return jsonify(error="Der Inhalt ist zu lang (maximal 2.500 Zeichen)."), 400
        foreground = clean_color(data.get("foreground"), "#172A43")
        background = clean_color(data.get("background"), "#FFFFFF")
        image = make_branded_qr(payload, foreground, background, data.get("design_prompt", ""))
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
