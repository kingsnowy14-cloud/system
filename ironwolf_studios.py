"""IronWolf Studios: user-managed public server websites."""
import html
import json
import os
import re
import secrets
import threading
import requests
from pathlib import Path
from urllib.parse import urlparse

from flask import abort, redirect, request, session, url_for
from PIL import Image, UnidentifiedImageError
from storage import DATA_DIR, data_path

_STORE = data_path("ironwolf_studios_sites.json")
_MEDIA = DATA_DIR / "ironwolf_studios_media"
_MEDIA.mkdir(parents=True, exist_ok=True)
_LOCK = threading.RLock()
_MAX_IMAGES = 8
_MAX_IMAGE_BYTES = 4 * 1024 * 1024
_ALLOWED_FORMATS = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif"}


def _read():
    try:
        value = json.loads(_STORE.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write(value):
    temporary = _STORE.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, _STORE)


def _slug(value):
    value = str(value or "").strip().lower()
    value = re.sub(r"[^a-z0-9-]+", "-", value)
    value = re.sub(r"-{2,}", "-", value).strip("-")
    return value[:48].strip("-")


def _safe_url(value):
    parsed = urlparse(str(value or "").strip())
    return parsed.geturl() if parsed.scheme in {"https", "http"} and parsed.netloc and not parsed.username and not parsed.password else ""


def _discord_invite(value):
    target = _safe_url(value)
    parsed = urlparse(target)
    host = (parsed.hostname or "").lower()
    if host not in {"discord.gg", "www.discord.gg", "discord.com", "www.discord.com"}:
        return ""
    if host.endswith("discord.com") and not parsed.path.startswith("/invite/"):
        return ""
    if host.endswith("discord.gg") and not parsed.path.strip("/"):
        return ""
    return target


def _links(raw):
    result = []
    for line in str(raw or "").splitlines()[:20]:
        if "|" not in line:
            continue
        label, target = line.split("|", 1)
        target = _safe_url(target)
        label = label.strip()[:60]
        if label and target:
            result.append({"label": label, "url": target})
    return result


def _upload_images(files, current):
    saved = list(current or [])
    for upload in files:
        if not upload or not upload.filename:
            continue
        raw = upload.read(_MAX_IMAGE_BYTES + 1)
        if len(raw) > _MAX_IMAGE_BYTES:
            raise ValueError("Jedes Bild darf höchstens 4 MB groß sein.")
        try:
            from io import BytesIO
            with Image.open(BytesIO(raw)) as image:
                image_format = image.format
                if image_format not in _ALLOWED_FORMATS:
                    raise ValueError("Erlaubt sind JPG, PNG, WEBP und GIF.")
                image.verify()
            with Image.open(BytesIO(raw)) as image:
                image.load()
                if image.width > 5000 or image.height > 5000 or image.width * image.height > 16_000_000:
                    raise ValueError("Das Bild ist zu groß aufgelöst (maximal 16 Megapixel).")
                filename = secrets.token_hex(16) + "." + _ALLOWED_FORMATS[image_format]
                destination = _MEDIA / filename
                if image_format == "GIF":
                    image.save(destination, format="GIF")
                else:
                    image.convert("RGB" if image.mode not in ("RGBA", "LA") else "RGBA").save(
                        destination, format="PNG" if image.mode in ("RGBA", "LA") else "JPEG",
                        quality=88, optimize=True
                    )
                    filename = destination.stem + (".png" if image.mode in ("RGBA", "LA") else ".jpg")
                    destination = _MEDIA / filename
                saved.append("/studios-media/" + filename)
        except (UnidentifiedImageError, OSError) as exc:
            raise ValueError("Eine Datei ist kein gültiges Bild.") from exc
    if len(saved) > _MAX_IMAGES:
        raise ValueError("Maximal 8 Bilder pro Website.")
    return saved



def _generate_site(prompt, description, guild_name):
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("Die KI ist noch nicht verbunden. Auf Railway muss GEMINI_API_KEY gesetzt werden.")
    system_prompt = (
        "Du bist ein professioneller deutscher Webdesigner. Erstelle eine fertige Discord-Community-Website. "
        "Antworte ausschließlich als JSON mit title, description, about, pages (1 bis 5 Objekte mit title "
        "und content) und links (Objekte mit label und url). Erfinde keine URLs oder Fakten. "
        "Erstelle eine moderne, ansprechende Website mit maximal 5 klar abgegrenzten Seiten."
    )
    model = os.getenv("GEMINI_MODEL", "gemini-2.0-flash")
    response = requests.post(
        "https://generativelanguage.googleapis.com/v1beta/models/" + model +
        ":generateContent?key=" + api_key,
        headers={"Content-Type": "application/json"},
        json={"systemInstruction": {"parts": [{"text": system_prompt}]},
              "contents": [{"role": "user", "parts": [{"text":
                  "Discord-Server: " + guild_name +
                  "\\nServerbeschreibung: " + description[:3000] +
                  "\\nDesignwunsch: " + prompt[:3000] +
                  "\\nErstelle maximal fünf Seiten."}]}],
              "generationConfig": {"responseMimeType": "application/json", "temperature": 0.7}},
        timeout=45)
    response.raise_for_status()
    text = response.json()["candidates"][0]["content"]["parts"][0]["text"]
    data = json.loads(text)
    raw_pages = data.get("pages") if isinstance(data.get("pages"), list) else []
    pages = [{"title": str(p.get("title", "Seite"))[:70],
              "content": str(p.get("content", ""))[:10000]}
             for p in raw_pages[:5] if isinstance(p, dict)]
    if not pages:
        pages = [{"title": "Startseite", "content": str(data.get("about") or description)[:10000]}]
    data["pages"] = pages
    data["title"] = str(data.get("title") or guild_name)[:90]
    data["description"] = str(data.get("description") or description)[:300]
    data["about"] = str(data.get("about") or description)[:6000]
    data["links"] = [x for x in data.get("links", [])[:20] if isinstance(x, dict)]
    return data


def _page(site, page_num=1):
    title = html.escape(site.get("title") or "Community")
    description = html.escape(site.get("description") or "")
    about = html.escape(site.get("about") or "").replace("\n", "<br>")
    pages = site.get("pages") if isinstance(site.get("pages"), list) else []
    pages = pages[:5]
    if pages:
        page_num = max(1, min(int(page_num or 1), len(pages)))
        current_page = pages[page_num - 1]
        page_title = html.escape(str(current_page.get("title", "Seite")))
        page_content = html.escape(str(current_page.get("content", ""))).replace("\n", "<br>")
    else:
        page_title, page_content = "Über uns", about
    page_nav = "".join(
        '<a class="page-link" href="/sites/' + html.escape(site.get("slug", ""), quote=True) +
        '/' + str(i) + '">' + html.escape(str(p.get("title", "Seite"))) + '</a>'
        for i, p in enumerate(pages, 1)
    )
    accent = site.get("accent") if re.fullmatch(r"#[0-9a-fA-F]{6}", str(site.get("accent", ""))) else "#58c7ff"
    hero = site.get("hero_image") or ""
    hero_html = f'<div class="hero-image"><img src="{html.escape(hero, quote=True)}" alt=""></div>' if hero else ""
    gallery = "".join(
        f'<figure><img loading="lazy" src="{html.escape(src, quote=True)}" alt="{title}"></figure>'
        for src in site.get("images", []) if isinstance(src, str) and src.startswith("/studios-media/")
    )
    links = "".join(
        f'<a class="link-card" href="{html.escape(item["url"], quote=True)}" target="_blank" rel="noopener noreferrer">{html.escape(item["label"])} <span>↗</span></a>'
        for item in site.get("links", []) if isinstance(item, dict) and _safe_url(item.get("url"))
    )
    invite = _discord_invite(site.get("discord_invite"))
    invite_html = (
        f'<a class="discord-invite" href="{html.escape(invite, quote=True)}" target="_blank" rel="noopener noreferrer">💬 Discord beitreten</a>'
        if invite else '<span class="invite-missing">Discord-Invite folgt</span>'
    )
    return f"""<!doctype html><html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} · IronWolf Studios</title><meta name="description" content="{description[:300]}">
<meta property="og:title" content="{title}"><meta property="og:description" content="{description[:300]}">
<style>
:root{{--accent:{accent};--bg:#080d18;--panel:#101c2c;--muted:#a9bacb}}
*{{box-sizing:border-box}}body{{margin:0;background:radial-gradient(ellipse at 50% -10%,color-mix(in srgb,var(--accent) 23%,transparent),transparent 42%),var(--bg);color:#f4f8fc;font:16px/1.7 Inter,system-ui,sans-serif}}
nav{{position:sticky;top:0;background:#080d18dd;backdrop-filter:blur(16px);border-bottom:1px solid #ffffff18;padding:17px max(22px,calc((100vw - 1100px)/2));font-weight:900;letter-spacing:1px}}
nav span{{color:var(--accent)}}main{{max-width:1100px;margin:48px auto;padding:0 22px 80px}}
.hero{{padding:clamp(28px,6vw,72px);border:1px solid color-mix(in srgb,var(--accent) 35%,transparent);border-radius:26px;background:linear-gradient(135deg,#14263a,#0d1726);box-shadow:0 24px 80px #0006}}
.eyebrow{{color:var(--accent);font-size:12px;font-weight:900;letter-spacing:2px;text-transform:uppercase}}
h1{{font-size:clamp(38px,7vw,72px);line-height:1.04;margin:14px 0}}.lead{{color:var(--muted);font-size:18px;max-width:760px}}
.hero-image{{margin-top:28px;max-height:430px;overflow:hidden;border-radius:18px}}.hero-image img{{width:100%;max-height:430px;object-fit:cover;display:block}}
section{{margin-top:34px;padding:28px;border:1px solid #ffffff16;border-radius:20px;background:var(--panel)}}h2{{margin:0 0 14px;font-size:25px}}
.gallery{{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:14px}}figure{{margin:0;overflow:hidden;border-radius:14px;background:#0004}}figure img{{width:100%;height:230px;object-fit:cover;display:block}}
.links{{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px}}.link-card{{padding:16px;border:1px solid color-mix(in srgb,var(--accent) 30%,transparent);border-radius:13px;background:#ffffff08;color:#f4f8fc;text-decoration:none;font-weight:800}}.link-card span{{float:right;color:var(--accent)}}
footer{{text-align:center;color:#71869a;font-size:12px;padding:28px;border-top:1px solid #ffffff12}}footer strong{{color:#a7dfff}}
.discord-invite{{display:inline-block;margin-top:12px;padding:10px 20px;border-radius:999px;background:var(--accent);color:#07111d;text-decoration:none;font-weight:900;font-size:14px}}
.invite-missing{{display:block;margin-top:10px;color:#71869a}}
.page-nav{{display:flex;flex-wrap:wrap;gap:10px;margin:20px 0}}.page-link{{color:var(--accent);padding:9px 14px;border:1px solid #ffffff22;border-radius:999px;text-decoration:none}}
@media(max-width:600px){{main{{margin:24px auto}}section{{padding:20px}}}}
</style></head><body><nav>🐺 IRONWOLF <span>STUDIOS</span></nav><main><div class="page-nav">{page_nav}</div>
<header class="hero"><div class="eyebrow">Community website</div><h1>{title}</h1><p class="lead">{description}</p>{hero_html}</header>
<section><h2>{page_title}</h2><p>{page_content}</p></section>
{('<section><h2>Galerie</h2><div class="gallery">'+gallery+'</div></section>') if gallery else ''}
{('<section><h2>Links & Community</h2><div class="links">'+links+'</div></section>') if links else ''}
</main><footer>Made with <strong>IronWolf Studios</strong><br>{invite_html}</footer></body></html>"""


def register(app, authorized_guild, require_login, csrf_ok, csrf_field, render):
    @app.route("/guild/<guild_id>/website", methods=["GET", "POST"])
    def ironwolf_studios_editor(guild_id):
        guild, response = authorized_guild(guild_id)
        if response:
            return response
        key = str(guild.id)
        with _LOCK:
            store = _read()
            site = dict(store.get(key) or {})
        if request.method == "POST":
            if not csrf_ok():
                abort(400, "CSRF-Prüfung fehlgeschlagen. Bitte Seite neu laden.")
            title = request.form.get("title", "").strip()[:90] or guild.name
            description = request.form.get("description", "").strip()[:3000]
            about = request.form.get("about", "").strip()[:6000]
            ai_prompt = request.form.get("ai_prompt", "").strip()[:3000]
            slug = _slug(request.form.get("slug") or guild.name)
            if not slug:
                abort(400, "Bitte gib einen gültigen Website-Namen ein.")
            with _LOCK:
                store = _read()
                for other_id, other in store.items():
                    if other_id != key and isinstance(other, dict) and other.get("slug") == slug:
                        abort(409, "Dieser Website-Link ist bereits vergeben. Wähle einen anderen Namen.")
            discord_invite = _discord_invite(request.form.get("discord_invite", ""))
            if not discord_invite:
                abort(400, "Bitte gib einen gültigen Discord-Invite-Link ein (discord.gg/... oder discord.com/invite/...).")
            accent = request.form.get("accent", "#58c7ff")
            if not re.fullmatch(r"#[0-9a-fA-F]{6}", accent):
                abort(400, "Ungültige Akzentfarbe.")
            try:
                images = _upload_images(request.files.getlist("images"), site.get("images", []))
                hero_images = _upload_images([request.files.get("hero_image")], [site["hero_image"]] if site.get("hero_image") else [])
            except ValueError as exc:
                abort(400, str(exc))
            hero_image = hero_images[-1] if hero_images else ""
            if ai_prompt:
                try:
                    generated = _generate_site(ai_prompt, description, guild.name)
                except requests.RequestException:
                    abort(502, "Die KI konnte gerade nicht erreicht werden. Bitte versuche es erneut.")
                except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
                    abort(400, str(exc) or "Die KI-Antwort konnte nicht verarbeitet werden.")
                title = generated["title"]
                description = generated["description"]
                about = generated["about"]
                generated_pages = generated["pages"]
                generated_links = generated["links"]
            else:
                generated_pages = site.get("pages", [])[:5]
                generated_links = _links(request.form.get("links", ""))
            updated = {
                "guild_id": key, "guild_name": guild.name, "slug": slug,
                "title": title, "description": description, "about": about,
                "accent": accent, "hero_image": hero_image,
                "discord_invite": discord_invite,
                "images": images, "links": _links(request.form.get("links", "")) or generated_links,
                "pages": generated_pages[:5],
                "updated_by": str(session.get("user_id", "")),
            }
            with _LOCK:
                store = _read()
                store[key] = updated
                _write(store)
            return redirect(url_for("ironwolf_studios_editor", guild_id=key, saved="1"))
        link_text = "\n".join(f'{item.get("label","")} | {item.get("url","")}' for item in site.get("links", []) if isinstance(item, dict))
        saved = '<div class="notice">Website gespeichert. <a target="_blank" rel="noopener" href="/sites/' + html.escape(site.get("slug", ""), quote=True) + '">Öffentliche Website öffnen ↗</a></div>' if request.args.get("saved") and site else ""
        preview = ('<p class="muted">Dein öffentlicher Link: <code>' + html.escape(request.host_url.rstrip("/") + "/sites/" + site.get("slug", "")) + '</code></p>') if site else ""
        body = (
            '<span class="pill">IRONWOLF STUDIOS</span><h1 style="margin-top:12px">🌐 Server-Website erstellen</h1>'
            '<p class="muted">Gestalte eine öffentliche Website für <strong>' + html.escape(guild.name) + '</strong>. Änderungen werden direkt veröffentlicht.</p>'
            + saved + preview + '<section class="card"><form method="post" enctype="multipart/form-data">' + csrf_field()
            + '<label>Website-Name</label><input name="title" maxlength="90" required value="' + html.escape(site.get("title", guild.name), quote=True) + '">'
            + '<label>Dein Website-Link (nur Kleinbuchstaben, Zahlen und Bindestriche)</label><input name="slug" maxlength="48" required value="' + html.escape(site.get("slug", _slug(guild.name)), quote=True) + '">'
            + '<label>Serverbeschreibung</label><textarea name="description" maxlength="3000" rows="3" placeholder="Beschreibe deinen Discord-Server...">' + html.escape(site.get("description", "")) + '</textarea>'
            + '<label>Dein KI-Prompt – wie soll die Website aussehen?</label><textarea name="ai_prompt" maxlength="3000" rows="5" placeholder="Erstelle eine moderne Gaming-Website mit Startseite, Regeln, Team und FAQ..."></textarea>'
            + '<p class="muted">Die KI erstellt Texte und bis zu 5 Seiten. Prompt leer lassen, um die bestehende Website nur zu speichern.</p>'
            + '<label>Discord-Invite-Link (Pflichtfeld)</label><input name="discord_invite" type="url" required placeholder="https://discord.gg/deinserver" value="' + html.escape(site.get("discord_invite", ""), quote=True) + '">'
            + '<p class="muted">Dieser Link erscheint als „Discord beitreten“-Button direkt unter „Made with IronWolf Studios“.</p>'
            + '<label>Zusätzliche Infos (optional)</label><textarea name="about" maxlength="6000" rows="4">' + html.escape(site.get("about", "")) + '</textarea>'
            + '<label>Akzentfarbe</label><input type="color" name="accent" value="' + html.escape(site.get("accent", "#58c7ff"), quote=True) + '">'
            + '<label>Titelbild / Banner (JPG, PNG, WEBP, GIF; max. 4 MB)</label><input type="file" name="hero_image" accept="image/jpeg,image/png,image/webp,image/gif">'
            + '<label>Weitere Bilder (maximal 8 insgesamt, je 4 MB)</label><input type="file" name="images" accept="image/jpeg,image/png,image/webp,image/gif" multiple>'
            + '<label>Externe Links – eine Zeile pro Link: Name | https://adresse</label><textarea name="links" rows="5" placeholder="Discord | https://discord.gg/...&#10;YouTube | https://youtube.com/...">' + html.escape(link_text) + '</textarea>'
            + '<button type="submit">✨ Mit KI erstellen / aktualisieren</button></form></section>'
            + '<section class="card"><h2>📌 Hinweis</h2><p>Die Website ist öffentlich erreichbar. Du kannst nur Websites für Discord-Server bearbeiten, bei denen du Server verwalten oder Administrator bist und auf denen IronWolf läuft. Der Footer „Made with IronWolf Studios“ bleibt auf jeder Seite sichtbar.</p></section>'
        )
        return render(guild.name + " · IronWolf Studios", body)

    @app.route("/sites/<slug>")
    @app.route("/sites/<slug>/<int:page_num>")
    def ironwolf_studios_public(slug, page_num=1):
        slug = _slug(slug)
        if not slug:
            abort(404)
        with _LOCK:
            site = next((dict(value) for value in _read().values() if isinstance(value, dict) and value.get("slug") == slug), None)
        if not site:
            abort(404)
        pages = site.get("pages") if isinstance(site.get("pages"), list) else []
        if page_num < 1 or (pages and page_num > min(5, len(pages))) or (not pages and page_num > 1):
            abort(404)
        return _page(site, page_num)

    @app.route("/studios-media/<path:filename>")
    def ironwolf_studios_media(filename):
        if not re.fullmatch(r"[a-f0-9]{32}\.(?:jpg|png|gif|webp)", filename):
            abort(404)
        path = _MEDIA / filename
        if not path.is_file():
            abort(404)
        from flask import send_from_directory
        response = send_from_directory(_MEDIA, filename, conditional=True)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "public, max-age=86400"
        return response


    @app.after_request
    def ironwolf_studios_navigation_link(response):
        # The builder shortcut belongs only in an authenticated, authorized
        # Discord server dashboard, never on the public landing page.
        match = re.match(r"^/guild/(\d+)(?:/|$)", request.path)
        if (
            match
            and session.get("access_token")
            and response.status_code == 200
            and response.mimetype == "text/html"
        ):
            try:
                guild, denied = authorized_guild(match.group(1))
                if guild is None or denied is not None:
                    return response
                page = response.get_data(as_text=True)
                marker = "</nav>"
                link = (
                    '<a class="nav-server" href="/guild/' +
                    html.escape(match.group(1), quote=True) +
                    '/website">🌐 IronWolf Studios</a>'
                )
                if marker in page and "/website\">🌐 IronWolf Studios</a>" not in page:
                    response.set_data(page.replace(marker, link + marker, 1))
            except Exception:
                # A failed permission check must never expose the builder link.
                pass
        return response
