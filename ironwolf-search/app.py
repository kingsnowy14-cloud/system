import os
import re
import requests
from flask import Flask, request, render_template_string
from bs4 import BeautifulSoup
from urllib.parse import quote_plus

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "ironwolf-search-local")
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; IronWolfSearch/1.0; +https://ironwolf-search.up.railway.app)"}

PAGE = r"""<!doctype html>
<html lang="{{ 'de' if lang == 'de' else 'en' }}">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{ 'IronWolf Suche' if lang == 'de' else 'IronWolf Search' }}</title>
<meta name="description" content="IronWolf Search — search the web.">
<style>
:root{color-scheme:dark;--bg:#080d18;--panel:#111a2b;--muted:#9ba9c0;--blue:#6ea8ff;--line:#25334b}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at 50% 0%,#172b4c 0,transparent 48%),var(--bg);color:#f4f7ff;font:16px Inter,system-ui,Arial,sans-serif;min-height:100vh}
header{height:68px;display:flex;align-items:center;justify-content:space-between;padding:0 5vw;border-bottom:1px solid #ffffff10}
.brand{font-weight:800;letter-spacing:-.7px;font-size:20px}.brand span{color:var(--blue)}a{color:var(--blue);text-decoration:none}.lang{color:#c7d4e9;font-size:13px}
main{width:min(900px,92vw);margin:9vh auto 50px}.hero{text-align:center;margin-bottom:28px}.logo{font-size:clamp(38px,7vw,62px);font-weight:850;letter-spacing:-2.8px;margin:0}.logo b{color:var(--blue)}.tag{color:var(--muted);margin:9px 0 0}
form.search{display:flex;gap:10px;background:#fff;border-radius:17px;padding:7px;box-shadow:0 14px 50px #0007;border:1px solid #ffffff30}
input{flex:1;min-width:0;border:0;outline:0;background:transparent;color:#111827;font-size:17px;padding:13px 15px}
button{border:0;border-radius:12px;background:#397ce5;color:white;font-weight:700;padding:0 23px;cursor:pointer;font-size:15px}
.tabs{display:flex;justify-content:center;gap:8px;flex-wrap:wrap;margin:20px 0 28px}.tab{padding:9px 16px;border:1px solid var(--line);border-radius:999px;color:#c5d2e7;font-size:14px}.tab.active{background:#1b3761;border-color:#4b83d4;color:white}
.results{margin-top:22px}.count{color:var(--muted);font-size:13px;margin:0 0 20px}.result{padding:17px 18px;border:1px solid var(--line);background:#0e1726;border-radius:14px;margin:12px 0}.url{font-size:12px;color:#9eb4d5;overflow-wrap:anywhere}.result h3{margin:7px 0;font-size:19px;font-weight:650}.result p{margin:0;color:#b8c4d7;line-height:1.55;font-size:14px}.empty{text-align:center;color:var(--muted);padding:36px 10px}.foot{text-align:center;color:#71819b;font-size:12px;margin:55px 0 20px}
@media(max-width:560px){main{margin-top:7vh}form.search{gap:4px}button{padding:0 15px}.result{padding:14px}}
</style></head>
<body>
<header><div class="brand">🐺 IronWolf <span>Search</span></div><a class="lang" href="?q={{ q|urlencode }}&type={{ kind }}&lang={{ 'en' if lang == 'de' else 'de' }}">{{ 'English' if lang == 'de' else 'Deutsch' }}</a></header>
<main>
<section class="hero"><h1 class="logo">IronWolf <b>Search</b></h1><p class="tag">{{ 'Entdecke das Internet.' if lang == 'de' else 'Explore the internet.' }}</p></section>
<form class="search" action="/" method="get"><input name="q" value="{{ q }}" autofocus placeholder="{{ 'Wonach suchst du?' if lang == 'de' else 'What are you looking for?' }}"><input type="hidden" name="type" value="{{ kind }}"><input type="hidden" name="lang" value="{{ lang }}"><button>{{ 'Suchen' if lang == 'de' else 'Search' }}</button></form>
<nav class="tabs">
{% for key,label in [('web','Web'),('images','Bilder' if lang=='de' else 'Images'),('videos','Videos'),('news','Nachrichten' if lang=='de' else 'News')] %}
<a class="tab {{ 'active' if kind==key else '' }}" href="/?q={{ q|urlencode }}&type={{ key }}&lang={{ lang }}">{{ label }}</a>
{% endfor %}
</nav>
{% if q %}
<section class="results"><p class="count">{{ 'Suchergebnisse für' if lang=='de' else 'Search results for' }} <b>{{ q }}</b></p>
{% for item in results %}
<article class="result"><div class="url">{{ item.url }}</div><h3><a href="{{ item.url }}" target="_blank" rel="noopener noreferrer">{{ item.title }}</a></h3><p>{{ item.snippet }}</p></article>
{% else %}<div class="empty">{{ 'Keine Ergebnisse gefunden oder der Suchdienst ist gerade nicht erreichbar.' if lang=='de' else 'No results found, or the search provider is temporarily unavailable.' }}</div>{% endfor %}
</section>
{% endif %}
<div class="foot">IronWolf Search · {{ 'Unabhängige Suche im Web' if lang=='de' else 'Independent web search' }}</div>
</main></body></html>"""

def search_web(query, kind):
    if kind == "images":
        target = "https://html.duckduckgo.com/html/?q=" + quote_plus("!i " + query)
    elif kind == "videos":
        target = "https://html.duckduckgo.com/html/?q=" + quote_plus("!videos " + query)
    elif kind == "news":
        target = "https://html.duckduckgo.com/html/?q=" + quote_plus("!news " + query)
    else:
        target = "https://html.duckduckgo.com/html/?q=" + quote_plus(query)
    response = requests.get(target, headers=HEADERS, timeout=12)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    items = []
    for node in soup.select(".result"):
        link = node.select_one(".result__a")
        snippet = node.select_one(".result__snippet")
        if not link:
            continue
        url = link.get("href", "")
        if not url.startswith("http"):
            continue
        title = link.get_text(" ", strip=True)
        desc = snippet.get_text(" ", strip=True) if snippet else ""
        items.append({"title": title, "url": url, "snippet": desc})
        if len(items) >= 20:
            break
    return items

@app.get("/")
def home():
    q = request.args.get("q", "").strip()[:250]
    kind = request.args.get("type", "web")
    if kind not in {"web", "images", "videos", "news"}:
        kind = "web"
    lang = "en" if request.args.get("lang") == "en" else "de"
    results = []
    if q:
        try:
            results = search_web(q, kind)
        except requests.RequestException:
            app.logger.exception("Search provider request failed")
        except Exception:
            app.logger.exception("Could not parse search results")
    return render_template_string(PAGE, q=q, kind=kind, lang=lang, results=results)

@app.get("/health")
def health():
    return {"status": "ok", "service": "ironwolf-search"}

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
