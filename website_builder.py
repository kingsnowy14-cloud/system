"""Independent IronWolf Website Builder service.

Run as its own Railway service: python website_builder.py
The editor stores structured content only; user-submitted code is never executed.
"""
import html
import base64
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlencode

import requests
from flask import Flask, abort, redirect, render_template_string, request, session, url_for, jsonify, send_from_directory
from waitress import serve

APP_NAME = "IronWolf Website Builder"
DISCORD_API = "https://discord.com/api/v10"
BOT_API = os.getenv("IRONWOLF_BOT_API_URL", "https://ironwolf-bot.up.railway.app").rstrip("/")
BOT_TOKEN = os.getenv("WEBSITE_BUILDER_API_TOKEN", "")
CLIENT_ID = os.getenv("WEBSITE_BUILDER_CLIENT_ID", "")
CLIENT_SECRET = os.getenv("WEBSITE_BUILDER_CLIENT_SECRET", "")
GEMINI_API_KEY = os.getenv("WEBSITE_BUILDER_GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("WEBSITE_BUILDER_GEMINI_MODEL", "gemini-2.0-flash")
REDIRECT_URI = os.getenv("WEBSITE_BUILDER_REDIRECT_URI", "")
DATA_DIR = Path(os.getenv("WEBSITE_BUILDER_DATA_DIR", "/data"))
if not DATA_DIR.exists():
    DATA_DIR = Path(__file__).resolve().parent / "instance"
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "website_builder.sqlite3"
UPLOAD_DIR = DATA_DIR / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
CHUNK_DIR = UPLOAD_DIR / ".chunks"
CHUNK_DIR.mkdir(parents=True, exist_ok=True)
MAX_IMAGE_BYTES = 500 * 1024 * 1024
UPLOAD_CHUNK_BYTES = 8 * 1024 * 1024

app = Flask("ironwolf_website_builder")
app.secret_key = os.getenv("WEBSITE_BUILDER_SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=True,
    PERMANENT_SESSION_LIFETIME=timedelta(days=14),
    MAX_CONTENT_LENGTH=10 * 1024 * 1024,
)

BASE_STYLE = """
:root{color-scheme:dark;--bg:#070a12;--panel:rgba(15,22,36,.78);--panel2:#111c30;--line:rgba(148,177,220,.17);--gold:#8b7cff;--cyan:#49e5ff;--muted:#a3b2c9;--text:#f4f7ff;--glow:0 0 42px rgba(89,113,255,.16)}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;min-height:100vh;background:radial-gradient(ellipse at 12% -8%,rgba(75,95,190,.30),transparent 36%),radial-gradient(ellipse at 92% 18%,rgba(0,211,235,.12),transparent 30%),linear-gradient(145deg,#070a12 0%,#0a1020 52%,#080b14 100%);color:var(--text);font:15px/1.65 Inter,ui-sans-serif,system-ui,-apple-system,Segoe UI,sans-serif;letter-spacing:.01em}
body:before{content:"";position:fixed;inset:0;pointer-events:none;opacity:.18;background-image:linear-gradient(rgba(139,160,210,.08) 1px,transparent 1px),linear-gradient(90deg,rgba(139,160,210,.08) 1px,transparent 1px);background-size:48px 48px;mask-image:linear-gradient(to bottom,black,transparent 78%);z-index:-1}
a{color:#8cecff;text-decoration:none;transition:color .2s ease}a:hover{color:#fff;text-decoration:none}
.wrap{max-width:1220px;margin:auto;padding:34px 26px 70px}
nav{display:flex;justify-content:space-between;align-items:center;gap:16px;margin-bottom:48px;padding:13px 17px;border:1px solid var(--line);border-radius:16px;background:rgba(8,13,24,.68);backdrop-filter:blur(18px);box-shadow:0 12px 40px #0003}
.brand{font-size:.88rem;font-weight:900;letter-spacing:.14em;color:#f5f7ff}.brand span{color:var(--cyan);text-shadow:0 0 18px #49e5ff88}
h1{font-size:clamp(2.4rem,6vw,5rem);line-height:1.02;letter-spacing:-.055em;margin:14px 0 20px;font-weight:850}h2{font-size:1.25rem;letter-spacing:-.025em;margin:0 0 12px;color:#f2f6ff}p{color:var(--muted);margin:8px 0 16px}
.hero{padding:65px 0 54px;max-width:900px}.eyebrow{display:inline-flex;align-items:center;gap:9px;color:#7ceaff;font-size:.72rem;letter-spacing:.22em;text-transform:uppercase;font-weight:850}.eyebrow:before{content:"";width:22px;height:1px;background:linear-gradient(90deg,var(--cyan),var(--gold));box-shadow:0 0 12px var(--cyan)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(265px,1fr));gap:18px;align-items:start}
.card{position:relative;overflow:hidden;background:linear-gradient(145deg,rgba(20,31,51,.88),rgba(10,16,29,.88));border:1px solid var(--line);border-radius:20px;padding:25px;margin:14px 0;box-shadow:var(--glow),0 18px 55px #0003;backdrop-filter:blur(14px);transition:transform .22s ease,border-color .22s ease,box-shadow .22s ease}
.card:before{content:"";position:absolute;inset:0 0 auto;height:1px;background:linear-gradient(90deg,transparent,rgba(104,226,255,.55),rgba(139,124,255,.45),transparent);pointer-events:none}
a.card{display:block;color:inherit}a.card:hover,.card:hover{border-color:rgba(111,216,255,.36);box-shadow:0 0 48px rgba(74,133,255,.18),0 22px 65px #0005;transform:translateY(-2px)}
label{display:block;color:#d9e5fa;font-size:.88rem;font-weight:700;margin:15px 0 7px}
input,textarea,select{width:100%;background:rgba(5,10,20,.78);border:1px solid rgba(140,169,215,.24);border-radius:12px;padding:13px 14px;color:var(--text);font:inherit;outline:none;transition:border-color .2s ease,box-shadow .2s ease,background .2s ease}
input:focus,textarea:focus,select:focus{border-color:rgba(73,229,255,.75);box-shadow:0 0 0 3px rgba(73,229,255,.10),0 0 24px rgba(73,229,255,.08);background:#091322}
input[type=color]{height:48px;padding:5px;max-width:100px;cursor:pointer}textarea{min-height:130px;resize:vertical}
button,.button{display:inline-flex;align-items:center;justify-content:center;gap:9px;border:1px solid rgba(131,229,255,.35);border-radius:12px;padding:12px 19px;background:linear-gradient(110deg,#58dff4,#8b7cff 78%);color:#07111d;font-weight:850;letter-spacing:.015em;cursor:pointer;margin:9px 8px 0 0;box-shadow:0 8px 26px rgba(74,161,255,.2);transition:transform .2s ease,filter .2s ease,box-shadow .2s ease}
button:hover,.button:hover{filter:brightness(1.12);transform:translateY(-1px);box-shadow:0 12px 32px rgba(74,161,255,.3);color:#06101c}
.secondary{background:rgba(26,39,62,.86);color:#dceaff;border:1px solid rgba(145,178,225,.24);box-shadow:none}.secondary:hover{color:white;border-color:rgba(73,229,255,.5)}
.muted{color:var(--muted)}.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}.pill{display:inline-block;padding:5px 11px;border:1px solid rgba(73,229,255,.24);border-radius:999px;background:rgba(73,229,255,.08);color:#9ceeff;font-size:.78rem;font-weight:750}
.small{font-size:.88rem}.danger{color:#ff9999}
.site{--site-accent:#8b7cff;max-width:1040px;margin:34px auto}.site-hero{position:relative;overflow:hidden;padding:clamp(55px,9vw,110px) 28px;text-align:center;border-radius:28px;background:radial-gradient(ellipse at 50% 0%,color-mix(in srgb,var(--site-accent) 28%,transparent),transparent 58%),linear-gradient(135deg,#18243b,#0a1020 70%);border:1px solid rgba(160,184,230,.2);box-shadow:0 25px 90px #0005}
.site-hero:after{content:"";position:absolute;inset:12px;border:1px solid rgba(255,255,255,.055);border-radius:20px;pointer-events:none}
.site-hero h1{max-width:900px;margin:18px auto;font-size:clamp(2.5rem,7vw,5.6rem);background:linear-gradient(100deg,#fff 15%,#b5f5ff 55%,#c4b9ff);background-clip:text;-webkit-background-clip:text;color:transparent}
.site-hero p{max-width:680px;margin:14px auto 24px;font-size:1.08rem}
.site-hero .eyebrow{color:var(--site-accent)}
.site-content{max-width:780px;margin:30px auto;white-space:pre-wrap}
.site>.card{margin:26px 0;padding:clamp(24px,4vw,46px);border-top:2px solid var(--site-accent);min-height:0;display:flex;flex-direction:column;justify-content:center}
.site>.card h2{font-size:clamp(1.35rem,3vw,2rem);line-height:1.18}.site>.card p{font-size:1.02rem;line-height:1.8;max-width:68ch}.site>.card img{width:100%;max-height:460px;object-fit:cover;border-radius:18px;margin:18px 0}.site>.card[data-section-type="feature"]{background:linear-gradient(135deg,rgba(25,39,62,.94),rgba(9,16,30,.94));border:1px solid rgba(160,184,230,.16);border-top:3px solid var(--site-accent)}.site>.card[data-section-type="text"]{background:rgba(11,18,31,.7);border:1px solid rgba(160,184,230,.12);border-left:3px solid var(--site-accent)}
.footer{border-top:1px solid var(--line);margin-top:60px;padding-top:20px;color:var(--muted);text-align:center;font-size:.82rem}
@media(max-width:650px){.wrap{padding:18px 14px 45px}nav{align-items:flex-start;margin-bottom:30px;padding:12px}.hero{padding:32px 0}.card{padding:20px;border-radius:16px}.site{margin:18px auto}.site-hero{border-radius:20px}}

/* IronWolf Studio visual refinement */
::selection{background:rgba(73,229,255,.28);color:#fff}
:focus-visible{outline:2px solid var(--cyan);outline-offset:3px}
button:disabled{opacity:.45;cursor:not-allowed;transform:none;filter:none}
hr{border:0;border-top:1px solid var(--line)}
.studio-panel{background:linear-gradient(160deg,rgba(17,27,46,.98),rgba(8,14,26,.98));border-color:rgba(144,178,225,.2);box-shadow:0 18px 50px #0004}
.studio-panel .eyebrow{font-size:.65rem}
.studio-panel label{margin:12px 0 6px}
.studio-panel input,.studio-panel textarea,.studio-panel select{border-radius:10px;background:rgba(4,9,18,.8)}
.studio-panel button{border-radius:10px}
.preview-wrap{box-shadow:0 18px 55px #0005}
.preview-bar{letter-spacing:.04em}
#ai-chat .card{border-radius:13px;border-color:rgba(73,229,255,.14);background:rgba(14,25,42,.92)}
#ai-status{min-height:22px}
#page-tabs .card{border-radius:11px;background:rgba(255,255,255,.025)}
#page-tabs button{min-height:34px;padding:7px 10px;margin:0;font-size:.78rem}
#section-list .card{background:rgba(255,255,255,.025);border-radius:12px}
#section-list button{min-width:36px;padding:8px 11px}
.template-card{border-radius:22px}
.site{padding:0 14px 20px}
.site-hero{min-height:360px;display:flex;flex-direction:column;justify-content:center;align-items:center}
.site>.card{border-radius:22px;box-shadow:0 18px 55px #0003}
.site>.card h2{letter-spacing:-.04em}
.site>.card p{max-width:760px}
.site-hero .button{margin-top:12px;padding:14px 24px;border-radius:999px}
.footer a:hover{text-decoration:underline}
@media(max-width:680px){
  h1{font-size:clamp(2rem,11vw,3.4rem)}
  .studio-panel{padding:14px}
  .preview-bar{font-size:.68rem;padding:0 9px}
  .site-hero{min-height:300px;padding:48px 18px}
  .site>.card{padding:22px}
}

@media(prefers-reduced-motion:reduce){*,*:before,*:after{scroll-behavior:auto!important;transition:none!important}}
"""

@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()

def init_db():
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS projects(
            id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id TEXT NOT NULL, owner_id TEXT NOT NULL,
            name TEXT NOT NULL, slug TEXT NOT NULL UNIQUE, prompt TEXT DEFAULT '',
            title TEXT NOT NULL, subtitle TEXT DEFAULT '', body TEXT DEFAULT '', button_text TEXT DEFAULT '',
            button_url TEXT DEFAULT '', accent TEXT DEFAULT '#e5b94f', published INTEGER DEFAULT 0,
            created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)""")
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(projects)").fetchall()}
        if "sections_json" not in columns:
            conn.execute("ALTER TABLE projects ADD COLUMN sections_json TEXT NOT NULL DEFAULT '[]'")
        if "background_url" not in columns:
            conn.execute("ALTER TABLE projects ADD COLUMN background_url TEXT NOT NULL DEFAULT ''")
        if "background_color" not in columns:
            conn.execute("ALTER TABLE projects ADD COLUMN background_color TEXT NOT NULL DEFAULT '#0b1020'")
        if "brand_url" not in columns:
            conn.execute("ALTER TABLE projects ADD COLUMN brand_url TEXT NOT NULL DEFAULT 'https://ironwolf-bot.up.railway.app'")
        if "pages_json" not in columns:
            conn.execute("ALTER TABLE projects ADD COLUMN pages_json TEXT NOT NULL DEFAULT '[]'")
        conn.execute("""CREATE TABLE IF NOT EXISTS shared_templates(
            id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id TEXT NOT NULL, owner_name TEXT NOT NULL,
            name TEXT NOT NULL, description TEXT DEFAULT '', data_json TEXT NOT NULL,
            created_at INTEGER NOT NULL, uses INTEGER NOT NULL DEFAULT 0)""")

def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]

def check_csrf():
    if not secrets.compare_digest(request.form.get("csrf", ""), session.get("csrf", "")):
        abort(400, "Ungültige Formularanfrage. Bitte lade die Seite neu.")

def shell(content, title="IronWolf Website Builder"):
    return render_template_string("""<!doctype html><html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#090b10"><title>{{ title }}</title><style>{{ style|safe }}</style></head><body><div class="wrap"><nav><a class="brand" href="/"><span>IRON</span>WOLF · WEB BUILDER</a>{% if user %}<div class="row"><span class="muted small">{{ user }}</span><form method="post" action="/logout"><input type="hidden" name="csrf" value="{{ csrf }}"><button class="secondary">Abmelden</button></form></div>{% endif %}</nav>{{ content|safe }}</div></body></html>""", title=title, style=BASE_STYLE, content=content, user=session.get("username"), csrf=csrf_token())

def public_shell(content, title="Website"):
    return render_template_string("""<!doctype html><html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#090b10"><title>{{ title }}</title><style>{{ style|safe }}</style></head><body><main class="wrap" style="max-width:1180px;padding-top:22px">{{ content|safe }}</main></body></html>""", title=title, style=BASE_STYLE, content=content)

def require_login():
    if not session.get("user_id"):
        return redirect(url_for("login"))
    return None

def bot_guild_ids():
    if not BOT_TOKEN:
        raise RuntimeError("WEBSITE_BUILDER_API_TOKEN ist nicht konfiguriert.")
    response = requests.get(BOT_API + "/internal/website-builder/guilds",
        headers={"Authorization": "Bearer " + BOT_TOKEN}, timeout=8)
    response.raise_for_status()
    return {str(value) for value in response.json().get("guild_ids", [])}

def managed_guilds(access_token):
    response = requests.get(DISCORD_API + "/users/@me/guilds",
        headers={"Authorization": "Bearer " + access_token}, timeout=10)
    response.raise_for_status()
    bot_ids = bot_guild_ids()
    result = []
    for guild in response.json():
        try:
            perms = int(guild.get("permissions", "0"))
        except (TypeError, ValueError):
            perms = 0
        if str(guild.get("id")) in bot_ids and (perms & 0x8 or perms & 0x20):
            result.append(guild)
    return result

def project_for(project_id):
    with db() as conn:
        row = conn.execute("SELECT * FROM projects WHERE id=? AND guild_id=? AND owner_id=?",
            (project_id, session.get("guild_id"), session.get("user_id"))).fetchone()
    if row is None:
        abort(404)
    return row

def generate_site_content(prompt, name, image_urls=None):
    """Use Gemini to draft structured website copy; never execute generated code."""
    if not GEMINI_API_KEY:
        return {}
    instruction = ("You are the ONLY website editor inside IronWolf Studios. Users cannot manually move, resize, edit blocks or add links. Use uploaded images intelligently: choose the best image for each section, crop and size them responsively, and integrate them naturally. Never create external links or buttons with URLs. You are the precise editing assistant inside IronWolf Studios. Return ONLY valid JSON with keys assistant_message, title, subtitle, body, button_text, button_url, accent, sections. assistant_message is a natural, friendly German chat reply to the user: briefly acknowledge the request, explain what you changed or ask one clear follow-up if no website change was requested. Do not claim changes that were not made. Do not return HTML, CSS, JS, code or markdown. sections must be an array of objects with keys type, heading, text, image_url, button_text, button_url, transparency; type must be text, image, feature or button. Preserve each section transparency value exactly unless the user asks to change it. Follow the users instruction literally and make only the changes requested. IMPORTANT: preserve every existing field, section, order, text, color, link and image unless the user explicitly asks to change it. Never replace the whole design for a small change. If the user asks for a full redesign, then redesign the complete page. If the user asks to add something, keep all existing content and add it. Use concise, high-quality German copy. Keep existing image_url values unchanged unless asked to change images; never invent image URLs. Keep button_url unchanged unless asked to change it; never invent links. accent must be a six-digit hex color. Project name: " + name[:80] + ". Current website/page and exact user instruction: " + prompt[:7000])
    try:
        parts = [{"text": instruction}]
        for image_url in (image_urls or [])[:10]:
            filename = Path(str(image_url).split("?", 1)[0]).name
            image_path = (UPLOAD_DIR / filename).resolve()
            if image_path.parent != UPLOAD_DIR.resolve() or not image_path.is_file():
                continue
            raw_image = image_path.read_bytes()
            if len(raw_image) > 12 * 1024 * 1024:
                continue
            mime = {".png":"image/png", ".jpg":"image/jpeg", ".jpeg":"image/jpeg", ".webp":"image/webp"}.get(image_path.suffix.lower())
            if mime:
                parts.append({"inlineData": {"mimeType": mime, "data": base64.b64encode(raw_image).decode("ascii")}})
        # Prefer the configured model, but automatically fall back when an older
        # model name has been retired by the Gemini API.
        response = None
        attempted_models = list(dict.fromkeys([GEMINI_MODEL, "gemini-2.5-flash"]))
        last_model_error = None
        for model_name in attempted_models:
            candidate_response = requests.post(
                "https://generativelanguage.googleapis.com/v1beta/models/" + model_name + ":generateContent",
                params={"key": GEMINI_API_KEY},
                json={"contents": [{"parts": parts}], "generationConfig": {"responseMimeType": "application/json", "temperature": 0.65}},
                timeout=90)
            if candidate_response.status_code in (400, 404) and model_name != attempted_models[-1]:
                last_model_error = candidate_response.text[:500]
                continue
            candidate_response.raise_for_status()
            response = candidate_response
            break
        if response is None:
            raise RuntimeError("Kein verfügbares Gemini-Modell: " + str(last_model_error or "unbekannter Modellfehler"))
        payload = response.json()
        candidates = payload.get("candidates") or []
        if not candidates:
            feedback = payload.get("promptFeedback") or {}
            raise ValueError("Gemini hat keine Antwort geliefert: " + str(feedback.get("blockReason") or payload.get("error", "keine Kandidaten"))[:300])
        response_parts = candidates[0].get("content", {}).get("parts", [])
        raw = next((part.get("text") for part in response_parts if part.get("text")), "")
        if not raw:
            raise ValueError("Gemini-Antwort enthielt keinen Text.")
        value = json.loads(raw)
        if not isinstance(value, dict): return {}
        accent = str(value.get("accent", ""))
        sections = []
        for item in value.get("sections", [])[:8]:
            if not isinstance(item, dict): continue
            kind = item.get("type", "text")
            if kind not in ("text", "image", "feature", "button"): kind = "text"
            image_url = str(item.get("image_url") or "")[:1000]
            if not image_url.startswith(("https://", "/uploads/")): image_url = ""
            button_url = str(item.get("button_url") or "")[:500]
            if not button_url.startswith(("https://", "http://")): button_url = ""
            try: transparency = max(0, min(100, int(item.get("transparency", 100) if item.get("transparency") is not None else 100)))
            except (TypeError, ValueError): transparency = 0
            sections.append({"type": kind, "heading": str(item.get("heading") or "")[:120],
                "text": str(item.get("text") or "")[:3000], "image_url": image_url,
                "button_text": str(item.get("button_text") or "")[:50], "button_url": button_url,
                "transparency": transparency})
        return {"assistant_message": str(value.get("assistant_message") or "Ich habe deine Anweisung verarbeitet und die Website aktualisiert.")[:1200], "title": str(value.get("title") or name)[:100], "subtitle": str(value.get("subtitle") or "")[:220],
            "body": str(value.get("body") or "")[:12000], "button_text": str(value.get("button_text") or "")[:50],
            "button_url": str(value.get("button_url") or "")[:500], "accent": accent if re.fullmatch(r"#[0-9a-fA-F]{6}", accent) else "#e5b94f",
            "sections": sections}
    except (requests.RequestException, ValueError, KeyError, TypeError, IndexError, RuntimeError) as exc:
        detail = ""
        if isinstance(exc, requests.HTTPError) and exc.response is not None:
            detail = " HTTP " + str(exc.response.status_code) + ": " + exc.response.text[:500]
        print("[WEBSITE BUILDER] AI draft unavailable: " + type(exc).__name__ + ": " + str(exc)[:500] + detail, flush=True)
        return {}

def slugify(value):
    value = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return (value[:48] or "meine-website") + "-" + secrets.token_hex(3)

def editor_page(project, message=""):
    csrf = csrf_token()
    published = bool(project["published"])
    public_url = request.url_root.rstrip("/") + url_for("published_site", slug=project["slug"]) if published else ""
    content = f"""
    <style>
    body{{overflow:hidden}}.wrap{{width:100%;max-width:none;margin:0;padding:12px 18px 18px}}
    body>.wrap>nav{{display:none!important}}
    .studio{{display:grid;grid-template-columns:minmax(290px,360px) minmax(0,1fr);gap:14px;height:calc(100vh - 150px);min-height:620px}}.studio>aside:first-child{{display:block!important;max-height:100%;}}.studio>.inspector{{display:none!important}}.studio>.preview-wrap{{grid-column:2;min-height:0}}#add-page,#page-tabs,.save-template-details{{display:none!important}}.preview-wrap{{box-shadow:0 18px 55px #0005}}@media(max-width:680px){{body{{overflow:auto}}.studio{{height:calc(100vh - 190px);min-height:580px}}.preview-wrap{{height:100%;min-height:580px}}}}
    .studio-panel{{background:rgba(12,19,33,.97);border:1px solid var(--line);border-radius:16px;padding:16px;min-width:0;min-height:0;overflow:auto;box-shadow:var(--glow)}}
    .studio-panel h2{{font-size:1rem;margin:0 0 10px}}.studio-panel textarea{{min-height:110px}}.studio-panel{{backdrop-filter:blur(18px)}}.studio-panel label{{display:block;margin:10px 0 5px;font-size:.78rem;color:#b9c9df;font-weight:700}}.studio-panel input:not([type=color]):not([type=file]),.studio-panel textarea,.studio-panel select{{width:100%;border-radius:11px;padding:10px 12px;background:rgba(5,12,24,.82);border:1px solid rgba(150,180,220,.2)}}.studio-panel button{{border-radius:11px;min-height:38px}}.save-template-details{{margin:0 0 12px;padding:10px 14px;border:1px solid var(--line);border-radius:12px;background:rgba(12,19,33,.72)}}.save-template-details summary{{cursor:pointer;font-weight:750;color:#c7d7ed}}.save-template-details[open] .save-template-form{{margin-top:12px}}.studio-panel .tiny{{line-height:1.55}}
    .preview-wrap{{background:#e5eaf2;border-radius:16px;overflow:hidden;min-height:0;display:flex;flex-direction:column;border:1px solid var(--line)}}
    .preview-bar{{height:42px;flex:0 0 42px;background:#111a2b;color:#b8c8df;display:flex;align-items:center;justify-content:space-between;padding:0 14px;font-size:.78rem}}
     .preview-frame{{width:100%;height:100%;flex:1;min-height:0;border:0;background:white}}
    .page-toolbar{{position:sticky;top:8px;z-index:40;display:flex;align-items:center;justify-content:flex-end;gap:14px;margin:0 0 12px;padding:10px 14px;flex-wrap:wrap;background:rgba(12,19,33,.96);backdrop-filter:blur(16px)}}.page-toolbar-label{{margin-right:auto}}.page-toolbar-label p{{margin:2px 0 0}}
    .page-toolbar p{{margin:2px 0 0}}.page-tabs-top{{display:flex;gap:7px;flex-wrap:wrap;align-items:center;justify-content:flex-end;margin-left:auto}}
    .page-tabs-top button{{margin:0;padding:8px 13px;border-radius:999px;white-space:nowrap}}
    .page-tabs-top button.active{{background:linear-gradient(120deg,#49e5ff,#9d8bff);color:#071321;border:0;font-weight:850}}
    .page-tabs-top{{display:flex;gap:6px;flex-wrap:nowrap;align-items:center;justify-content:flex-end;margin-left:auto;min-width:0;max-width:70%;overflow-x:auto}}.page-tabs-top button{{margin:0;padding:6px 10px;border-radius:999px;white-space:nowrap;font-size:.72rem;flex:0 0 auto}}.preview-bar{{height:auto;min-height:48px;flex:0 0 auto;gap:8px}}.inspector{{max-height:none}}.inspector input,.inspector textarea{{font-size:.86rem;padding:10px}}
    .tiny{{font-size:.75rem;color:var(--muted)}}.upload-label{{display:block;border:1px dashed rgba(73,229,255,.4);padding:10px;border-radius:10px;text-align:center;cursor:pointer;color:#a8eefa;font-size:.82rem}}
     .upload-label input{{display:none}}
    .page-toolbar{{display:flex;align-items:center;justify-content:space-between;gap:14px;margin:0 0 12px;padding:10px 14px;flex-wrap:wrap}}.page-toolbar p{{margin:2px 0 0}}.page-tabs-top{{display:flex;gap:7px;flex-wrap:wrap;align-items:center}}.page-tabs-top button{{margin:0;padding:8px 13px;border-radius:999px;white-space:nowrap}}.page-tabs-top button.active{{background:linear-gradient(120deg,#49e5ff,#9d8bff);color:#071321;border:0;font-weight:850}}.save-template-form{{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:0 0 12px}}.save-template-form input{{max-width:230px}}.save-template-form button{{margin:0}}.public-template-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));gap:16px;margin:18px 0 34px}}.public-template{{display:flex;flex-direction:column;gap:8px}}.public-template .tiny{{flex:1}}.public-template button{{width:100%}}.template-owner{{font-size:.72rem;color:var(--muted)}}
    @media(max-width:1050px){{body{{overflow:auto}}.wrap{{padding:12px}}.studio{{height:auto;grid-template-columns:minmax(260px,340px) minmax(0,2fr)}}.studio>aside:first-child{{max-height:78vh}}.preview-wrap{{min-height:70vh}}.preview-frame{{min-height:65vh}}}}
    @media(max-width:680px){{.studio{{grid-template-columns:1fr;height:auto}}.studio>aside:first-child{{max-height:none}}.preview-wrap{{min-height:65vh}}.preview-frame{{min-height:60vh}}}}
    </style>
    <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:16px">
      <div><div class="eyebrow">IRONWOLF STUDIO · WEBSITE-EDITOR</div><h1 style="font-size:1.6rem;margin:5px 0">{html.escape(project['name'])}</h1></div>
      <div class="row"><span class="pill">{'LIVE' if published else 'ENTWURF'}</span><a class="button secondary" href="/projects">Zurück</a><button type="submit" form="site-form">Änderungen speichern</button>
      <form method="post" action="/project/{project['id']}/publish"><input type="hidden" name="csrf" value="{csrf}"><button>{'Veröffentlichung aufheben' if published else 'Website veröffentlichen'}</button></form></div>
    </div>
    {f'<div class="card" style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:12px;border-color:#49e5ff66"><div><strong>Deine Website ist veröffentlicht!</strong><p class="tiny" style="margin:3px 0 0"><a href="{html.escape(public_url, quote=True)}" target="_blank" rel="noopener">{html.escape(public_url)}</a></p></div><div class="row"><button type="button" class="secondary" id="copy-public-url" data-url="{html.escape(public_url, quote=True)}">Link kopieren</button><a class="button" href="{html.escape(public_url, quote=True)}" target="_blank" rel="noopener">Website öffnen ↗</a></div></div>' if published else ''}
    {f'<div class="card">{html.escape(message)}</div>' if message else ''}
    <details class="save-template-details"><summary>Vorlage mit der Community teilen</summary><form class="save-template-form" method="post" action="/project/{project['id']}/template-save"><input type="hidden" name="csrf" value="{csrf}"><input name="template_name" maxlength="70" placeholder="Name deiner Vorlage" required><input name="template_description" maxlength="180" placeholder="Kurze Beschreibung"><button class="secondary" type="submit">Als öffentliche Vorlage teilen</button><span class="tiny">Bitte vorher deine Änderungen speichern.</span></form>
    </details><form id="site-form" method="post" action="/project/{project['id']}/save">
    <input type="hidden" name="csrf" value="{csrf}">
    <input type="hidden" name="sections_json" id="sections-json" value="{html.escape(project['sections_json'] or '[]', quote=True)}">
    <input type="hidden" name="pages_json" id="pages-json" value="{html.escape(project['pages_json'] or '[]', quote=True)}">
    <div class="studio">
      <aside class="studio-panel">
        <div class="eyebrow">DEIN KI-ASSISTENT</div><h2>Was soll ich ändern?</h2>
        <p class="tiny">Schreibe der IronWolf AI wie im Dashboard, was sie an deiner Website ändern soll. Die KI setzt deine Anweisungen um und aktualisiert die Vorschau. Lade bis zu 10 Bilder hoch – die KI wählt passende Stellen und optimiert Größe und Zuschnitt.</p>
        <div id="ai-chat" style="display:flex;flex-direction:column;gap:9px;max-height:34vh;overflow:auto;padding:8px 2px;margin:8px 0"><div class="card" style="padding:11px;margin:0"><strong>IronWolf AI</strong><p class="tiny" style="margin:4px 0 0">Hallo! Ich kann deine komplette Website gestalten. Sag mir einfach, was ich ändern oder neu erstellen soll.</p></div></div>
        <label class="upload-label" style="margin:10px 0">＋ Bis zu 10 Bilder hinzufügen<input type="file" id="ai-images" accept="image/png,image/jpeg,image/webp" multiple></label><div id="ai-image-list" class="tiny">Noch keine Bilder ausgewählt.</div><div id="ai-image-previews" style="display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:7px;margin:8px 0"></div><textarea id="ai-prompt" placeholder="Schreib mit der KI … z. B. Erstelle eine moderne Startseite mit Services und Kontaktbereich"></textarea>
        <button type="button" id="ai-apply" style="width:100%">✦ Nachricht an KI senden</button>
        <p id="ai-status" class="tiny">Enter zum Senden · Shift + Enter für neue Zeile.</p>
        <hr style="border-color:var(--line);opacity:.5;margin:16px 0">
        <h2>Seiten</h2><button type="button" class="secondary" id="add-page">＋ Seite hinzufügen</button><p class="tiny">Wechsle über die Seitenschaltflächen oben rechts direkt über der Vorschau.</p>
      </aside>
      <main class="preview-wrap"><div class="preview-bar"><span>VORSCHAU</span><div id="page-tabs" class="page-tabs-top" aria-label="Website-Seiten"></div><a href="/preview/{html.escape(project['slug'])}" target="_blank">Vollbild ↗</a></div>
        <iframe class="preview-frame" id="site-preview" src="/preview/{html.escape(project['slug'])}" title="Website Vorschau"></iframe></main>
      <aside class="studio-panel inspector">
        <div class="eyebrow">DESIGN & INHALT</div><h2>Deine Website</h2>
        <label>Titel</label><input name="title" maxlength="100" required value="{html.escape(project['title'], quote=True)}">
        <label>Untertitel</label><input name="subtitle" maxlength="220" value="{html.escape(project['subtitle'], quote=True)}">
        <label>Beschreibung</label><textarea name="body" maxlength="12000">{html.escape(project['body'])}</textarea>
        <label>Button-Text</label><input name="button_text" maxlength="50" value="{html.escape(project['button_text'], quote=True)}">
        <label>Button-Link</label><input name="button_url" maxlength="500" value="{html.escape(project['button_url'], quote=True)}" placeholder="https://…">
        <label>Akzentfarbe</label><input name="accent" type="color" value="{html.escape(project['accent'], quote=True)}">
        <hr style="border-color:var(--line);opacity:.5;margin:16px 0"><h2>Hintergrund</h2>
        <label>Hintergrundfarbe</label><input name="background_color" type="color" value="{html.escape(project['background_color'] or '#0b1020', quote=True)}">
        <label>Bild als Hintergrund</label><input name="background_url" id="background-url" value="{html.escape(project['background_url'] or '', quote=True)}" placeholder="https://…">
         <label class="upload-label">＋ Bild hochladen<input type="file" id="background-upload" accept="image/png,image/jpeg,image/webp"></label>
        <p class="tiny">PNG, JPG oder WebP · maximal 500 MB. Große Bilder werden in Teilen übertragen.</p>
        <hr style="border-color:var(--line);opacity:.5;margin:16px 0"><h2>Inhaltsblöcke</h2><p class="tiny">Füge Text- oder Bildblöcke hinzu, bearbeite Texte direkt, verschiebe Blöcke mit den Pfeilen oder per Ziehen und lösche nicht benötigte Blöcke.</p><div class="row" id="add-block-controls" style="gap:6px;margin:8px 0 12px;flex-wrap:wrap"><button type="button" class="secondary" data-add-block="text">＋ Text</button><button type="button" class="secondary" data-add-block="image">＋ Bild</button><button type="button" class="secondary" data-add-block="feature">＋ Abschnitt</button><button type="button" class="secondary" data-add-block="button">＋ Button</button></div><div id="section-list"></div>
        <button type="submit" style="width:100%">Änderungen speichern</button>
      </aside>
    </div></form>
    <script>
    (() => {{
      const form=document.getElementById('site-form'), field=document.getElementById('sections-json'), list=document.getElementById('section-list');
      let sections=[];try{{sections=JSON.parse(field.value||'[]')}}catch(e){{sections=[]}}
      function draw(){{list.replaceChildren();if(!sections.length){{const empty=document.createElement('p');empty.className='tiny';empty.textContent='Noch keine Inhaltsblöcke. Füge oben einen neuen Block hinzu.';list.append(empty)}}sections.forEach((s,i)=>{{
        const card=document.createElement('div');card.className='card';card.draggable=true;card.style.padding='12px';card.style.margin='9px 0';card.style.border='1px solid rgba(73,229,255,.2)';card.style.cursor='grab';card.addEventListener('dragstart',e=>{{e.dataTransfer.effectAllowed='move';e.dataTransfer.setData('text/plain',String(i));card.style.opacity='.45'}});card.addEventListener('dragend',()=>{{card.style.opacity='1'}});card.addEventListener('dragover',e=>{{e.preventDefault();e.dataTransfer.dropEffect='move'}});card.addEventListener('drop',e=>{{e.preventDefault();const from=Number(e.dataTransfer.getData('text/plain'));if(Number.isInteger(from)&&from>=0&&from<sections.length&&from!==i){{const moved=sections.splice(from,1)[0];sections.splice(i,0,moved);field.value=JSON.stringify(sections);draw()}}}});
        const type=document.createElement('select');[['text','Text'],['feature','Feature'],['image','Bild'],['button','Button']].forEach(([v,t])=>{{let o=document.createElement('option');o.value=v;o.textContent=t;type.append(o)}});type.value=s.type||'text';type.onchange=()=>{{s.type=type.value;draw()}};
        const h=document.createElement('input');h.placeholder='Überschrift';h.value=s.heading||'';h.oninput=()=>s.heading=h.value;
        const t=document.createElement('textarea');t.placeholder='Inhalt';t.value=s.text||'';t.oninput=()=>s.text=t.value;
        const im=document.createElement('input');im.placeholder='Bild-URL';im.value=s.image_url||'';im.hidden=type.value!=='image';im.oninput=()=>s.image_url=im.value;
        const bt=document.createElement('input');bt.placeholder='Button-Text';bt.value=s.button_text||'';bt.hidden=type.value!=='button';bt.oninput=()=>s.button_text=bt.value;
        const bu=document.createElement('input');bu.placeholder='Button-Link (https://…)';bu.value=s.button_url||'';bu.hidden=type.value!=='button';bu.oninput=()=>s.button_url=bu.value;
        const controls=document.createElement('div');controls.className='row';
        [['↑ Nach oben',()=>{{if(i>0){{[sections[i-1],sections[i]]=[sections[i],sections[i-1]];draw()}}}}],['↓ Nach unten',()=>{{if(i<sections.length-1){{[sections[i+1],sections[i]]=[sections[i],sections[i+1]];draw()}}}}],['× Löschen',()=>{{if(confirm('Diesen Inhaltsblock löschen?')){{sections.splice(i,1);draw()}}}}]].forEach(([txt,fn])=>{{let b=document.createElement('button');b.type='button';b.className='secondary';b.textContent=txt;b.onclick=fn;controls.append(b)}});
        card.append(type,h,t,im,bt,bu,controls);list.append(card);
      }})}}
      let pages=[];try{{pages=JSON.parse(document.getElementById('pages-json').value||'[]')}}catch(e){{pages=[]}}
      if(!pages.length)pages=[{{name:'Startseite',title:form.elements.title.value,subtitle:form.elements.subtitle.value,body:form.elements.body.value,sections:sections}}];let activePage=0;
      const pageTabs=document.getElementById('page-tabs');
      function syncPage(){{let p=pages[activePage];p.title=form.elements.title.value;p.subtitle=form.elements.subtitle.value;p.body=form.elements.body.value;p.sections=sections}}
      function loadPage(){{let p=pages[activePage];form.elements.title.value=p.title||'';form.elements.subtitle.value=p.subtitle||'';form.elements.body.value=p.body||'';sections=p.sections||[];field.value=JSON.stringify(sections);draw();document.getElementById('site-preview').src='/preview/{html.escape(project['slug'])}?page='+activePage}}
      function drawPages(){{pageTabs.replaceChildren();pageTabs.style.display='flex';pageTabs.style.flexDirection='row';pages.forEach((p,i)=>{{
        const row=document.createElement('div');row.className='card';row.style.cssText='display:flex;align-items:center;gap:4px;padding:0;margin:0;background:transparent;border:0;box-shadow:none';
        const select=document.createElement('button');select.type='button';select.className=i===activePage?'active':'secondary';select.textContent=(i===activePage?'● ':'')+(p.name||'Seite '+(i+1));select.style.cssText='flex:1;text-align:left;min-width:0';select.onclick=()=>{{syncPage();activePage=i;drawPages();loadPage()}};
        const rename=document.createElement('button');rename.type='button';rename.className='secondary';rename.textContent='✎';rename.title='Seite umbenennen';rename.onclick=()=>{{const name=prompt('Name der Seite:',p.name||'Seite');if(name&&name.trim()){{p.name=name.trim().slice(0,60);drawPages()}}}};
        const up=document.createElement('button');up.type='button';up.className='secondary';up.textContent='↑';up.disabled=i===0;up.onclick=()=>{{syncPage();[pages[i-1],pages[i]]=[pages[i],pages[i-1]];if(activePage===i)activePage=i-1;else if(activePage===i-1)activePage=i;drawPages()}};
        const down=document.createElement('button');down.type='button';down.className='secondary';down.textContent='↓';down.disabled=i===pages.length-1;down.onclick=()=>{{syncPage();[pages[i+1],pages[i]]=[pages[i],pages[i+1]];if(activePage===i)activePage=i+1;else if(activePage===i+1)activePage=i;drawPages()}};
        const del=document.createElement('button');del.type='button';del.className='secondary';del.textContent='×';del.title='Seite löschen';del.disabled=pages.length<=1;del.onclick=()=>{{if(pages.length<=1)return;if(!confirm('Seite „'+(p.name||'Seite')+'“ wirklich löschen?'))return;pages.splice(i,1);if(activePage>=pages.length)activePage=pages.length-1;else if(i<activePage)activePage--;drawPages();loadPage()}};
        row.append(select,rename,up,down,del);pageTabs.append(row);
      }})}}
      document.getElementById('add-page').onclick=()=>{{syncPage();if(pages.length>=20){{alert('Maximal 20 Seiten pro Website.');return}}let n=pages.length+1;pages.push({{name:'Seite '+n,title:'Neue Seite',subtitle:'',body:'',sections:[]}});activePage=pages.length-1;drawPages();loadPage()}};
      document.querySelectorAll('[data-add-block]').forEach(btn=>btn.onclick=()=>{{const kind=btn.dataset.addBlock;sections.push({{type:kind,heading:kind==='image'?'Neues Bild':kind==='button'?'Neuer Button':kind==='feature'?'Neuer Abschnitt':'Neuer Textblock',text:'Hier deinen Inhalt eingeben.',image_url:'',button_text:'Mehr erfahren',button_url:'',transparency:100}});field.value=JSON.stringify(sections);draw();document.getElementById('ai-status').textContent='Neuer Inhaltsblock hinzugefügt. Bearbeite ihn unten und speichere.';list.lastElementChild?.scrollIntoView({{behavior:'smooth',block:'nearest'}})}};
      form.onsubmit=()=>{{syncPage();field.value=JSON.stringify(sections);document.getElementById('pages-json').value=JSON.stringify(pages)}};drawPages();
      window.addEventListener('message',ev=>{{
        if(ev.origin!==window.location.origin||!ev.data)return;
        if(ev.data.type==='ironwolf-context-insert'){{const d=ev.data;sections.push({{type:d.kind==='button'?'button':(d.kind==='image'?'image':'text'),heading:d.kind==='button'?'Neuer Button':(d.kind==='image'?'Neues Bild':'Neuer Textbereich'),text:'Hier deinen Inhalt eingeben.',button_text:'Mehr erfahren',button_url:'',image_url:'',transparency:100}});field.value=JSON.stringify(sections);draw();document.getElementById('site-preview').src='/preview/{html.escape(project['slug'])}?page='+activePage;document.getElementById('ai-status').textContent='Element eingefügt. Bearbeite es rechts und speichere.';return}}
        if(ev.data.type==='ironwolf-block-action'){{const d=ev.data;let index=Number(d.index);if(d.action==='reorder'){{const from=Number(d.from),to=Number(d.to);if(from<0||to<0||from>=sections.length||to>=sections.length)return;const moved=sections.splice(from,1)[0];sections.splice(to,0,moved)}}else{{if(!Number.isInteger(index)||index<0||index>=sections.length)return;if(d.action==='delete')sections.splice(index,1);if(d.action==='move'){{const target=index+Number(d.direction||0);if(target>=0&&target<sections.length)[sections[index],sections[target]]=[sections[target],sections[index]]}}if(d.action==='transparency')sections[index].transparency=Math.max(0,Math.min(100,(Number(sections[index].transparency)||0)+Number(d.delta||0)));if(d.action==='set_transparency')sections[index].transparency=Math.max(0,Math.min(100,Number(d.value)||0));if(d.action==='set_height')sections[index].height=Math.max(100,Math.min(1600,Number(d.value)||100))}}field.value=JSON.stringify(sections);draw();document.getElementById('site-preview').src='/preview/{html.escape(project['slug'])}?page='+activePage;document.getElementById('ai-status').textContent='Block geändert. Bitte speichern.';return}}
        if(ev.data.type!=='ironwolf-inline-edit')return;
        const data=ev.data;
        if(typeof data.title==='string')form.elements.namedItem('title').value=data.title.slice(0,100);
        if(typeof data.subtitle==='string')form.elements.namedItem('subtitle').value=data.subtitle.slice(0,220);
        if(typeof data.body==='string')form.elements.namedItem('body').value=data.body.slice(0,12000);
        if(Array.isArray(data.sections)){{sections=data.sections.slice(0,12);field.value=JSON.stringify(sections);draw()}}
        document.getElementById('ai-status').textContent='Änderung direkt auf der Website übernommen. Speichern nicht vergessen.';
      }});
      let uploadedAiImages=[];
      let aiConversation=[];
      const imageInput=document.getElementById('ai-images');
      if(imageInput)imageInput.onchange=async()=>{{
        const files=[...imageInput.files];
        if(files.length>10){{document.getElementById('ai-status').textContent='Bitte höchstens 10 Bilder auswählen.';imageInput.value='';return}}
        uploadedAiImages=[];const status=document.getElementById('ai-status');imageInput.disabled=true;
        try{{for(const file of files){{
          if(!['image/png','image/jpeg','image/webp'].includes(file.type))throw new Error('Nur PNG, JPG und WebP sind erlaubt.');
          if(file.size>10*1024*1024)throw new Error('Jedes Bild darf höchstens 10 MB groß sein.');
          const fd=new FormData();fd.append('image',file);fd.append('csrf','{csrf}');
          const response=await fetch('/project/{project['id']}/upload',{{method:'POST',body:fd}});
          const data=await response.json();if(!response.ok)throw new Error(data.error||'Upload fehlgeschlagen');
          uploadedAiImages.push(data.url);
        }}
        document.getElementById('ai-image-list').textContent=uploadedAiImages.length+' Bild(er) hochgeladen – werden beim nächsten KI-Auftrag verwendet.';
        const previewGrid=document.getElementById('ai-image-previews');previewGrid.replaceChildren();
        uploadedAiImages.forEach((url,index)=>{{const wrap=document.createElement('div');wrap.style.cssText='position:relative;min-width:0';const img=document.createElement('img');img.src=url;img.alt='Hochgeladenes Bild '+(index+1);img.loading='lazy';img.style.cssText='width:100%;height:76px;object-fit:cover;border-radius:8px;border:1px solid rgba(73,229,255,.35)';const number=document.createElement('span');number.textContent=String(index+1);number.style.cssText='position:absolute;left:5px;top:5px;background:#071321dd;color:#fff;border-radius:5px;padding:2px 6px;font-size:11px';wrap.append(img,number);previewGrid.append(wrap)}});
        status.textContent='Bilder hochgeladen und sichtbar. Die KI kann sie jetzt passend in deine Website einbauen.';
        }}catch(err){{status.textContent=err.message;uploadedAiImages=[]}}finally{{imageInput.disabled=false}}
      }};
      document.getElementById('ai-apply').onclick=async()=>{{
        const prompt=document.getElementById('ai-prompt').value.trim(),status=document.getElementById('ai-status'),btn=document.getElementById('ai-apply');
        if(!prompt){{status.textContent='Bitte zuerst eine Änderungsanweisung schreiben.';return}}
        const chat=document.getElementById('ai-chat');
        const userBubble=document.createElement('div');userBubble.className='card';userBubble.style.cssText='padding:10px;margin:0;background:rgba(73,229,255,.09)';userBubble.innerHTML='<strong>Du</strong>';const userText=document.createElement('p');userText.className='tiny';userText.style.margin='4px 0 0';userText.textContent=prompt;userBubble.append(userText);chat.append(userBubble);
        const workingBubble=document.createElement('div');workingBubble.className='card';workingBubble.style.cssText='padding:10px;margin:0';workingBubble.innerHTML='<strong>IronWolf AI</strong>';const workingText=document.createElement('p');workingText.className='tiny';workingText.style.margin='4px 0 0';workingText.textContent='Ich arbeite an deiner Website …';workingBubble.append(workingText);chat.append(workingBubble);chat.scrollTop=chat.scrollHeight;
        btn.disabled=true;status.textContent='KI arbeitet …';
        try{{
          const res=await fetch('/project/{project['id']}/ai-edit',{{method:'POST',headers:{{'Content-Type':'application/json','X-CSRF-Token':'{csrf}'}},body:JSON.stringify({{prompt,image_urls:uploadedAiImages,conversation:aiConversation.slice(-12),active_page:{{name:pages[activePage]?.name||'Seite',title:form.elements.title.value,subtitle:form.elements.subtitle.value,body:form.elements.body.value,sections}}}})}});
          const data=await res.json();if(!res.ok)throw new Error(data.error||'KI nicht verfügbar');
          Object.entries(data.fields||{{}}).forEach(([k,v])=>{{let el=form.elements.namedItem(k);if(el)el.value=v}});
          if(Array.isArray(data.sections)){{sections=data.sections;field.value=JSON.stringify(sections);draw()}}
          syncPage();field.value=JSON.stringify(sections);document.getElementById('pages-json').value=JSON.stringify(pages);
          workingText.textContent='Die Änderungen sind erstellt. Ich speichere jetzt deine Website …';status.textContent='Website wird gespeichert …';chat.scrollTop=chat.scrollHeight;
          const saveResponse=await fetch(form.action,{{method:'POST',body:new FormData(form),headers:{{'X-Requested-With':'fetch'}}}});
          const saveData=await saveResponse.json().catch(()=>({{}}));
          if(!saveResponse.ok||!saveData.success)throw new Error(saveData.error||'Die KI hat Änderungen erstellt, aber das Speichern ist fehlgeschlagen. Bitte erneut versuchen.');
          const preview=document.getElementById('site-preview');const previewUrl=new URL(preview.src,window.location.href);previewUrl.searchParams.set('refresh',String(Date.now()));preview.src=previewUrl.toString();
          workingText.textContent=data.message||'Fertig! Ich habe deine Website bearbeitet und gespeichert.';aiConversation.push({role:'user',text:prompt},{role:'assistant',text:workingText.textContent});status.textContent='Gemini hat geantwortet. Website erfolgreich aktualisiert und gespeichert.';
          document.getElementById('ai-prompt').value='';uploadedAiImages=[];document.getElementById('ai-image-list').textContent='Noch keine Bilder ausgewählt.';document.getElementById('ai-image-previews').replaceChildren();document.getElementById('ai-images').value='';
        }}catch(e){{workingText.textContent='Das hat leider nicht geklappt: '+e.message;status.textContent=e.message;workingText.style.color='#ffaaaa'}}
        finally{{btn.disabled=false;chat.scrollTop=chat.scrollHeight}}
      }};
      document.getElementById('ai-prompt').addEventListener('keydown',e=>{{if(e.key==='Enter'&&!e.shiftKey){{e.preventDefault();document.getElementById('ai-apply').click()}}}});
      document.getElementById('background-upload').onchange=async e=>{{
        const file=e.target.files[0];if(!file)return;const status=document.getElementById('ai-status');const input=e.target;input.disabled=true;
        if(file.size>500*1024*1024){{status.textContent='Das Bild ist größer als 500 MB.';input.disabled=false;return}}
        if(!['image/png','image/jpeg','image/webp'].includes(file.type)){{status.textContent='Bitte PNG, JPG oder WebP auswählen.';input.disabled=false;return}}
        const chunkSize=8*1024*1024,total=Math.ceil(file.size/chunkSize),uploadId=(crypto.randomUUID?crypto.randomUUID():Date.now().toString(36)+Math.random().toString(36).slice(2));
        try{{let result=null;for(let i=0;i<total;i++){{const fd=new FormData();fd.append('chunk',file.slice(i*chunkSize,Math.min(file.size,(i+1)*chunkSize)),'chunk.bin');fd.append('csrf','{csrf}');fd.append('upload_id',uploadId);fd.append('chunk_index',String(i));fd.append('total_chunks',String(total));fd.append('total_size',String(file.size));fd.append('mime_type',file.type);status.textContent='Bild wird hochgeladen … '+Math.round((i+1)/total*100)+'%';const res=await fetch('/project/{project['id']}/upload-chunk',{{method:'POST',body:fd}});const data=await res.json();if(!res.ok)throw new Error(data.error||'Upload fehlgeschlagen');result=data}}
          if(!result||!result.url)throw new Error('Upload wurde nicht vollständig abgeschlossen.');document.getElementById('background-url').value=result.url;status.textContent='Bild erfolgreich hochgeladen. Jetzt Änderungen speichern.'
        }}catch(err){{status.textContent=err.message}}finally{{input.disabled=false;input.value=''}}
      }};
      const copyButton=document.getElementById('copy-public-url');if(copyButton)copyButton.onclick=async()=>{{const value=copyButton.dataset.url;try{{if(navigator.clipboard&&window.isSecureContext){{await navigator.clipboard.writeText(value)}}else{{const helper=document.createElement('textarea');helper.value=value;document.body.append(helper);helper.select();document.execCommand('copy');helper.remove()}}copyButton.textContent='Link kopiert ✓'}}catch(e){{copyButton.textContent='Bitte URL markieren und kopieren'}}}};
      draw();
    }})();
    </script>"""
    return shell(content, project["name"] + " · IronWolf Studio")

def render_site(project, preview=False):
    if not preview and not project["published"]:
        abort(404)
    try:
        pages = json.loads(project["pages_json"] or "[]")
        page_index = int(request.args.get("page", "0"))
        if pages and 0 <= page_index < len(pages):
            selected = pages[page_index]
            project = dict(project)
            project.update({"title":selected.get("title",project["title"]),"subtitle":selected.get("subtitle",project["subtitle"]),"body":selected.get("body",project["body"]),"sections_json":json.dumps(selected.get("sections",[]),ensure_ascii=False)})
    except (ValueError, TypeError, json.JSONDecodeError):
        pass
    accent = project["accent"] if re.fullmatch(r"#[0-9a-fA-F]{6}", project["accent"] or "") else "#8b7cff"
    bg_color = project["background_color"] if re.fullmatch(r"#[0-9a-fA-F]{6}", project["background_color"] or "") else "#0b1020"
    bg_url = str(project["background_url"] or "")
    bg_style = f"background-image:linear-gradient(rgba(5,9,18,.62),rgba(5,9,18,.76)),url('{html.escape(bg_url, quote=True)}');background-size:cover;background-position:center;background-attachment:fixed;" if bg_url.startswith(("/uploads/", "https://")) else ""
    button = ""
    if project["button_text"] and project["button_url"].startswith(("https://", "http://")):
        button = f'<a class="button" href="{html.escape(project["button_url"], quote=True)}" rel="noopener noreferrer">{html.escape(project["button_text"])}</a>'
    try:
        sections = json.loads(project["sections_json"] or "[]")
    except (ValueError, TypeError):
        sections = []
    blocks = []
    for item in sections[:12]:
        if not isinstance(item, dict): continue
        heading = html.escape(str(item.get("heading") or "")[:120])
        text = html.escape(str(item.get("text") or "")[:3000])
        kind = item.get("type", "text")
        image_url = str(item.get("image_url") or "")
        media = f'<img src="{html.escape(image_url, quote=True)}" alt="" loading="lazy" style="width:100%;max-height:420px;object-fit:cover;border-radius:16px;margin-top:16px">' if kind == "image" and image_url.startswith(("https://", "/uploads/")) else ""
        button_html = f'<a class="button" href="{html.escape(str(item.get("button_url") or ""), quote=True)}" rel="noopener noreferrer">{html.escape(str(item.get("button_text") or "Mehr erfahren"))}</a>' if kind == "button" and str(item.get("button_url") or "").startswith(("https://","http://")) else ""
        opacity = 100
        try: block_height = max(100, min(1600, int(item.get("height", 0) or 0)))
        except (TypeError, ValueError): block_height = 0
        height_style = f'height:{block_height}px;' if block_height else ''
        if kind == "text":
            blocks.append(f'<section class="site-text" data-section-index="{len(blocks)}" data-section-type="text" style="max-width:780px;margin:26px auto;padding:0;min-height:0;border:0;background:none;box-shadow:none"><h2 data-edit="heading" style="margin:0 0 10px;padding:0;border:0;background:none">{heading}</h2><p data-edit="text" style="white-space:pre-wrap;margin:0;padding:0;border:0;background:none;line-height:1.8">{text}</p></section>')
        else:
            blocks.append(f'<section class="card" data-section-index="{len(blocks)}" data-section-type="{html.escape(str(kind), quote=True)}" data-transparency="{opacity}" data-height="{block_height}" style="{height_style}resize:vertical;overflow:auto;min-height:100px;border-top:3px solid {accent};background:transparent!important;backdrop-filter:none;display:flex;flex-direction:column;justify-content:center"><h2 data-edit="heading">{heading}</h2><p data-edit="text" style="white-space:pre-wrap">{text}</p>{media}{button_html}</section>')
    fallback_body = f'<section class="site-content">{html.escape(project["body"])}</section>' if not blocks else ""
    brand_url = html.escape(project["brand_url"] if re.match(r"^https://[^ ]+$", project["brand_url"] or "") else "https://ironwolf-bot.up.railway.app", quote=True)
    footer = f'<footer style="margin:48px auto 0;padding:13px 8px;text-align:center;border-top:1px solid rgba(180,200,230,.12);font:11px/1.5 Inter,system-ui,sans-serif;letter-spacing:.04em;color:rgba(210,222,242,.48)">Made with <a href="{brand_url}" target="_blank" rel="noopener noreferrer" style="color:rgba(143,220,245,.72);font-weight:650">IronWolf Studios</a><span style="padding:0 7px;opacity:.35">·</span><a href="{brand_url}" target="_blank" rel="noopener noreferrer" style="color:rgba(210,222,242,.5)">Dashboard</a></footer>'
    page_nav = '<nav aria-label="Website-Seiten" style="position:sticky;top:10px;z-index:50;display:flex;justify-content:center;gap:10px;flex-wrap:wrap;margin:0 auto 20px;padding:12px;border:1px solid rgba(160,184,230,.22);border-radius:16px;background:rgba(8,16,30,.88);backdrop-filter:blur(16px);box-shadow:0 12px 35px #0005">' + ''.join(f'<a href="?page={i}" {"aria-current=page" if i==page_index else ""} style="font-size:13px;font-weight:800;padding:9px 18px;border:1px solid {accent}88;border-radius:999px;background:{accent if i==page_index else accent+"18"};color:{"#071321" if i==page_index else "#eaf7ff"};text-decoration:none;transition:transform .18s">{html.escape(str(p.get("name") or "Seite"))}</a>' for i,p in enumerate(pages)) + '</nav>' if len(pages)>1 else ''
    inline_editor = ""
    legacy_inline_editor = """<style>
      [contenteditable="true"]{outline:2px dashed #49e5ff!important;outline-offset:5px;border-radius:4px;cursor:text}
      [contenteditable="true"]:focus{outline:2px solid #8b7cff!important;background:#8b7cff12}
      body:after{content:"Bearbeitungsmodus: Texte direkt anklicken";position:fixed;right:14px;bottom:12px;padding:8px 12px;border:1px solid #49e5ff55;border-radius:9px;background:#081322e8;color:#9ceeff;font:12px Inter,system-ui;z-index:99}
    </style><script>
    (()=>{const title=document.querySelector('.site-hero h1'),subtitle=document.querySelector('.site-hero>p'),body=document.querySelector('.site-content');
      const menu=document.createElement('div');menu.style.cssText='position:fixed;display:none;z-index:99999;min-width:190px;padding:7px;background:#101a2b;border:1px solid #49e5ff66;border-radius:12px;box-shadow:0 15px 50px #0009;font:13px Inter,system-ui;color:#eaf5ff';
      [['＋ Textbereich einfügen','text'],['▣ Button erstellen','button'],['▧ Bildbereich einfügen','image'],['▤ Inhaltsabschnitt','feature']].forEach(([label,kind])=>{const b=document.createElement('button');b.type='button';b.textContent=label;b.style.cssText='display:block;width:100%;margin:2px 0;padding:10px;text-align:left;background:transparent;color:#eaf5ff;border:0;box-shadow:none';b.onclick=()=>{parent.postMessage({type:'ironwolf-context-insert',kind},location.origin);menu.style.display='none'};menu.append(b)});document.body.append(menu);
      let selectedBlock=null,draggedIndex=null;
      const send=(payload)=>parent.postMessage({type:'ironwolf-block-action',...payload},location.origin);
      const addItem=(kind)=>parent.postMessage({type:'ironwolf-context-insert',kind},location.origin);
      const menuButton=(label,fn)=>{const b=document.createElement('button');b.type='button';b.textContent=label;b.style.cssText='display:block;width:100%;margin:2px 0;padding:10px 12px;text-align:left;background:transparent;color:#eaf5ff;border:0;border-radius:8px;box-shadow:none';b.onmouseenter=()=>b.style.background='#243651';b.onmouseleave=()=>b.style.background='transparent';b.onclick=()=>{fn();menu.style.display='none'};menu.append(b)};
      menu.replaceChildren();
      const menuTitle=document.createElement('div');menuTitle.textContent='IRONWOLF · ELEMENTE';menuTitle.style.cssText='padding:8px 11px;color:#8cecff;font-weight:800;font-size:10px;letter-spacing:.14em';menu.append(menuTitle);
      menuButton('＋ Textblock hinzufügen',()=>addItem('text'));
      menuButton('▧ Bild hinzufügen',()=>addItem('image'));
      menuButton('▤ Neuen Abschnitt hinzufügen',()=>addItem('feature'));
      menuButton('▣ Button hinzufügen',()=>addItem('button'));
      const separator=document.createElement('div');separator.style.cssText='height:1px;background:#ffffff20;margin:6px 4px';menu.append(separator);
      const selectedLabel=document.createElement('div');selectedLabel.textContent='AUSGEWÄHLTER BLOCK';selectedLabel.style.cssText='padding:8px 11px;color:#9eb0ca;font-size:10px;font-weight:800;letter-spacing:.12em';menu.append(selectedLabel);
      menuButton('↑ Block nach oben',()=>selectedBlock&&send({action:'move',index:Number(selectedBlock.dataset.sectionIndex),direction:-1}));
      menuButton('↓ Block nach unten',()=>selectedBlock&&send({action:'move',index:Number(selectedBlock.dataset.sectionIndex),direction:1}));
      const transparentNote=document.createElement('div');transparentNote.textContent='Block-Hintergrund: 100 % transparent';transparentNote.style.cssText='padding:8px 11px;color:#9eb0ca;font-size:11px';menu.append(transparentNote);
      menuButton('× Block löschen',()=>{if(!selectedBlock)return;const index=Number(selectedBlock.dataset.sectionIndex);if(!Number.isInteger(index))return;send({action:'delete',index});selectedBlock=null;menu.style.display='none'});
      const blockCards=[...document.querySelectorAll('.site [data-section-index]')];
      let pointerDrag=null,dropTarget=null;
      blockCards.forEach(card=>{
        card.draggable=false;card.style.cursor='grab';card.style.touchAction='pan-y';card.style.userSelect='none';
        card.addEventListener('click',e=>{if(e.target.closest('a'))return;selectedBlock=card;document.querySelectorAll('.site [data-section-index]').forEach(x=>x.style.outline='');card.style.outline='2px solid #49e5ff'});
        card.addEventListener('pointerdown',e=>{
          if(e.button!==0||e.target.closest('a,button,input,textarea'))return;
          pointerDrag={card,index:Number(card.dataset.sectionIndex),startY:e.clientY,moved:false};dropTarget=null;
          card.style.cursor='grabbing';card.style.opacity='.72';
        });
        card.addEventListener('pointerenter',()=>{if(pointerDrag&&pointerDrag.card!==card)dropTarget=card});
      });
      window.addEventListener('pointermove',e=>{
        if(!pointerDrag)return;
        if(Math.abs(e.clientY-pointerDrag.startY)>5)pointerDrag.moved=true;
        if(pointerDrag.moved){
          const over=document.elementFromPoint(e.clientX,e.clientY)?.closest('.site [data-section-index]');
          if(over&&over!==pointerDrag.card){dropTarget=over;over.style.outline='2px dashed #49e5ff'}
        }
      });
      window.addEventListener('pointerup',e=>{
        if(!pointerDrag)return;
        const drag=pointerDrag;pointerDrag=null;
        drag.card.style.cursor='grab';drag.card.style.opacity='';
        document.querySelectorAll('.site [data-section-index]').forEach(x=>{if(x!==selectedBlock)x.style.outline=''});
        if(drag.moved){
          const over=document.elementFromPoint(e.clientX,e.clientY)?.closest('.site [data-section-index]')||dropTarget;
          if(over&&over!==drag.card){
            const from=Number(drag.card.dataset.sectionIndex),to=Number(over.dataset.sectionIndex);
            send({action:'reorder',from,to});
          }
        }
        dropTarget=null;
      });
      // Das Menü folgt der Maus, solange die rechte Maustaste gehalten wird.
      let rightDrag=false;
      const placeMenu=(x,y)=>{const maxX=Math.max(8,window.innerWidth-menu.offsetWidth-8),maxY=Math.max(8,window.innerHeight-menu.offsetHeight-8);menu.style.left=Math.max(8,Math.min(x,maxX))+'px';menu.style.top=Math.max(8,Math.min(y,maxY))+'px'};
      window.addEventListener('pointerdown',e=>{if(e.button===2)rightDrag=true});
      document.addEventListener('pointermove',e=>{if(rightDrag&&(e.buttons&2)&&menu.style.display==='block')placeMenu(e.clientX+10,e.clientY+10)},true);
      window.addEventListener('pointerup',e=>{if(e.button===2)rightDrag=false});
      window.addEventListener('mouseup',e=>{if(e.button===2)rightDrag=false});
      window.addEventListener('blur',()=>{rightDrag=false});
      // Eigenes Kontextmenü nur innerhalb der Website-Vorschau öffnen.
      window.addEventListener('pointerup',e=>{if(e.button===0){const resized=[...document.querySelectorAll('.site [data-section-index]')].filter(card=>card.style.height);if(resized.length){const sections=resized.map(card=>({index:Number(card.dataset.sectionIndex),height:Math.round(card.getBoundingClientRect().height)}));sections.forEach(item=>send({action:'set_height',index:item.index,value:item.height}));}}});
      window.addEventListener('contextmenu',e=>{
        const target=e.target instanceof Element?e.target:null;const site=target&&target.closest('.site');if(!site||!site.contains(target))return;
        e.preventDefault();e.stopPropagation();
        selectedBlock=target.closest('.site [data-section-index]');
        document.querySelectorAll('.site>.card').forEach(x=>x.style.outline='');
        if(selectedBlock){
          selectedBlock.style.outline='2px solid #49e5ff';
          selectedBlock.style.background='transparent';selectedBlock.style.backdropFilter='none';
          selectedLabel.textContent='BLOCK '+(Number(selectedBlock.dataset.sectionIndex)+1)+' AUSGEWÄHLT';
        }else{
          selectedLabel.textContent='KEIN BLOCK AUSGEWÄHLT · ELEMENT EINFÜGEN';
        }
        menu.style.display='block';
        placeMenu(e.clientX+10,e.clientY+10);rightDrag=true;
      });
      document.addEventListener('click',e=>{if(!menu.contains(e.target))menu.style.display='none'});
      [title,subtitle,body,...document.querySelectorAll('.site>.card h2,.site>.card p')].filter(Boolean).forEach(el=>{el.contentEditable='true';el.addEventListener('input',()=>{
        const sections=[...document.querySelectorAll('.site [data-section-index]')].map(card=>({type:card.dataset.sectionType||'text',heading:card.querySelector('[data-edit=heading]')?.innerText||'',text:card.querySelector('[data-edit=text]')?.innerText||'',image_url:card.querySelector('img')?.getAttribute('src')||'',button_text:card.querySelector('a.button')?.innerText||'',button_url:card.querySelector('a.button')?.getAttribute('href')||'',transparency:Number(card.dataset.transparency)||0,height:Math.round(card.getBoundingClientRect().height)}));
        parent.postMessage({type:'ironwolf-inline-edit',title:title?.innerText||'',subtitle:subtitle?.innerText||'',body:body?.innerText||'',sections},location.origin);
      })});
    })();
    </script>""" if preview else ""
    content = f"""<style>:root{{--gold:{accent};--site-accent:{accent}}}body{{background-color:{bg_color};{bg_style}}}.site-hero{{background:linear-gradient(135deg,{bg_color},rgba(12,20,37,.88));border-color:{accent}44}}.site>.card{{background:rgba(11,18,31,.82);backdrop-filter:blur(12px)}}</style><main class="site">{page_nav}<section class="site-hero"><h1>{html.escape(project['title'])}</h1><p>{html.escape(project['subtitle'])}</p>{button}</section>{''.join(blocks)}{fallback_body}{footer}</main>{inline_editor}"""
    return public_shell(content, project["title"])

@app.route("/healthz")
def healthz():
    try:
        with db() as conn:
            conn.execute("SELECT 1")
        return {"status": "ok", "service": "ironwolf-website-builder"}, 200
    except Exception:
        return {"status": "unhealthy"}, 503

@app.route("/")
def index():
    if not session.get("user_id"):
        content = """<section class="hero"><div class="eyebrow">YOUR IDEA · YOUR WEBSITE</div><h1>Deine Website.<br><span style="color:var(--gold)">Deine Regeln.</span></h1><p>Erstelle, gestalte und veröffentliche deine eigene Website – unabhängig vom IronWolf Control Center. Melde dich mit Discord an und wähle einen Server, auf dem IronWolf installiert ist.</p><a class="button" href="/login">Mit Discord anmelden</a><p class="small">Zugang nur für Server-Administratoren bzw. Mitglieder mit „Server verwalten“.</p></section><div class="grid"><div class="card"><h2>Einfacher Editor</h2><p>Texte, Farben, Links und Inhalte direkt bearbeiten.</p></div><div class="card"><h2>Live-Vorschau</h2><p>Sieh dir Änderungen an, bevor du veröffentlichst.</p></div><div class="card"><h2>Eigene Veröffentlichung</h2><p>Jedes Projekt bekommt eine eigene öffentliche Website-Adresse.</p></div></div>"""
        return shell(content)
    return redirect(url_for("guilds"))

@app.route("/login")
def login():
    if not CLIENT_ID or not CLIENT_SECRET or not REDIRECT_URI:
        return shell('<div class="card"><h1>Discord-Anmeldung noch nicht eingerichtet</h1><p>Der Betreiber muss die OAuth2-Variablen für den Website Builder konfigurieren.</p></div>'), 503
    state = secrets.token_urlsafe(32)
    session["oauth_state"] = state
    query = urlencode({"client_id": CLIENT_ID, "redirect_uri": REDIRECT_URI,
        "response_type": "code", "scope": "identify guilds", "state": state, "prompt": "consent"})
    return redirect("https://discord.com/oauth2/authorize?" + query)

@app.route("/callback")
def callback():
    code, state = request.args.get("code", ""), request.args.get("state", "")
    expected = session.pop("oauth_state", "")
    if not code or not expected or not secrets.compare_digest(state, expected):
        abort(400, "Discord OAuth state validation failed.")
    try:
        token_response = requests.post(DISCORD_API + "/oauth2/token", data={
            "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "grant_type": "authorization_code",
            "code": code, "redirect_uri": REDIRECT_URI},
            headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=12)
        token_response.raise_for_status()
        token_data = token_response.json()
        profile = requests.get(DISCORD_API + "/users/@me",
            headers={"Authorization": "Bearer " + token_data["access_token"]}, timeout=10)
        profile.raise_for_status()
    except (requests.RequestException, ValueError, KeyError):
        return shell('<div class="card"><h1>Anmeldung fehlgeschlagen</h1><p>Discord ist gerade nicht erreichbar. Bitte versuche es erneut.</p></div>'), 502
    session.clear()
    session.permanent = True
    session["user_id"] = str(profile.json()["id"])
    session["username"] = str(profile.json().get("global_name") or profile.json().get("username") or "Discord User")[:100]
    session["access_token"] = token_data["access_token"]
    session["expires_at"] = time.time() + int(token_data.get("expires_in", 604800))
    session["csrf"] = secrets.token_urlsafe(24)
    return redirect(url_for("guilds"))

@app.route("/guilds")
def guilds():
    gate = require_login()
    if gate: return gate
    try:
        items = managed_guilds(session["access_token"])
    except requests.RequestException:
        return shell('<div class="card"><h1>Server konnten nicht geprüft werden</h1><p>Bitte später erneut versuchen.</p></div>'), 503
    except RuntimeError as exc:
        return shell('<div class="card"><h1>Bot-Verknüpfung fehlt</h1><p>' + html.escape(str(exc)) + '</p></div>'), 503
    session["allowed_guilds"] = [str(g["id"]) for g in items]
    if not items:
        return shell('<div class="card"><h1>Kein freigeschalteter Server</h1><p>Du brauchst Administrator- oder „Server verwalten“-Rechte auf einem Discord-Server, auf dem IronWolf installiert ist.</p><a class="button" href="/">Zur Startseite</a></div>')
    cards = ''.join(f'<form class="card" method="post" action="/guild/select"><input type="hidden" name="csrf" value="{csrf_token()}"><input type="hidden" name="guild_id" value="{html.escape(str(g["id"]), quote=True)}"><h2>{html.escape(g["name"])}</h2><p>IronWolf ist installiert · Serververwaltung bestätigt</p><button>Server auswählen</button></form>' for g in items)
    return shell('<div class="eyebrow">DISCORD VERBINDUNG</div><h1>Wähle deinen Server</h1><div class="grid">' + cards + '</div>')

@app.route("/guild/select", methods=["POST"])
def select_guild():
    gate = require_login()
    if gate: return gate
    check_csrf()
    gid = request.form.get("guild_id", "")
    if gid not in session.get("allowed_guilds", []):
        abort(403)
    session["guild_id"] = gid
    return redirect(url_for("projects"))

@app.route("/projects")
def projects():
    gate = require_login()
    if gate: return gate
    if not session.get("guild_id"): return redirect(url_for("guilds"))
    with db() as conn:
        rows = conn.execute("SELECT * FROM projects WHERE guild_id=? AND owner_id=? ORDER BY updated_at DESC",
            (session["guild_id"], session["user_id"])).fetchall()
    cards = ''.join(f"""<article class="card" style="display:flex;flex-direction:column;gap:12px"><a href="/project/{r["id"]}" style="color:inherit;text-decoration:none;flex:1"><h2>{html.escape(r["name"])}</h2><p>{html.escape(r["subtitle"] or "Noch keine Beschreibung")}</p><span class="pill">{"Online" if r["published"] else "Entwurf"}</span><p class="tiny">Öffnen und bearbeiten →</p></a><form method="post" action="/project/{r["id"]}/delete" onsubmit="return confirm('Möchtest du diese Website wirklich endgültig löschen?')"><input type="hidden" name="csrf" value="{csrf_token()}"><button type="submit" class="secondary" style="width:100%;border-color:#a44;color:#ff9999">Entwurf löschen</button></form></article>""" for r in rows)
    csrf = csrf_token()
    server_analysis = {}
    analysis_error = ""
    try:
        analysis_response = requests.get(BOT_API + "/internal/website-builder/guild/" + str(session["guild_id"]) + "/analysis",
            headers={"Authorization": "Bearer " + BOT_TOKEN}, timeout=10)
        analysis_response.raise_for_status()
        server_analysis = analysis_response.json()
        if not isinstance(server_analysis, dict):
            server_analysis = {}
        # Normalize optional API fields before template scoring/rendering.
        for field in ("roles", "channels"):
            value = server_analysis.get(field)
            server_analysis[field] = value if isinstance(value, list) else []
        server_analysis["name"] = str(server_analysis.get("name") or "dein Discord-Server")
    except (requests.RequestException, ValueError):
        server_analysis = {}
        analysis_error = "Die Serveranalyse war gerade nicht erreichbar. Du kannst trotzdem eine Vorlage auswählen."
    analysis_text = " Discord-Serveranalyse: " + json.dumps(server_analysis, ensure_ascii=False)[:5000] if server_analysis else ""
    templates = [
        ("community", "Community & Verein", "Discord-Community, Rollen, Regeln, Team und Beitritt", "Erstelle eine hochwertige Community-Website mit Willkommen-Hero, Vorstellung, Team/Rollen, Regeln, wichtigen Kanälen und Call-to-Action zum Discord-Server.", "Community"),
        ("gaming", "Gaming & E-Sports", "Gaming-Clan, Turniere, Events und Ranglisten", "Erstelle eine dynamische Gaming-/E-Sports-Website mit starkem Hero, Games, Team, Turnieren, Events, News und Discord-Beitritt.", "Gaming"),
        ("business", "Modernes Business", "Professionelles Portal, Portfolio oder Service-Unternehmen", "Erstelle eine elegante professionelle Website mit Leistungsübersicht, Vorteilen, Referenzen, Über-uns und Kontakt-Call-to-Action.", "Business"),
        ("streamer", "Streamer & Creator", "Persönliche Creator-Seite mit Socials, Streams und Community", "Eine Creator-Website mit starkem Profil, Social-Media-Links, Streaming-Zeiten, Highlights und Community.", "Creator"),
        ("portfolio", "Kreativ-Portfolio", "Elegantes Portfolio für Design, Fotografie und Projekte", "Ein visuelles Portfolio mit großem Bild, ausgewählten Arbeiten, Leistungen, Über mich und Kontakt.", "Portfolio"),
        ("restaurant", "Restaurant & Café", "Speisekarte, Öffnungszeiten, Reservierung und Standort", "Eine appetitliche Restaurant-Website mit Hero-Fotografie, Speisekarte, Öffnungszeiten, Reservierung und Kontakt.", "Gastronomie"),
        ("event", "Event & Festival", "Event-Seite mit Programm, Highlights, Tickets und Infos", "Eine lebendige Event-Website mit Festival-Hero, Programm, Highlights, Zeitplan, Ticket-CTA und Anreiseinfos.", "Event"),
        ("tech", "Tech & SaaS", "Moderne Produktseite für App, Software oder Startup", "Eine moderne SaaS-Website mit Produktversprechen, Funktionen, Vorteilen, Ablauf, Preisen und Demo-CTA.", "Tech"),
    ]
    profile = (str(server_analysis.get("name", "")) + " " +
        " ".join(str(x.get("name", "")) if isinstance(x, dict) else str(x) for x in server_analysis.get("roles", [])[:40]) + " " +
        " ".join(str(x.get("name", "")) if isinstance(x, dict) else str(x) for x in server_analysis.get("channels", [])[:60])).lower()
    def template_score(key):
        if key in ("gaming","streamer"): return sum(w in profile for w in ("game", "gaming", "rank", "turnier", "esport", "valorant", "minecraft", "fortnite", "stream"))
        if key == "community": return 2 + sum(w in profile for w in ("community", "welcome", "regeln", "support", "member", "ticket"))
        return sum(w in profile for w in ("business", "shop", "service", "portfolio", "projekt", "partner"))
    templates.sort(key=lambda t: template_score(t[0]), reverse=True)
    shot_images = {
        "community":"https://images.unsplash.com/photo-1529156069898-49953e39b3ac?w=900&q=75",
        "gaming":"https://images.unsplash.com/photo-1542751371-adc38448a05e?w=900&q=75",
        "business":"https://images.unsplash.com/photo-1497366754035-f200968a6e72?w=900&q=75",
        "streamer":"https://images.unsplash.com/photo-1593305841991-05c297ba4575?w=900&q=75",
        "portfolio":"https://images.unsplash.com/photo-1497366754035-f200968a6e72?w=900&q=75",
        "restaurant":"https://images.unsplash.com/photo-1517248135467-4c7edcad34c4?w=900&q=75",
        "event":"https://images.unsplash.com/photo-1459749411175-04bf5292ceea?w=900&q=75",
        "tech":"https://images.unsplash.com/photo-1498050108023-c5249f4df085?w=900&q=75"
    }
    shot_titles = {"community":"Gemeinsam stärker","gaming":"Play. Compete. Win.","business":"Klar. Professionell. Stark.","streamer":"Live. Create. Connect.","portfolio":"Ausgewählte Arbeiten","restaurant":"Genuss beginnt hier","event":"Sei live dabei","tech":"Build what matters"}
    shot_subtitles = {"community":"Werde Teil unserer Community.","gaming":"Dein Team. Dein nächstes Level.","business":"Digitale Lösungen mit Anspruch.","streamer":"Dein Stream. Deine Community.","portfolio":"Kreative Ideen mit Charakter.","restaurant":"Frische Küche. Gute Zeit.","event":"Musik. Menschen. Momente.","tech":"Einfach smarter arbeiten."}
    server_name = str(server_analysis.get("name") or "dein Discord-Server")[:70]
    def render_template_card(item, personalized=False):
        key,label,desc,prompt,_ = item
        display_name = (server_name + " · " + label) if personalized and server_analysis else label
        personal_tag = ('<div class="eyebrow">INDIVIDUELL FÜR ' + html.escape(server_name.upper()) + '</div>') if personalized and server_analysis else '<div class="eyebrow">STARTVORLAGE</div>'
        role_names = [str(x.get("name", "")) if isinstance(x, dict) else str(x) for x in server_analysis.get("roles", [])[:12]] if isinstance(server_analysis, dict) else []
        channel_names = [str(x.get("name", "")) if isinstance(x, dict) else str(x) for x in server_analysis.get("channels", [])[:20]] if isinstance(server_analysis, dict) else []
        server_context = "Discord-Server: " + server_name + ". Rollen: " + ", ".join(role_names) + ". Kanäle: " + ", ".join(channel_names) + ". "
        custom_prompt = ("Erstelle eine Website, die wirklich zu diesem Discord passt. Nutze Servername, Rollen und Kanäle konkret; erfinde keine Mitgliederzahlen oder Fakten. " + server_context + prompt)[:1200]
        return f"""<article class="card template-card"><div class="template-shot shot-{key}" style="background-image:linear-gradient(180deg,rgba(5,10,20,.18),rgba(5,10,20,.88)),url('{shot_images[key]}');background-size:cover;background-position:center"><div class="shot-nav">IRONWOLF <span>Home　 About　 Contact</span></div><div class="shot-hero"><small>{label.upper()}</small><h2>{shot_titles[key]}</h2><p>{shot_subtitles[key]}</p><span class="shot-cta">Jetzt entdecken</span></div><div class="shot-cards"><i></i><i></i><i></i></div></div>{personal_tag}<h2>{html.escape(display_name)}</h2><p>{html.escape(desc)}</p><form method="post" action="/project/create"><input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="template" value="{key}"><input type="hidden" name="name" value="{html.escape(display_name, quote=True)}"><input type="hidden" name="prompt" value="{html.escape(custom_prompt, quote=True)}"><button style="width:100%">Diese Vorlage wählen →</button></form></article>"""
    recommended_templates = templates[:3]
    additional_templates = templates[3:]
    recommended_html = ''.join(render_template_card(t, True) for t in recommended_templates)
    additional_html = ''.join(render_template_card(t, False) for t in additional_templates)
    own = f"""<form class="card" method="post" action="/project/create"><input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="template" value="own"><div class="eyebrow">FREIE GESTALTUNG</div><h2>Eigene Website erstellen</h2><p>Starte ohne Vorlage. Beschreibe deine Idee und die KI baut den ersten Entwurf.</p><label>Website-Name</label><input name="name" maxlength="80" placeholder="Meine eigene Website" required><label>Deine Idee</label><textarea name="prompt" maxlength="1200" placeholder="Was soll die Website können? Welchen Stil und welche Inhalte wünschst du dir?"></textarea><button style="width:100%">Mit eigener Idee starten →</button></form>"""
    template_style = """<style>.template-card{min-height:470px;display:flex;flex-direction:column;transition:transform .2s,border-color .2s}.template-card:hover{transform:translateY(-5px);border-color:#49e5ff66}.template-card p{flex:1}.template-shot{height:230px;border-radius:14px;margin:-8px -8px 18px;overflow:hidden;padding:15px;background:radial-gradient(circle at 50% 30%,#1d5267,#101a2d 68%);border:1px solid #ffffff20;position:relative}.template-shot:after{content:'';position:absolute;inset:auto 0 0;height:65px;background:linear-gradient(transparent,#080e1b99);pointer-events:none}.shot-gaming{background:radial-gradient(circle at 75% 30%,#6937a4,#18142f 65%)}.shot-business{background:radial-gradient(circle at 70% 20%,#5b634d,#17202a 70%)}.shot-streamer{background:radial-gradient(circle at 70% 25%,#8c285b,#21152f 72%)}.shot-portfolio{background:radial-gradient(circle at 70% 20%,#8b7357,#24211f 70%)}.shot-restaurant{background:radial-gradient(circle at 70% 20%,#9a552d,#241812 70%)}.shot-event{background:radial-gradient(circle at 70% 20%,#b83d4b,#27152b 70%)}.shot-tech{background:radial-gradient(circle at 70% 20%,#1d6a86,#101b35 70%)}.shot-nav{font-size:9px;display:flex;justify-content:space-between;color:#e8faff;border-bottom:1px solid #ffffff20;padding-bottom:9px}.shot-nav span{font-size:8px;color:#b8c8da}.shot-hero{text-align:center;padding:24px 8px 8px;position:relative;z-index:1}.shot-hero small{font-size:8px;color:#8ef0ff;letter-spacing:2px;font-weight:800}.shot-hero h2{font-size:22px;margin:7px 0;color:#fff}.shot-hero p{font-size:10px;margin:4px;color:#c3d4e8}.shot-cta{display:inline-block;font-size:9px;font-weight:800;padding:6px 13px;background:#73e8f5;color:#071321;border-radius:20px;margin-top:8px}.shot-gaming .shot-cta{background:#c59aff}.shot-business .shot-cta{background:#d8d1a2}.shot-cards{display:flex;gap:7px;margin-top:13px;position:relative;z-index:1}.shot-cards i{height:29px;flex:1;background:linear-gradient(145deg,#ffffff22,#ffffff08);border:1px solid #ffffff20;border-radius:7px}.template-card form{margin-top:10px}</style>"""
    analysis_html = ('<p class="tiny">' + html.escape(analysis_error) + '</p>') if analysis_error else ""
    server_html = ('<p class="tiny">Server: ' + html.escape(str(server_analysis.get("name") or "Discord-Server")) + ' · ' + str(len(server_analysis.get("channels", []))) + ' Kanäle · ' + str(len(server_analysis.get("roles", []))) + ' Rollen erkannt</p>') if server_analysis else ""
    with db() as conn:
        shared = conn.execute("SELECT * FROM shared_templates ORDER BY uses DESC, created_at DESC LIMIT 60").fetchall()
    shared_cards = ''.join(f"""<article class="card public-template"><div class="eyebrow">COMMUNITY-VORLAGE</div><h2>{html.escape(t["name"])}</h2><p>{html.escape(t["description"] or "Von der IronWolf-Community geteilt.")}</p><p class="template-owner">Von {html.escape(t["owner_name"])} · {t["uses"]} Nutzungen</p><form method="post" action="/template/{t["id"]}/create"><input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="name" value="{html.escape(t["name"],quote=True)}"><button>Vorlage verwenden →</button></form></article>""" for t in shared)
    template_controls = '''<style>.template-library{margin:18px 0 30px;padding:20px;border:1px solid rgba(73,229,255,.2);border-radius:20px;background:linear-gradient(145deg,rgba(17,31,52,.9),rgba(8,14,27,.88))}.template-actions{display:flex;gap:10px;flex-wrap:wrap;margin:14px 0}.template-actions button{min-width:190px}.template-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:16px}.template-extra{display:none;margin-top:22px}.template-library.is-expanded .template-extra{display:block}.template-library .template-card{min-width:0}.template-library .template-card h2{overflow-wrap:anywhere}</style><section class="template-library" id="template-library"><div class="eyebrow">DISCORD · PERSONALISIERTE WEBSITE-IDEEN</div><h2>Deine Vorlagen</h2><p class="tiny">Wir analysieren Servername, Rollen und Kanäle und schlagen bis zu drei passende Designs vor. Die Auswahl bleibt zunächst geschlossen.</p><div class="template-actions"><button type="button" id="show-templates">✦ Meine 3 Discord-Vorlagen anzeigen</button><button type="button" class="secondary" id="more-templates" hidden>Mehr Vorlagen anzeigen</button></div><div id="recommended-templates" class="template-grid" hidden>'''+recommended_html+'''</div><div id="additional-templates" class="template-extra"><div class="eyebrow">ALLE WEITEREN VORLAGEN</div><div class="template-grid">'''+additional_html+own+'''</div><h2 style="margin-top:30px">Community-Vorlagen</h2><p class="tiny">Von anderen IronWolf-Nutzern geteilte Designs.</p><div class="public-template-grid">'''+(shared_cards or '<p>Noch wurden keine Community-Vorlagen geteilt.</p>')+'''</div></div></section><script>(()=>{const box=document.getElementById('template-library'),show=document.getElementById('show-templates'),more=document.getElementById('more-templates'),recommended=document.getElementById('recommended-templates');show.addEventListener('click',()=>{recommended.hidden=false;more.hidden=false;show.textContent='✓ Discord-Vorlagen werden angezeigt';});let hold=null;more.addEventListener('click',()=>{box.classList.add('is-expanded');more.textContent='Alle Vorlagen geöffnet';});more.addEventListener('pointerdown',()=>{hold=setTimeout(()=>box.classList.add('is-expanded'),550)});['pointerup','pointerleave','pointercancel'].forEach(ev=>more.addEventListener(ev,()=>{if(hold)clearTimeout(hold);hold=null}));})();</script>'''
    content = '<div class="eyebrow">SERVERANALYSE</div><h1>Deine Website-Vorschläge</h1><p>Wähle eine fertige Vorlage oder erstelle eine Website. Deine ersten drei Vorschläge richten sich nach deinem Discord-Server.</p>' + analysis_html + server_html + template_style + template_controls + '<h2 style="margin-top:42px">Deine Websites</h2><div class="grid">' + (cards or '<p>Noch keine Websites erstellt.</p>') + '</div>'
    return shell(content)

@app.route("/project/create", methods=["POST"])
def create_project():
    gate = require_login()
    if gate: return gate
    check_csrf()
    if not session.get("guild_id"): abort(403)
    name = request.form.get("name", "").strip()[:80]
    prompt = request.form.get("prompt", "").strip()[:1200]
    template = request.form.get("template", "own")
    template_prompts = {
        "community": "Gestalte eine hochwertige, freundliche Discord-Community-Website im modernen Dark-Glass-Stil. Erstelle eine starke Willkommens-Startseite, klare Community-Mission, Team und Rollen, Regeln, Hilfe/Support, wichtige Kanäle und einen prominenten Discord-Beitritts-CTA. Schreibe konkrete deutsche Texte statt Platzhalter und nutze 4-6 gut strukturierte Inhaltsbereiche mit kurzen Überschriften.",
        "gaming": "Gestalte eine visuell starke Gaming- und E-Sports-Website mit dunklem Neon-Look, prägnantem Hero, Games, Clan-Team, Turnieren, Spielplan, Ergebnissen, News und Discord-Beitritts-CTA. Schreibe konkrete deutsche Texte und nutze 4-6 klar getrennte Inhaltsbereiche.",
        "business": "Gestalte eine elegante Premium-Business-Website mit hochwertigem minimalistischem Design, starkem Nutzenversprechen, Leistungen, Vorteilen, Arbeitsprozess, Referenzen/Projekten, Über-uns und Kontakt-CTA. Schreibe professionelle deutsche Texte und nutze 4-6 klare Inhaltsbereiche.",
        "streamer": "Erstelle eine Creator-Website mit großem Stream-Hero, Creator-Profil, Live-Zeiten, Highlights, Socials und Community. Nutze Neon-Magenta, dunkles Design und passende Gaming-Bilder.",
        "portfolio": "Erstelle ein hochwertiges Kreativ-Portfolio mit großem Fotografie-Hero, Projektgalerie, Leistungen, Über mich und Kontakt. Nutze warme neutrale Farben und großzügige Bildflächen.",
        "restaurant": "Erstelle eine elegante Restaurant-Website mit appetitlichem Foto-Hero, Speisekarte, Öffnungszeiten, Reservierung und Kontakt. Nutze warme Farben und hochwertige Food-Fotografie.",
        "event": "Erstelle eine energiegeladene Festival-Website mit Event-Foto-Hero, Programm, Highlights, Zeitplan, Ticket-CTA und Anreiseinfos. Nutze kräftige Farben.",
        "tech": "Erstelle eine moderne SaaS-Website mit Produkt-Hero, Funktionen, Vorteilen, Ablauf, Preisen und Demo-CTA. Nutze klares Tech-Design und passende Arbeitsplatzbilder.",
    }
    if template in template_prompts:
        prompt = (template_prompts[template] + ("\n\nZusätzliche Wünsche: " + prompt if prompt else "")).strip()[:1200]
    if not name: abort(400)
    generated = generate_site_content(prompt, name) if prompt else {}
    if not generated and template in template_prompts:
        defaults = {
            "community": {
                "title": "Willkommen in unserer Community",
                "subtitle": "Ein Ort zum Austauschen, Mitmachen und gemeinsamen Wachsen.",
                "body": "Schön, dass du da bist! Entdecke unsere Community, lerne neue Menschen kennen und werde Teil einer aktiven Gemeinschaft.",
                "button_text": "Community entdecken", "accent": "#55d9e8", "background_color": "#0b1824", "background_url": "https://images.unsplash.com/photo-1529156069898-49953e39b3ac?w=1800&q=85",
                "sections": [
                    {"type":"feature","heading":"Gemeinsam statt allein","text":"Bei uns stehen Respekt, Hilfsbereitschaft und ein freundlicher Umgang im Mittelpunkt."},
                    {"type":"feature","heading":"Finde deinen Platz","text":"Entdecke passende Themen, tausche dich aus und bring deine Ideen ein."},
                    {"type":"text","heading":"Unsere Regeln","text":"Sei freundlich, respektvoll und fair. Achte auf andere Mitglieder und halte dich an die Community-Regeln."},
                    {"type":"text","heading":"Werde Teil davon","text":"Wir freuen uns auf dich. Schau vorbei, stell dich vor und mach mit!"}
                ]},
            "gaming": {
                "title": "Play. Compete. Belong.",
                "subtitle": "Dein Team. Deine Spiele. Dein nächstes Level.",
                "body": "Willkommen im Team! Hier findest du Mitspieler, gemeinsame Events und den perfekten Ort für deine nächste Gaming-Session.",
                "button_text": "Team beitreten", "accent": "#a78bfa", "background_color": "#100d20", "background_url": "https://images.unsplash.com/photo-1542751371-adc38448a05e?w=1800&q=85",
                "sections": [
                    {"type":"feature","heading":"Unsere Games","text":"Entdecke unsere Spiele, finde Mitspieler und starte gemeinsam in die nächste Runde."},
                    {"type":"feature","heading":"Team & Community","text":"Lerne das Team kennen und werde Teil einer aktiven Gaming-Community."},
                    {"type":"text","heading":"Events & Turniere","text":"Freu dich auf gemeinsame Sessions, Community-Abende und spannende Wettbewerbe."},
                    {"type":"text","heading":"Bereit für dein nächstes Level?","text":"Tritt unserem Discord bei und spiel mit uns."}
                ]},
            "business": {
                "title": "Ideen, die weiterbringen.",
                "subtitle": "Durchdachte Lösungen. Klare Ergebnisse. Persönliche Zusammenarbeit.",
                "body": "Wir verbinden Erfahrung, Kreativität und einen klaren Blick für das Wesentliche, damit aus guten Ideen überzeugende Ergebnisse werden.",
                "button_text": "Kontakt aufnehmen", "accent": "#c7ad78", "background_color": "#161a1b", "background_url": "https://images.unsplash.com/photo-1497366754035-f200968a6e72?w=1800&q=85",
                "sections": [
                    {"type":"feature","heading":"Was wir anbieten","text":"Individuelle Leistungen, die zu deinen Zielen passen – transparent geplant und professionell umgesetzt."},
                    {"type":"feature","heading":"So arbeiten wir","text":"Wir hören zu, entwickeln einen klaren Plan und begleiten die Umsetzung Schritt für Schritt."},
                    {"type":"text","heading":"Qualität mit Anspruch","text":"Verlässliche Kommunikation, sorgfältige Arbeit und Lösungen, die langfristig überzeugen."},
                    {"type":"text","heading":"Lass uns sprechen","text":"Erzähl uns von deinem Vorhaben. Gemeinsam finden wir den passenden nächsten Schritt."}
                ]},
            "streamer": {
                "title": "Dein Stream. Deine Community.",
                "subtitle": "Live dabei sein, Highlights entdecken und gemeinsam wachsen.",
                "body": "Willkommen auf meiner Creator-Seite! Hier findest du aktuelle Streams, Highlights und alle Wege, mit mir in Kontakt zu bleiben.",
                "button_text": "Zum Live-Stream", "accent": "#ec65b5", "background_color": "#1a1020", "background_url": "https://images.unsplash.com/photo-1593305841991-05c297ba4575?w=1800&q=85",
                "sections": [
                    {"type":"image","heading":"Live auf Sendung","text":"Schau bei meinem nächsten Stream vorbei und werde Teil des Chats.","image_url":"https://images.unsplash.com/photo-1593305841991-05c297ba4575?w=1400&q=85"},
                    {"type":"feature","heading":"Stream-Zeiten","text":"Hier findest du aktuelle Termine und kommende Community-Sessions."},
                    {"type":"feature","heading":"Highlights & Clips","text":"Die besten Momente, spannende Runden und besondere Community-Augenblicke."},
                    {"type":"text","heading":"Folge mir","text":"Bleib auf deinen Lieblingsplattformen auf dem Laufenden und verpasse keine Updates."}
                ]},
            "portfolio": {
                "title": "Selected Work. Thoughtful Design.",
                "subtitle": "Kreative Ideen, klare Konzepte und Arbeiten mit Charakter.",
                "body": "Ich entwickle visuelle Erlebnisse mit Liebe zum Detail. Entdecke eine Auswahl meiner Arbeiten und erfahre mehr über meinen kreativen Prozess.",
                "button_text": "Projekt anfragen", "accent": "#d6b58a", "background_color": "#1d1b19", "background_url": "https://images.unsplash.com/photo-1497366754035-f200968a6e72?w=1800&q=85",
                "sections": [
                    {"type":"image","heading":"Ausgewählte Arbeiten","text":"Ein Einblick in aktuelle Projekte und visuelle Experimente.","image_url":"https://images.unsplash.com/photo-1497366754035-f200968a6e72?w=1400&q=85"},
                    {"type":"feature","heading":"Branding & Design","text":"Markenauftritte mit einer klaren visuellen Sprache und Wiedererkennungswert."},
                    {"type":"feature","heading":"Fotografie & Digital","text":"Bildwelten und digitale Gestaltung, die Geschichten erzählen."},
                    {"type":"text","heading":"Über mich","text":"Ich verbinde Neugier, Konzept und sorgfältige Gestaltung zu individuellen Ergebnissen."}
                ]},
            "restaurant": {
                "title": "Guter Geschmack. Gute Zeit.",
                "subtitle": "Frische Zutaten, ehrliche Küche und ein Platz zum Genießen.",
                "body": "Willkommen bei uns! Entdecke saisonale Küche, ausgewählte Getränke und eine entspannte Atmosphäre. Wir freuen uns auf deinen Besuch.",
                "button_text": "Tisch anfragen", "accent": "#e6a15b", "background_color": "#21160f", "background_url": "https://images.unsplash.com/photo-1517248135467-4c7edcad34c4?w=1800&q=85",
                "sections": [
                    {"type":"image","heading":"Aus unserer Küche","text":"Mit Liebe zubereitet und am liebsten gemeinsam genossen.","image_url":"https://images.unsplash.com/photo-1517248135467-4c7edcad34c4?w=1400&q=85"},
                    {"type":"feature","heading":"Unsere Speisekarte","text":"Saisonale Gerichte, frische Zutaten und wechselnde Empfehlungen."},
                    {"type":"feature","heading":"Öffnungszeiten","text":"Hier findest du unsere aktuellen Öffnungszeiten und Hinweise für deinen Besuch."},
                    {"type":"text","heading":"Finde uns","text":"Wir freuen uns auf dich. Kontaktiere uns für Reservierungen und Fragen."}
                ]},
            "event": {
                "title": "Ein Wochenende. Unvergessliche Momente.",
                "subtitle": "Musik, Menschen und Erlebnisse, die verbinden.",
                "body": "Mach dich bereit für ein besonderes Event. Entdecke das Programm, plane deinen Besuch und sei live dabei.",
                "button_text": "Tickets sichern", "accent": "#ff657a", "background_color": "#1d101c", "background_url": "https://images.unsplash.com/photo-1459749411175-04bf5292ceea?w=1800&q=85",
                "sections": [
                    {"type":"image","heading":"Das Event-Erlebnis","text":"Freu dich auf besondere Momente, starke Acts und eine großartige Atmosphäre.","image_url":"https://images.unsplash.com/photo-1459749411175-04bf5292ceea?w=1400&q=85"},
                    {"type":"feature","heading":"Programm","text":"Entdecke die Highlights und plane deine persönlichen Favoriten."},
                    {"type":"feature","heading":"Alle Infos","text":"Ort, Einlass, Anreise und wichtige Hinweise für deinen Besuch."},
                    {"type":"text","heading":"Sei dabei","text":"Sichere dir deinen Platz und erlebe das Event gemeinsam mit uns."}
                ]},
            "tech": {
                "title": "Weniger Aufwand. Mehr Möglichkeiten.",
                "subtitle": "Eine smarte Lösung für die nächste Stufe deines Projekts.",
                "body": "Wir machen komplexe Abläufe einfacher. Entdecke eine durchdachte Plattform, die dir hilft, produktiver zu arbeiten und deine Ziele zu erreichen.",
                "button_text": "Demo entdecken", "accent": "#49d6ed", "background_color": "#0b1722", "background_url": "https://images.unsplash.com/photo-1498050108023-c5249f4df085?w=1800&q=85",
                "sections": [
                    {"type":"image","heading":"Eine Plattform. Viele Möglichkeiten.","text":"Ein klarer Überblick und Werkzeuge, die sich deinem Workflow anpassen.","image_url":"https://images.unsplash.com/photo-1498050108023-c5249f4df085?w=1400&q=85"},
                    {"type":"feature","heading":"Einfach starten","text":"Ein intuitiver Einstieg bringt dich ohne Umwege zu deinen wichtigsten Funktionen."},
                    {"type":"feature","heading":"Alles im Blick","text":"Strukturiere Aufgaben, behalte Fortschritte im Blick und arbeite effizient zusammen."},
                    {"type":"text","heading":"Bereit loszulegen?","text":"Entdecke, wie die passende Lösung deinen Alltag erleichtern kann."}
                ]}
        }
        generated = defaults[template]
    title = generated.get("title", name)
    subtitle = generated.get("subtitle", prompt[:180] if prompt else "Willkommen auf meiner neuen Website.")
    body = generated.get("body", prompt or "Hier beginnt deine Website. Passe diesen Text im Editor an.")
    button_text = generated.get("button_text", "Kontakt aufnehmen")
    button_url = generated.get("button_url", "")
    accent = generated.get("accent", "#e5b94f")
    sections = generated.get("sections", [])
    if not isinstance(sections, list): sections = []
    sections = [dict(item, transparency=100) if isinstance(item, dict) else item for item in sections]
    if not button_url.startswith(("https://", "http://")): button_url = ""
    slug = slugify(name)
    now = int(time.time())
    with db() as conn:
        cur = conn.execute("""INSERT INTO projects(guild_id,owner_id,name,slug,prompt,title,subtitle,body,button_text,button_url,accent,published,created_at,updated_at,sections_json,background_color,background_url)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (session["guild_id"],session["user_id"],name,slug,prompt,title,subtitle,body,button_text,button_url,accent,0,now,now,json.dumps(sections, ensure_ascii=False),generated.get("background_color","#0b1020"),generated.get("background_url","")))
        project_id = cur.lastrowid
    return redirect(url_for("edit_project", project_id=project_id))

@app.route("/project/<int:project_id>/template-save", methods=["POST"])
def save_shared_template(project_id):
    gate = require_login()
    if gate: return gate
    check_csrf()
    project = project_for(project_id)
    name = request.form.get("template_name", "").strip()[:70]
    description = request.form.get("template_description", "").strip()[:180]
    if not name: abort(400)
    data = {key: project[key] for key in ("title","subtitle","body","button_text","button_url","accent","background_color","background_url","sections_json","pages_json")}
    with db() as conn:
        conn.execute("INSERT INTO shared_templates(owner_id,owner_name,name,description,data_json,created_at) VALUES(?,?,?,?,?,?)",
            (session["user_id"], session.get("username","IronWolf Nutzer")[:100], name, description, json.dumps(data,ensure_ascii=False), int(time.time())))
    return redirect(url_for("projects"))

@app.route("/template/<int:template_id>/create", methods=["POST"])
def create_from_shared_template(template_id):
    gate = require_login()
    if gate: return gate
    check_csrf()
    if not session.get("guild_id"): abort(403)
    with db() as conn:
        template = conn.execute("SELECT * FROM shared_templates WHERE id=?", (template_id,)).fetchone()
        if not template: abort(404)
        data = json.loads(template["data_json"])
        name = request.form.get("name", template["name"]).strip()[:80] or template["name"]
        slug = slugify(name) + "-" + secrets.token_hex(3)
        now = int(time.time())
        cur = conn.execute("""INSERT INTO projects(guild_id,owner_id,name,slug,prompt,title,subtitle,body,button_text,button_url,accent,published,created_at,updated_at,sections_json,background_color,background_url,pages_json)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (session["guild_id"],session["user_id"],name,slug,"Öffentliche IronWolf-Vorlage: "+template["name"],data.get("title",name),data.get("subtitle",""),data.get("body",""),data.get("button_text",""),data.get("button_url",""),data.get("accent","#8b7cff"),0,now,now,data.get("sections_json","[]"),data.get("background_color","#0b1020"),data.get("background_url",""),data.get("pages_json","[]")))
        conn.execute("UPDATE shared_templates SET uses=uses+1 WHERE id=?", (template_id,))
        project_id = cur.lastrowid
    return redirect(url_for("edit_project", project_id=project_id))

@app.route("/project/<int:project_id>")
def edit_project(project_id):
    gate = require_login()
    if gate: return gate
    return editor_page(project_for(project_id))

@app.route("/project/<int:project_id>/save", methods=["POST"])
def save_project(project_id):
    gate = require_login()
    if gate: return gate
    check_csrf()
    project_for(project_id)
    title = request.form.get("title", "").strip()[:100]
    subtitle = request.form.get("subtitle", "").strip()[:220]
    body = request.form.get("body", "").strip()[:12000]
    button_text = request.form.get("button_text", "").strip()[:50]
    button_url = request.form.get("button_url", "").strip()[:500]
    accent = request.form.get("accent", "#8b7cff")
    background_color = request.form.get("background_color", "#0b1020")
    background_url = request.form.get("background_url", "").strip()[:1000]
    brand_url = request.form.get("brand_url", "https://ironwolf-bot.up.railway.app").strip()[:500]
    if not title or not re.fullmatch(r"#[0-9a-fA-F]{6}", accent): abort(400)
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", background_color): abort(400)
    if button_url and not button_url.startswith(("https://", "http://")): abort(400)
    if background_url and not (background_url.startswith("/uploads/") or re.fullmatch(r"https://images\.unsplash\.com/[^ ]+", background_url)): abort(400)
    if not re.match(r"^https://[^ ]+$", brand_url): abort(400)
    try:
        pages = json.loads(request.form.get("pages_json", "[]"))
        if not isinstance(pages, list) or len(pages) > 20: raise ValueError()
        clean_pages = []
        for page in pages:
            if not isinstance(page, dict): continue
            page_sections = page.get("sections", [])
            if not isinstance(page_sections, list): page_sections = []
            clean_page_sections = []
            for item in page_sections[:12]:
                if not isinstance(item, dict): continue
                kind = item.get("type", "text")
                if kind not in ("text", "feature", "image", "button"): kind = "text"
                image_url = str(item.get("image_url") or "")[:1000]
                if image_url and not (image_url.startswith("https://") or image_url.startswith("/uploads/")): image_url = ""
                button_url = str(item.get("button_url") or "")[:500]
                if button_url and not button_url.startswith(("https://", "http://")): button_url = ""
                clean_page_sections.append({"type":kind,"heading":str(item.get("heading") or "")[:120],"text":str(item.get("text") or "")[:3000],"image_url":image_url,"button_text":str(item.get("button_text") or "")[:80],"button_url":button_url,"transparency":max(0,min(100,int(item.get("transparency",100) if item.get("transparency") is not None else 100)))})
            clean_pages.append({"name":str(page.get("name") or "Seite")[:60],"title":str(page.get("title") or "")[:100],"subtitle":str(page.get("subtitle") or "")[:220],"body":str(page.get("body") or "")[:12000],"sections":clean_page_sections})
        pages_json = json.dumps(clean_pages, ensure_ascii=False)
    except (ValueError, TypeError):
        abort(400, "Ungültige Seitenstruktur.")
    try:
        sections = json.loads(request.form.get("sections_json", "[]"))
        if not isinstance(sections, list): raise ValueError()
        clean_sections = []
        for item in sections[:12]:
            if not isinstance(item, dict): continue
            kind = item.get("type", "text")
            if kind not in ("text", "feature", "image", "button"): kind = "text"
            image_url = str(item.get("image_url") or "")[:1000]
            if image_url and not (image_url.startswith("https://") or image_url.startswith("/uploads/")): image_url = ""
            button_url = str(item.get("button_url") or "")[:500]
            if button_url and not button_url.startswith(("https://", "http://")): button_url = ""
            clean_sections.append({"type": kind, "heading": str(item.get("heading") or "")[:120],
                "text": str(item.get("text") or "")[:3000], "image_url": image_url,
                "button_text": str(item.get("button_text") or "")[:80], "button_url": button_url, "transparency": max(0, min(100, int(item.get("transparency", 100) if item.get("transparency") is not None else 100)))})
    except (ValueError, TypeError):
        abort(400, "Ungültige Seitenbereiche.")
    with db() as conn:
        conn.execute("""UPDATE projects SET title=?,subtitle=?,body=?,button_text=?,button_url=?,accent=?,background_color=?,background_url=?,brand_url=?,updated_at=?,sections_json=?,pages_json=?
            WHERE id=? AND guild_id=? AND owner_id=?""",
            (title,subtitle,body,button_text,button_url,accent,background_color,background_url,brand_url,int(time.time()),json.dumps(clean_sections, ensure_ascii=False),pages_json,project_id,session["guild_id"],session["user_id"]))
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify({"success": True, "message": "Website erfolgreich gespeichert."})
    return editor_page(project_for(project_id), "Änderungen gespeichert.")

@app.route("/project/<int:project_id>/analyze-discord", methods=["GET"])
def analyze_discord_project(project_id):
    gate = require_login()
    if gate: return jsonify({"error": "Bitte zuerst anmelden."}), 401
    project_for(project_id)
    supplied = request.headers.get("X-CSRF-Token", "")
    if not secrets.compare_digest(supplied, session.get("csrf", "")):
        return jsonify({"error": "Sicherheitsprüfung fehlgeschlagen."}), 400
    try:
        response = requests.get(BOT_API + "/internal/website-builder/guild/" + str(session.get("guild_id")) + "/analysis",
            headers={"Authorization": "Bearer " + BOT_TOKEN}, timeout=12)
        response.raise_for_status()
        return jsonify({"analysis": response.json()})
    except (requests.RequestException, ValueError):
        return jsonify({"error": "Discord-Serverdaten konnten nicht geladen werden. Prüfe, ob IronWolf online ist."}), 503


@app.route("/project/<int:project_id>/ai-edit", methods=["POST"])
def ai_edit_project(project_id):
    gate = require_login()
    if gate: return jsonify({"error": "Bitte zuerst anmelden."}), 401
    project = project_for(project_id)
    supplied = request.headers.get("X-CSRF-Token", "")
    if not secrets.compare_digest(supplied, session.get("csrf", "")):
        return jsonify({"error": "Sicherheitsprüfung fehlgeschlagen. Bitte Seite neu laden."}), 400
    data = request.get_json(silent=True) or {}
    prompt = str(data.get("prompt") or "").strip()[:1200]
    if not prompt: return jsonify({"error": "Bitte eine Änderungsanweisung eingeben."}), 400
    current = {
        "title": project["title"], "subtitle": project["subtitle"], "body": project["body"],
        "button_text": project["button_text"], "button_url": project["button_url"],
        "accent": project["accent"], "background_color": project["background_color"],
        "background_url": project["background_url"],
        "sections": json.loads(project["sections_json"] or "[]")
    }
    active_page = data.get("active_page")
    if isinstance(active_page, dict):
        current.update({key: active_page[key] for key in ("title", "subtitle", "body", "sections") if key in active_page})
    brief = ("BEARBEITUNG EINER BESTEHENDEN WEBSITE. Der folgende JSON-Stand ist der aktuelle Inhalt. "
        "Ändere ausschließlich, was der Nutzer ausdrücklich verlangt. Bewahre alle anderen Daten exakt. "
        "Aktueller Stand: " + json.dumps(current, ensure_ascii=False) +
        ". Nutzeranweisung (maßgeblich): " + prompt)
    conversation = data.get("conversation") if isinstance(data.get("conversation"), list) else []
    conversation = [{"role": str(item.get("role"))[:10], "text": str(item.get("text") or "")[:1200]} for item in conversation[-12:] if isinstance(item, dict) and item.get("role") in ("user", "assistant")]
    if conversation:
        brief += "\\nBisheriger Gesprächsverlauf (für Rückfragen und Bezugnahmen berücksichtigen): " + json.dumps(conversation, ensure_ascii=False)
    image_urls = data.get("image_urls") if isinstance(data.get("image_urls"), list) else []
    image_urls = [str(x)[:200] for x in image_urls[:10] if str(x).startswith("/uploads/")]
    brief += "\\nVom Nutzer hochgeladene Bilder sind als Bilddaten beigefügt. Verwende diese exakten Bildpfade passend in image_url: " + json.dumps(image_urls, ensure_ascii=False) + ". Erfinde keine Bild-URLs."
    generated = generate_site_content(brief, project["name"], image_urls=image_urls)
    if not generated:
        return jsonify({"error": "Der KI-Dienst ist gerade nicht verfügbar. Prüfe den Gemini-API-Schlüssel."}), 503
    fields = {key: generated[key] for key in ("title", "subtitle", "body", "button_text", "button_url", "accent")}
    fields["button_url"] = ""
    clean_sections = generated.get("sections", [])
    for section in clean_sections:
        section["button_url"] = ""
        if section.get("type") == "button":
            section["type"] = "text"
    return jsonify({"message": generated.get("assistant_message", "Ich habe deine Website aktualisiert."), "fields": fields, "sections": clean_sections})

@app.route("/project/<int:project_id>/upload", methods=["POST"])
def upload_project_image(project_id):
    gate = require_login()
    if gate: return jsonify({"error": "Bitte zuerst anmelden."}), 401
    project_for(project_id)
    if not secrets.compare_digest(request.form.get("csrf", ""), session.get("csrf", "")):
        return jsonify({"error": "Sicherheitsprüfung fehlgeschlagen."}), 400
    image = request.files.get("image")
    if not image or not image.filename:
        return jsonify({"error": "Keine Bilddatei ausgewählt."}), 400
    allowed = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}
    extension = allowed.get(image.mimetype)
    if not extension:
        return jsonify({"error": "Erlaubt sind PNG, JPG und WebP."}), 400
    if request.content_length and request.content_length > 10 * 1024 * 1024 + 65536:
        return jsonify({"error": "Das Bild darf maximal 10 MB groß sein."}), 413
    filename = secrets.token_hex(18) + extension
    image.save(UPLOAD_DIR / filename)
    return jsonify({"url": "/uploads/" + filename})

@app.route("/project/<int:project_id>/upload-chunk", methods=["POST"])
def upload_project_image_chunk(project_id):
    gate = require_login()
    if gate: return jsonify({"error": "Bitte zuerst anmelden."}), 401
    project_for(project_id)
    if not secrets.compare_digest(request.form.get("csrf", ""), session.get("csrf", "")):
        return jsonify({"error": "Sicherheitsprüfung fehlgeschlagen."}), 400
    upload_id = request.form.get("upload_id", "")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{8,80}", upload_id):
        return jsonify({"error": "Ungültige Upload-ID."}), 400
    try:
        index = int(request.form.get("chunk_index", "-1"))
        total_chunks = int(request.form.get("total_chunks", "0"))
        total_size = int(request.form.get("total_size", "0"))
    except ValueError:
        return jsonify({"error": "Ungültige Upload-Daten."}), 400
    mime = request.form.get("mime_type", "")
    extensions = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}
    if mime not in extensions:
        return jsonify({"error": "Erlaubt sind PNG, JPG und WebP."}), 400
    if total_size < 1 or total_size > MAX_IMAGE_BYTES:
        return jsonify({"error": "Das Bild darf maximal 500 MB groß sein."}), 413
    expected_chunks = (total_size + UPLOAD_CHUNK_BYTES - 1) // UPLOAD_CHUNK_BYTES
    if total_chunks != expected_chunks or index < 0 or index >= total_chunks:
        return jsonify({"error": "Ungültige Chunk-Aufteilung."}), 400
    chunk = request.files.get("chunk")
    if not chunk:
        return jsonify({"error": "Upload-Teil fehlt."}), 400
    chunk_path = CHUNK_DIR / (upload_id + "_" + str(index) + ".part")
    chunk.save(chunk_path)
    expected_chunk_size = min(UPLOAD_CHUNK_BYTES, total_size - index * UPLOAD_CHUNK_BYTES)
    try:
        if chunk_path.stat().st_size != expected_chunk_size:
            chunk_path.unlink(missing_ok=True)
            return jsonify({"error": "Die Upload-Daten sind unvollständig. Bitte erneut versuchen."}), 400
    except OSError:
        return jsonify({"error": "Upload konnte nicht geprüft werden."}), 400
    if index != total_chunks - 1:
        return jsonify({"received": index + 1, "total": total_chunks})
    filename = secrets.token_hex(18) + extensions[mime]
    final_path = UPLOAD_DIR / filename
    try:
        written = 0
        with final_path.open("wb") as output:
            for part_index in range(total_chunks):
                part_path = CHUNK_DIR / (upload_id + "_" + str(part_index) + ".part")
                if not part_path.exists():
                    raise FileNotFoundError("Upload-Teil fehlt")
                with part_path.open("rb") as part:
                    while True:
                        block = part.read(1024 * 1024)
                        if not block:
                            break
                        written += len(block)
                        output.write(block)
        if written != total_size:
            raise ValueError("Dateigröße stimmt nicht")
        with final_path.open("rb") as uploaded:
            signature = uploaded.read(16)
        valid_signature = (
            (mime == "image/png" and signature.startswith(b"\\x89PNG\\r\\n\\x1a\\n")) or
            (mime == "image/jpeg" and signature.startswith(b"\\xff\\xd8\\xff")) or
            (mime == "image/webp" and len(signature) >= 12 and signature[:4] == b"RIFF" and signature[8:12] == b"WEBP")
        )
        if not valid_signature:
            raise ValueError("Dateiinhalt passt nicht zum Bildformat")
    except (OSError, ValueError):
        final_path.unlink(missing_ok=True)
        return jsonify({"error": "Upload unvollständig. Bitte erneut versuchen."}), 400
    finally:
        for part_index in range(total_chunks):
            (CHUNK_DIR / (upload_id + "_" + str(part_index) + ".part")).unlink(missing_ok=True)
    return jsonify({"url": "/uploads/" + filename, "size": written})


@app.route("/uploads/<path:filename>")
def uploaded_image(filename):
    if not re.fullmatch(r"[a-f0-9]{36}\.(png|jpg|webp)", filename):
        abort(404)
    return send_from_directory(UPLOAD_DIR, filename, max_age=31536000)

@app.route("/project/<int:project_id>/delete", methods=["POST"])
def delete_project(project_id):
    gate = require_login()
    if gate: return gate
    check_csrf()
    project_for(project_id)
    with db() as conn:
        conn.execute("DELETE FROM projects WHERE id=? AND guild_id=? AND owner_id=?",
            (project_id, session["guild_id"], session["user_id"]))
    return redirect(url_for("projects"))

@app.route("/project/<int:project_id>/publish", methods=["POST"])
def publish_project(project_id):
    gate = require_login()
    if gate: return gate
    check_csrf()
    project_for(project_id)
    with db() as conn:
        conn.execute("UPDATE projects SET published=CASE WHEN published=1 THEN 0 ELSE 1 END,updated_at=? WHERE id=? AND guild_id=? AND owner_id=?",
            (int(time.time()),project_id,session["guild_id"],session["user_id"]))
    return redirect(url_for("edit_project", project_id=project_id))

@app.route("/preview/<slug>")
def preview(slug):
    with db() as conn:
        project = conn.execute("SELECT * FROM projects WHERE slug=?", (slug,)).fetchone()
    if project is None or project["owner_id"] != session.get("user_id") or project["guild_id"] != session.get("guild_id"):
        abort(404)
    return render_site(project, preview=True)

@app.route("/site/<slug>")
def published_site(slug):
    with db() as conn:
        project = conn.execute("SELECT * FROM projects WHERE slug=? AND published=1", (slug,)).fetchone()
    if project is None: abort(404)
    return render_site(project)

@app.route("/logout", methods=["POST"])
def logout():
    check_csrf()
    session.clear()
    return redirect(url_for("index"))

@app.errorhandler(404)
def not_found(_error):
    return shell('<div class="card"><h1>Seite nicht gefunden</h1><p>Dieser Link ist nicht verfügbar.</p><a href="/">Zur Startseite</a></div>'), 404

if __name__ == "__main__":
    init_db()
    port = int(os.getenv("PORT", "8081"))
    print(f"[WEBSITE BUILDER] Starting on 0.0.0.0:{port}", flush=True)
    serve(app, host="0.0.0.0", port=port, threads=8)