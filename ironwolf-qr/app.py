import base64
import hashlib
import hmac
import time
import io
import os
import re
import json
import secrets
import threading
import urllib.request
from urllib.parse import urlencode

import qrcode
from PIL import Image, ImageDraw, ImageFont, ImageOps
from flask import Flask, jsonify, render_template, request, redirect, session

app = Flask(__name__)
app.secret_key = os.getenv("IW_SESSION_SECRET") or os.getenv("DASHBOARD_SECRET_KEY") or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SECURE=True, SESSION_COOKIE_SAMESITE="Lax")
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
SSO_SECRET = os.getenv("IW_SESSION_SECRET") or os.getenv("DASHBOARD_SECRET_KEY") or ""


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


def make_branded_qr(payload, foreground, background, transparency=0):
    """Create a clean, branded QR image without generated artwork."""
    dark = hex_rgb(foreground)
    light = (255, 255, 255)
    qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_H, box_size=1, border=0)
    qr.add_data(payload)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    n = len(matrix)
    module = max(12, min(24, 1200 // (n + 10)))
    quiet = module * 5
    qr_size = n * module
    outer = 42
    footer_gap, footer_text_height, dashboard_size = 0, 0, 260
    width = qr_size + quiet * 2 + outer * 2
    qr_top = outer + quiet
    footer_y = qr_top + qr_size + quiet + footer_gap
    height = footer_y + dashboard_size + 18
    canvas = Image.new("RGBA", (width, height), (255, 255, 255, 255))
    draw = ImageDraw.Draw(canvas, "RGBA")
    card = (outer + quiet - 16, qr_top - 16, outer + quiet + qr_size + 16, qr_top + qr_size + quiet + 16)
    draw.rectangle(card, fill=(255, 255, 255, 255))
    footer_panel = (outer - 2, footer_y - 8, width - outer + 2, height - 12)
    draw.rectangle(footer_panel, fill=(255, 255, 255, 255))
    x0, y0 = outer + quiet, qr_top
    finder = lambda x, y: (x < 7 and y < 7) or (x >= n - 7 and y < 7) or (x < 7 and y >= n - 7)
    for y, row in enumerate(matrix):
        for x, bit in enumerate(row):
            if bit:
                x1, y1 = x0 + x * module, y0 + y * module
                if finder(x, y):
                    draw.rectangle((x1, y1, x1 + module - 1, y1 + module - 1), fill=(*dark, 255))
                else:
                    draw.rounded_rectangle((x1, y1, x1 + module - 1, y1 + module - 1), radius=module // 8, fill=dark)
    # No footer text: show only the two QR codes.
    dashboard = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=4, border=3)
    dashboard.add_data("https://ironwolf-bot.up.railway.app/")
    dashboard.make(fit=True)
    mini = dashboard.make_image(fill_color=(0, 0, 0), back_color=(255, 255, 255)).convert("RGB")
    mini = mini.resize((dashboard_size, dashboard_size), Image.Resampling.NEAREST)
    canvas.paste(mini, ((width - dashboard_size) // 2, footer_y))
    # Make white portions transparent while keeping black QR modules and lettering opaque.
    opacity = max(0, min(100, int(transparency)))
    white_alpha = int(255 * (100 - opacity) / 100)
    pixels = canvas.load()
    for py in range(height):
        for px in range(width):
            red, green, blue, alpha = pixels[px, py]
            if red >= 245 and green >= 245 and blue >= 245:
                pixels[px, py] = (red, green, blue, min(alpha, white_alpha))
    return canvas


def _send_site_analytics(site, path, visitor_id, secret):
    try:
        body = json.dumps({"site": site, "path": path, "visitor_id": visitor_id}).encode("utf-8")
        req = urllib.request.Request(
            os.getenv("SITE_ANALYTICS_URL", "https://ironwolf-bot.up.railway.app/api/site-analytics/track"),
            data=body,
            headers={"Content-Type": "application/json", "X-IronWolf-Analytics-Key": secret},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2):
            pass
    except Exception:
        app.logger.debug("Website analytics forwarding failed", exc_info=True)


@app.before_request
def _prepare_site_analytics():
    if request.method == "GET" and request.path == "/":
        visitor_id = request.cookies.get("iw_site_visitor", "")
        if not re.fullmatch(r"[a-f0-9]{32}", visitor_id):
            visitor_id = secrets.token_hex(16)
            request.environ["iw_site_new_visitor"] = "1"
        request.environ["iw_site_visitor_id"] = visitor_id


@app.after_request
def _inject_ironwolf_site_switcher(response):
    if response.mimetype == "text/html" and response.status_code < 400:
        try:
            page = response.get_data(as_text=True)
            if "id=\"iwSiteSwitch\"" not in page and "</body>" in page:
                page = page.replace("</body>", "<style id=\"ironwolf-site-switcher\">#iwSiteSwitch{position:fixed;right:20px;bottom:20px;z-index:99999;font:600 14px/1.4 system-ui,sans-serif}#iwSiteSwitch>summary{list-style:none;cursor:pointer;background:#172536;color:#f5f2e9;border:1px solid #c99d50;border-radius:999px;padding:12px 17px;box-shadow:0 8px 28px #0008}#iwSiteSwitch>summary::-webkit-details-marker{display:none}#iwSiteSwitch[open]>summary{border-radius:16px 16px 0 0}#iwSiteSwitch .iw-sites{position:absolute;right:0;bottom:100%;width:220px;padding:9px;background:#111b29;border:1px solid #c99d50;border-radius:15px 15px 0 15px;box-shadow:0 8px 28px #0008;display:grid;gap:5px}#iwSiteSwitch .iw-sites a{display:block;color:#f5f2e9;text-decoration:none;padding:11px 12px;border-radius:9px}#iwSiteSwitch .iw-sites a:hover{background:#ffffff15;color:#f2c975}@media(max-width:600px){#iwSiteSwitch{right:12px;bottom:12px}#iwSiteSwitch>summary{padding:10px 14px}}</style><details id=\"iwSiteSwitch\"><summary>🌐 IronWolf-Websites</summary><nav class=\"iw-sites\" aria-label=\"IronWolf-Websites\"><a href=\"https://ironwolf-bot.up.railway.app/\">🐺 Dashboard</a><a href=\"https://ironwolf-qrcode.up.railway.app/\">▦ QR-Code</a><a href=\"https://ironwolf-draw-tool.up.railway.app/\">🎨 Creative Studio</a><a href=\"https://ironwolf-giveaway.up.railway.app/\">🎡 Glücksrad & Kalender</a></nav></details>" + "</body>", 1)
                response.set_data(page)
        except Exception as exc:
            app.logger.warning("Site switcher injection failed: %s", type(exc).__name__)
    return response


@app.after_request
def _record_site_analytics(response):
    if request.method == "GET" and request.path == "/":
        visitor_id = request.environ.get("iw_site_visitor_id")
        if visitor_id:
            if request.environ.get("iw_site_new_visitor") == "1":
                response.set_cookie(
                    "iw_site_visitor", visitor_id, max_age=60 * 60 * 24 * 365,
                    httponly=True, secure=True, samesite="Lax", path="/",
                )
            secret = os.getenv("SITE_ANALYTICS_SECRET", "")
            if secret:
                threading.Thread(
                    target=_send_site_analytics,
                    args=("qr", request.path, visitor_id, secret),
                    daemon=True,
                ).start()
    return response


def _verify_sso_ticket(ticket):
    try:
        if not SSO_SECRET or not ticket or "." not in ticket:
            return None
        payload, signature = ticket.rsplit(".", 1)
        expected = hmac.new(SSO_SECRET.encode("utf-8"), payload.encode("ascii"), hashlib.sha256).digest()
        supplied = base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4))
        if not hmac.compare_digest(expected, supplied):
            return None
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if data.get("aud") != request.host.split(":")[0] or int(data.get("exp", 0)) <= int(time.time()) or not data.get("sub"):
            return None
        return data
    except (ValueError, TypeError, KeyError):
        return None


@app.get("/auth/login")
def auth_login():
    dashboard = os.getenv("DASHBOARD_PUBLIC_URL", "https://ironwolf-bot.up.railway.app").rstrip("/")
    return_url = "https://ironwolf-qrcode.up.railway.app/auth/sso-callback"
    return redirect(dashboard + "/sso/authorize?" + urlencode({"return": return_url}))


@app.get("/auth/sso-callback")
def auth_sso_callback():
    ticket = _verify_sso_ticket(request.args.get("ticket", ""))
    if not ticket:
        return "IronWolf-Anmeldung ungültig oder abgelaufen. Bitte erneut anmelden.", 400
    session["user"] = {"id": str(ticket["sub"]), "username": str(ticket.get("username") or "Discord user")}
    session["guilds"] = ticket.get("guilds", [])
    return redirect("/")


@app.get("/auth/logout")
def auth_logout():
    session.clear()
    return redirect("/")


@app.get("/api/me")
def api_me():
    return jsonify(user=session.get("user"))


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
        image = make_branded_qr(payload, "#000000", "#FFFFFF", int(data.get("transparency", 0)))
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
