import base64
import io
import os
import re

import qrcode
from PIL import Image, ImageDraw, ImageFont, ImageOps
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
            raise ValueError("Please enter a link or text.")
        return value
    if kind == "wifi":
        ssid = (data.get("ssid") or "").strip()
        password = data.get("password") or ""
        security = data.get("security", "WPA")
        if not ssid:
            raise ValueError("Please enter the Wi-Fi name (SSID).")
        if security not in ("WPA", "WEP", "nopass"):
            security = "WPA"
        esc = lambda s: s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace(":", "\\:")
        return f"WIFI:T:{security};S:{esc(ssid)};P:{esc(password) if security != 'nopass' else ''};;"
    if kind == "email":
        address = (data.get("email") or "").strip()
        if not address or "@" not in address:
            raise ValueError("Please enter a valid email address.")
        from urllib.parse import quote
        return f"mailto:{address}?subject={quote((data.get('subject') or '').strip())}&body={quote((data.get('body') or '').strip())}"
    if kind == "phone":
        phone = (data.get("phone") or "").strip()
        if not phone:
            raise ValueError("Bitte gib eine Telefonnummer ein.")
        return f"tel:{phone}"
    raise ValueError("This QR code type is not supported.")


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


def make_local_art(width, height, theme, accent, transparency=0):
    """Generate original themed poster artwork locally, without an external AI API."""
    import math
    import random
    rng = random.Random(theme + str(width) + str(height))
    palettes = {
        "dino": ((8, 35, 25), (34, 91, 48), (117, 169, 75)),
        "ship": ((5, 17, 38), (24, 66, 111), (91, 177, 225)),
        "space": ((12, 8, 35), (54, 35, 102), (161, 133, 232)),
        "cyber": ((3, 15, 29), (4, 76, 91), (18, 211, 210)),
        "fantasy": ((35, 13, 31), (104, 48, 61), (222, 164, 83)),
        "default": ((9, 20, 35), (28, 54, 82), accent),
    }
    top, bottom, glow = palettes.get(theme, palettes["default"])
    image = Image.new("RGB", (width, height))
    pix = image.load()
    for y in range(height):
        t = y / max(1, height - 1)
        for x in range(width):
            vignette = max(0.52, 1 - 0.42 * math.sqrt(((x-width/2)/(width/2))**2 + ((y-height/2)/(height/2))**2))
            pix[x, y] = tuple(int((top[i]*(1-t)+bottom[i]*t)*vignette) for i in range(3))
    d = ImageDraw.Draw(image, "RGBA")
    for i in range(7):
        margin = 14 + i * 13
        d.rounded_rectangle((margin, margin, width-margin, height-margin), radius=35+i*5,
                            outline=(*glow, max(18, 75-i*7)), width=2)
    for _ in range(150):
        x, y = rng.randrange(width), rng.randrange(height)
        r = rng.choice((1, 1, 2, 3))
        d.ellipse((x-r, y-r, x+r, y+r), fill=(*glow, rng.randrange(35, 145)))
    if theme == "dino":
        for side in (0, 1):
            bx = 8 if side == 0 else width-8
            direction = 1 if side == 0 else -1
            for j in range(10):
                y = 35 + j * max(35, height//13)
                tx, ty = bx + direction*rng.randint(55, 125), y+rng.randint(-35, 35)
                d.line((bx, y, tx, ty), fill=(*glow, 120), width=5)
                for k in range(1, 6):
                    xx, yy = bx+(tx-bx)*k/6, y+(ty-y)*k/6
                    d.ellipse((xx-15, yy-8, xx+15, yy+8), fill=(42, 133, 76, 95))
        d.ellipse((width*.68, height*.06, width*1.12, height*.27), outline=(*glow, 130), width=5)
    elif theme in ("space", "ship"):
        for cx, cy, radius in ((width*.16,height*.18,38),(width*.83,height*.32,58),(width*.2,height*.78,24)):
            d.ellipse((cx-radius,cy-radius,cx+radius,cy+radius), fill=(*glow,42), outline=(*glow,170), width=4)
            d.arc((cx-radius*1.5,cy-radius*.45,cx+radius*1.5,cy+radius*.45), 190, 350, fill=(*glow,160), width=3)
    elif theme == "cyber":
        for side in (0, 1):
            x, sign = (12, 1) if side == 0 else (width-12, -1)
            for y in range(45, height, 95):
                d.line((x,y,x+sign*65,y,x+sign*65,y+42), fill=(*glow,125), width=3)
                d.ellipse((x+sign*60,y-5,x+sign*70,y+5), fill=(*glow,180))
        for y in range(0,height,36):
            d.line((0,y,width,y), fill=(*glow,18), width=1)
    elif theme == "fantasy":
        for side in (0, 1):
            x, sign = (28, 1) if side == 0 else (width-28, -1)
            for y in (height*.16, height*.42, height*.72, height*.9):
                d.polygon([(x,y-28),(x+sign*16,y),(x,y+28),(x-sign*16,y)],
                          fill=(*glow,45), outline=(*glow,190))
        d.arc((width*.12,height*.02,width*.88,height*.32), 195, 345, fill=(*glow,120), width=3)
    else:
        for _ in range(12):
            x = rng.choice((rng.randrange(0, width//4), rng.randrange(width*3//4, width)))
            y = rng.randrange(height)
            d.arc((x-35,y-35,x+35,y+35), 20, 310, fill=(*glow,95), width=3)
    image = image.convert("RGBA")
    opacity = max(0, min(100, int(transparency)))
    alpha = int(255 * (100 - opacity) / 100)
    image.putalpha(image.getchannel("A").point(lambda value: value * alpha // 255))
    return image


def make_branded_qr(payload, foreground, background, prompt, transparency=0):
    # Each prompt selects a visual theme, not just a color: themed frame art,
    # module geometry, accents and a matching palette surround the untouched QR.
    p = (prompt or "").lower()
    theme = "default"
    palettes = {
        "dino": ("#245B32", "#F2F8E8", "#78A94B"),
        "ship": ("#244D78", "#EDF5FC", "#79B9E8"),
        "space": ("#493477", "#F4F0FF", "#A58AE8"),
        "cyber": ("#075C70", "#EAFBFF", "#19B9C9"),
        "fantasy": ("#743A22", "#FFF4E9", "#D69A4C"),
    }
    if any(w in p for w in ("dino", "dinosaur", "urzeit", "dschungel")):
        theme = "dino"
    elif any(w in p for w in ("raumschiff", "spaceship", "sci-fi", "space ship")):
        theme = "ship"
    elif any(w in p for w in ("weltraum", "galaxie", "galaxy", "kosm", "universum")):
        theme = "space"
    elif any(w in p for w in ("cyberpunk", "neon")):
        theme = "cyber"
    elif any(w in p for w in ("fantasy", "drache", "dragon")):
        theme = "fantasy"

    if theme in palettes:
        foreground, background, accent_hex = palettes[theme]
    else:
        accent_hex = "#6B9BC8"
        if any(w in p for w in ("blau", "blue", "eis", "ice")):
            foreground, background, accent_hex = "#145A9C", "#F1F7FF", "#79B9E8"
        elif any(w in p for w in ("rot", "red", "feuer", "fire")):
            foreground, background, accent_hex = "#A51C30", "#FFF4F4", "#E58A92"
        elif any(w in p for w in ("grün", "green", "lime")):
            foreground, background, accent_hex = "#176B3A", "#F1FFF5", "#79B98A"
        elif any(w in p for w in ("lila", "violett", "purple", "pink")):
            foreground, background, accent_hex = "#6335A0", "#FAF4FF", "#B59AE5"
        elif any(w in p for w in ("gold", "golden", "gelb", "yellow")):
            foreground, background, accent_hex = "#73500D", "#FFFAE9", "#D6B65C"

    dark, light, accent = hex_rgb(foreground), hex_rgb(background), hex_rgb(accent_hex)
    qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_H, box_size=1, border=0)
    qr.add_data(payload)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    n = len(matrix)
    module = max(12, min(24, 1200 // (n + 10)))
    quiet = module * 5
    qr_size = n * module
    outer = 48
    footer_gap, footer_text_height, dashboard_size = 30, 54, 132
    width = qr_size + quiet * 2 + outer * 2
    qr_top = outer + quiet
    footer_y = qr_top + qr_size + quiet + footer_gap
    height = footer_y + footer_text_height + 10 + dashboard_size + 18
    # IronWolf creates its own original artwork locally; no paid image API is used.
    canvas = make_local_art(width, height, theme, accent, transparency)
    draw = ImageDraw.Draw(canvas)
    card = (outer + quiet - 16, qr_top - 16, outer + quiet + qr_size + 16, qr_top + qr_size + quiet + 16)
    draw.rounded_rectangle(card, radius=30, fill=(255, 255, 255), outline=accent, width=5)
    footer_panel = (10, footer_y - 8, width - 10, height - 12)
    draw.rounded_rectangle(footer_panel, radius=18, fill=(255, 255, 255))

    # Decorative border and corner artwork live outside the QR quiet zone.
    draw.rounded_rectangle((12, 12, width - 13, height - 13), radius=38, outline=accent, width=6)
    draw.rounded_rectangle((outer - 9, qr_top - 9, outer + quiet * 2 + qr_size + 9,
                            qr_top + qr_size + quiet + 9), radius=26, outline=accent, width=4)
    cx = width // 2
    if theme == "dino":
        # Leaf fronds and fossil-like dots in the outer margins.
        for side in (False, True):
            x = 20 if not side else width - 20
            for j in range(3):
                yy = 38 + j * 24
                direction = 1 if not side else -1
                draw.line((x, yy + 28, x + direction * 13, yy), fill=accent, width=3)
                draw.ellipse((x + direction * 5, yy + 3, x + direction * 17, yy + 15), outline=accent, width=2)
        for x in (cx - 24, cx + 24):
            draw.ellipse((x - 5, 16, x + 5, 26), fill=accent)
    elif theme == "ship":
        for side in (False, True):
            x = 18 if not side else width - 18
            direction = 1 if not side else -1
            draw.polygon([(x, 35), (x + direction * 12, 57), (x, 79), (x - direction * 5, 57)], outline=accent)
            draw.line((x, 88, x + direction * 12, 102), fill=accent, width=3)
        draw.line((cx - 30, 18, cx + 30, 18), fill=accent, width=3)
    elif theme == "space":
        for x, y, radius in ((18, 30, 4), (width-18, 48, 5), (18, 100, 3), (width-20, 112, 3), (cx, 18, 4)):
            draw.ellipse((x-radius, y-radius, x+radius, y+radius), fill=accent)
        draw.arc((12, 22, width-12, 110), 195, 345, fill=accent, width=2)
    elif theme == "cyber":
        for side in (False, True):
            x = 12 if not side else width - 12
            direction = 1 if not side else -1
            draw.line((x, 28, x + direction*12, 28, x + direction*12, 52, x, 52), fill=accent, width=3)
            draw.line((x, 70, x + direction*17, 70, x + direction*17, 94), fill=accent, width=3)
            draw.ellipse((x-3, 25, x+3, 31), fill=accent)
    elif theme == "fantasy":
        for side in (False, True):
            x = 18 if not side else width - 18
            draw.polygon([(x, 26), (x+7, 42), (x, 58), (x-7, 42)], outline=accent)
            draw.ellipse((x-4, 76, x+4, 84), fill=accent)
        draw.arc((cx-38, 6, cx+38, 70), 200, 340, fill=accent, width=3)
    else:
        draw.line((cx - 34, 20, cx + 34, 20), fill=accent, width=3)
        draw.ellipse((cx - 4, 13, cx + 4, 21), fill=accent)

    # Keep the entire QR matrix and its four-module quiet zone clear.
    x0, y0 = outer + quiet, qr_top
    finder = lambda x, y: (x < 7 and y < 7) or (x >= n - 7 and y < 7) or (x < 7 and y >= n - 7)
    for y, row in enumerate(matrix):
        for x, bit in enumerate(row):
            if not bit:
                continue
            x1, y1 = x0 + x * module, y0 + y * module
            if finder(x, y):
                draw.rectangle((x1, y1, x1 + module - 1, y1 + module - 1), fill=dark)
            else:
                radius = module // 3 if theme in ("dino", "fantasy", "space") or any(w in p for w in ("rund", "round", "soft", "smooth")) else module // 8
                draw.rounded_rectangle((x1, y1, x1 + module - 1, y1 + module - 1), radius=radius, fill=dark)

    # Clear, prominent footer and compact dashboard QR.
    try:
        font_footer = ImageFont.truetype("DejaVuSans-Bold.ttf", 34)
    except Exception:
        font_footer = ImageFont.load_default()
    footer = "Made with IronWolf"
    box = draw.textbbox((0, 0), footer, font=font_footer)
    draw.text(((width - (box[2] - box[0])) / 2, footer_y), footer, font=font_footer, fill=dark)

    dashboard = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=4, border=3)
    dashboard.add_data("https://ironwolf-bot.up.railway.app/")
    dashboard.make(fit=True)
    mini = dashboard.make_image(fill_color=dark, back_color=light).convert("RGB")
    mini = mini.resize((dashboard_size, dashboard_size), Image.Resampling.NEAREST)
    canvas.paste(mini, ((width - dashboard_size) // 2, footer_y + footer_text_height + 10))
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
            return jsonify(error="The content is too long (maximum 2,500 characters)."), 400
        foreground = clean_color(data.get("foreground"), "#172A43")
        background = clean_color(data.get("background"), "#FFFFFF")
        prompt = data.get("design_prompt", "").strip() or "Modern IronWolf futuristic design"
        transparency = max(0, min(90, int(data.get("transparency", 0))))\n        image = make_branded_qr(payload, foreground, background, prompt, transparency)
        output = io.BytesIO()
        image.save(output, format="PNG", optimize=True)
        encoded = base64.b64encode(output.getvalue()).decode("ascii")
        return jsonify(image=f"data:image/png;base64,{encoded}")
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except RuntimeError as exc:
        app.logger.warning("QR generation unavailable: %s", exc)
        return jsonify(error=str(exc)), 503
    except Exception:
        app.logger.exception("QR generation failed")
        return jsonify(error="The QR code could not be created right now. Please try again."), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "3007"))
    app.run(host="0.0.0.0", port=port)
