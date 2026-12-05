import os
import requests
from flask import Flask, request, render_template_string, jsonify, Response
from bs4 import BeautifulSoup
from urllib.parse import quote_plus

app = Flask(__name__)
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; IronWolfSearch/1.0)"}

PAGE = r"""<!doctype html>
<html lang="{{ lang }}"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#080d18"><meta name="description" content="IronWolf Search — entdecke das Internet.">
<link rel="manifest" href="/manifest.webmanifest"><link rel="icon" href="/wolf.svg">
<title>IronWolf Search</title>
<style>
:root{color-scheme:dark;--bg:#080d18;--panel:#111a2b;--muted:#9ba9c0;--blue:#6ea8ff;--line:#25334b}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at 50% 0%,#172b4c 0,transparent 48%),var(--bg);color:#f4f7ff;font:16px Inter,system-ui,Arial,sans-serif;min-height:100vh}
header{height:68px;display:flex;align-items:center;justify-content:space-between;padding:0 5vw;border-bottom:1px solid #ffffff10}.brand{font-weight:800;font-size:20px;letter-spacing:-.7px}.brand span,.logo b{color:var(--blue)}
button,select{cursor:pointer;font:inherit}button{border:0;border-radius:12px;background:#397ce5;color:white;font-weight:700;padding:11px 18px}
select{background:#121e32;color:#eaf1ff;border:1px solid var(--line);border-radius:10px;padding:8px}
.actions{display:flex;align-items:center;gap:10px}.ghost{background:#14243b;border:1px solid #2a4266;padding:8px 12px;font-size:13px}
main{width:min(900px,92vw);margin:9vh auto 50px}.hero{text-align:center;margin-bottom:28px}.logo{font-size:clamp(38px,7vw,62px);font-weight:850;letter-spacing:-2.8px;margin:0}.tag{color:var(--muted);margin:9px 0 0}
form.search{display:flex;gap:10px;background:#fff;border-radius:17px;padding:7px;box-shadow:0 14px 50px #0007;border:1px solid #ffffff30}input{flex:1;min-width:0;border:0;outline:0;background:transparent;color:#111827;font-size:17px;padding:13px 15px}
.tabs{display:flex;justify-content:center;gap:8px;flex-wrap:wrap;margin:20px 0 28px}.tab{padding:9px 16px;border:1px solid var(--line);border-radius:999px;color:#c5d2e7;font-size:14px;text-decoration:none}.tab.active{background:#1b3761;border-color:#4b83d4;color:white}
.results{margin-top:22px}.count{color:var(--muted);font-size:13px;margin:0 0 20px}.result{padding:17px 18px;border:1px solid var(--line);background:#0e1726;border-radius:14px;margin:12px 0}.url{font-size:12px;color:#9eb4d5;overflow-wrap:anywhere}.result h3{margin:7px 0;font-size:19px;font-weight:650}.result p{margin:0;color:#b8c4d7;line-height:1.55;font-size:14px}.result a{color:#86b6ff;text-decoration:none}.empty{text-align:center;color:var(--muted);padding:36px 10px}.foot{text-align:center;color:#71819b;font-size:12px;margin:55px 0 20px}
.overlay{position:fixed;inset:0;background:#030711d9;display:none;align-items:center;justify-content:center;padding:18px;z-index:5}.dialog{width:min(510px,100%);background:#111c2f;border:1px solid #344967;border-radius:22px;padding:25px;box-shadow:0 25px 90px #000b}.dialog h2{margin:0 0 8px}.dialog p,.dialog li{color:#c0cce0;line-height:1.55}.dialog .close{float:right;background:#253550;padding:6px 11px}.dialog select{width:100%;margin:12px 0}.dialog .primary{margin-top:10px}.dialog ol{padding-left:22px}
@media(max-width:560px){main{margin-top:7vh}form.search{gap:4px}form.search button{padding:0 15px}.result{padding:14px}.actions{gap:5px}.brand{font-size:17px}}
</style></head><body>
<header><div class="brand">🐺 IronWolf <span>Search</span></div><div class="actions"><select id="quickLang" aria-label="Language"><option value="de">Deutsch</option><option value="en">English</option><option value="fr">Français</option><option value="es">Español</option><option value="it">Italiano</option><option value="pt">Português</option><option value="nl">Nederlands</option><option value="pl">Polski</option><option value="tr">Türkçe</option></select><button class="ghost" id="tutorialBtn">?</button></div></header>
<main><section class="hero"><h1 class="logo">IronWolf <b>Search</b></h1><p class="tag" id="tagline">Entdecke das Internet.</p></section>
<form class="search" action="/" method="get"><input name="q" value="{{ q }}" autofocus placeholder="Wonach suchst du?" id="query"><input type="hidden" name="type" value="{{ kind }}"><button id="searchBtn">Suchen</button></form>
<nav class="tabs">{% for key,label in [('web','Web'),('images','Bilder'),('videos','Videos'),('news','Nachrichten')] %}<a class="tab {{ 'active' if kind==key else '' }}" href="/?q={{ q|urlencode }}&type={{ key }}">{{ label }}</a>{% endfor %}</nav>
{% if q %}<section class="results"><p class="count">Suchergebnisse für <b>{{ q }}</b></p>{% if results %}{% for item in results %}<article class="result"><div class="url">{{ item.url }}</div><h3><a href="{{ item.url }}" target="_blank" rel="noopener noreferrer">{{ item.title }}</a></h3><p>{{ item.snippet }}</p></article>{% endfor %}{% elif search_error %}<div class="empty">{{ search_error }}<br><br><a href="https://duckduckgo.com/?q={{ q|urlencode }}" target="_blank" rel="noopener">Suche direkt bei DuckDuckGo öffnen</a></div>{% else %}<div class="empty">Der Suchanbieter hat keine Treffer geliefert. <a href="https://duckduckgo.com/?q={{ q|urlencode }}" target="_blank" rel="noopener">Direkt im Web suchen</a></div>{% endif %}</section>{% endif %}
<div class="foot">IronWolf Search · Unabhängige Suche im Web · <a href="#" id="installFooter">App installieren</a></div></main>
<div class="overlay" id="welcome"><div class="dialog"><button class="close" data-close>✕</button><h2>🐺 Willkommen bei IronWolf Search</h2><p>Wähle deine Standardsprache. Du kannst sie später jederzeit ändern.</p><select id="welcomeLang"><option value="de">Deutsch</option><option value="en">English</option><option value="fr">Français</option><option value="es">Español</option><option value="it">Italiano</option><option value="pt">Português</option><option value="nl">Nederlands</option><option value="pl">Polski</option><option value="tr">Türkçe</option></select><button class="primary" id="startBtn">Los geht's</button></div></div>
<div class="overlay" id="tutorial"><div class="dialog"><button class="close" data-close>✕</button><h2 id="tutorialTitle">IronWolf Search einrichten</h2><p id="tutorialIntro">Installiere die App auf deinem Gerät und passe deine Sprache an.</p><ol id="tutorialSteps"><li>Öffne das Browser-Menü.</li><li>Wähle „Zum Startbildschirm hinzufügen“ oder „App installieren“.</li><li>Starte IronWolf Search über das neue Symbol.</li></ol><p><b>Sprache:</b> Wähle oben rechts deine Standardsprache.</p><button class="primary" id="installBtn">App installieren</button></div></div>
<script>
const translations={de:{tag:"Entdecke das Internet.",placeholder:"Wonach suchst du?",search:"Suchen",tutorial:"Einrichtung & Hilfe",intro:"Installiere die App auf deinem Gerät und passe deine Sprache an.",steps:["Öffne das Browser-Menü.","Wähle „Zum Startbildschirm hinzufügen“ oder „App installieren“.","Starte IronWolf Search über das neue Symbol."],start:"Los geht's"},en:{tag:"Explore the internet.",placeholder:"What are you looking for?",search:"Search",tutorial:"Setup & help",intro:"Install the app on your device and choose your language.",steps:["Open your browser menu.","Choose “Install app” or “Add to Home Screen”.","Launch IronWolf Search from its new icon."],start:"Let's go"},fr:{tag:"Explorez Internet.",placeholder:"Que recherchez-vous ?",search:"Rechercher",tutorial:"Configuration et aide",intro:"Installez l’application et choisissez votre langue.",steps:["Ouvrez le menu du navigateur.","Choisissez « Installer l’application » ou « Ajouter à l’écran d’accueil ».","Lancez IronWolf Search avec sa nouvelle icône."],start:"Commencer"},es:{tag:"Explora Internet.",placeholder:"¿Qué estás buscando?",search:"Buscar",tutorial:"Configuración y ayuda",intro:"Instala la aplicación y elige tu idioma.",steps:["Abre el menú del navegador.","Elige «Instalar aplicación» o «Añadir a pantalla de inicio».","Abre IronWolf Search desde su nuevo icono."],start:"Empezar"},it:{tag:"Esplora Internet.",placeholder:"Cosa stai cercando?",search:"Cerca",tutorial:"Guida e impostazioni",intro:"Installa l'app e scegli la lingua.",steps:["Apri il menu del browser.","Scegli «Installa app» o «Aggiungi alla schermata Home».","Avvia IronWolf Search dalla nuova icona."],start:"Inizia"},pt:{tag:"Explore a internet.",placeholder:"O que você procura?",search:"Pesquisar",tutorial:"Configuração e ajuda",intro:"Instale o aplicativo e escolha seu idioma.",steps:["Abra o menu do navegador.","Escolha «Instalar aplicativo» ou «Adicionar à tela inicial».","Abra o IronWolf Search pelo novo ícone."],start:"Começar"},nl:{tag:"Ontdek het internet.",placeholder:"Wat zoek je?",search:"Zoeken",tutorial:"Installatie en hulp",intro:"Installeer de app en kies je taal.",steps:["Open het browsermenu.","Kies ‘App installeren’ of ‘Toevoegen aan startscherm’.","Start IronWolf Search via het nieuwe pictogram."],start:"Starten"},pl:{tag:"Odkrywaj internet.",placeholder:"Czego szukasz?",search:"Szukaj",tutorial:"Konfiguracja i pomoc",intro:"Zainstaluj aplikację i wybierz język.",steps:["Otwórz menu przeglądarki.","Wybierz „Zainstaluj aplikację” lub „Dodaj do ekranu głównego”.","Uruchom IronWolf Search z nowej ikony."],start:"Zaczynamy"},tr:{tag:"İnterneti keşfet.",placeholder:"Ne arıyorsun?",search:"Ara",tutorial:"Kurulum ve yardım",intro:"Uygulamayı yükle ve dilini seç.",steps:["Tarayıcı menüsünü aç.","“Uygulamayı yükle” veya “Ana ekrana ekle” seçeneğini seç.","IronWolf Search'ü yeni simgesinden başlat."],start:"Başla"}};
const $=id=>document.getElementById(id);let deferredPrompt=null;
function setLang(lang){const t=translations[lang]||translations.de;localStorage.setItem("iw-lang",lang);document.documentElement.lang=lang;$("quickLang").value=lang;$("tagline").textContent=t.tag;$("query").placeholder=t.placeholder;$("searchBtn").textContent=t.search;$("tutorialTitle").textContent=t.tutorial;$("tutorialIntro").textContent=t.intro;$("tutorialSteps").innerHTML=t.steps.map(s=>"<li>"+s+"</li>").join("");$("startBtn").textContent=t.start;}
function show(id){$(id).style.display="flex"}function hide(id){$(id).style.display="none"}
$("quickLang").addEventListener("change",e=>setLang(e.target.value));$("tutorialBtn").onclick=()=>show("tutorial");$("installFooter").onclick=e=>{e.preventDefault();install()};$("installBtn").onclick=install;$("startBtn").onclick=()=>{setLang($("welcomeLang").value);hide("welcome");localStorage.setItem("iw-onboarded","1");show("tutorial")};document.querySelectorAll("[data-close]").forEach(b=>b.onclick=()=>{hide("welcome");hide("tutorial")});
async function install(){if(deferredPrompt){deferredPrompt.prompt();await deferredPrompt.userChoice;deferredPrompt=null;}else{show("tutorial")}}
window.addEventListener("beforeinstallprompt",e=>{e.preventDefault();deferredPrompt=e;});if("serviceWorker" in navigator){navigator.serviceWorker.register("/sw.js").catch(()=>{});}
const saved=localStorage.getItem("iw-lang");setLang(saved||"de");if(!localStorage.getItem("iw-onboarded")){$("welcomeLang").value=saved||"de";show("welcome");}
</script></body></html>"""

def _clean_result_url(href):
    from urllib.parse import urlparse, parse_qs, unquote
    href = (href or "").strip()
    if href.startswith("//"):
        href = "https:" + href
    parsed = urlparse(href)
    host = (parsed.hostname or "").lower()
    if "duckduckgo.com" in host and parsed.path.startswith("/l/"):
        href = unquote(parse_qs(parsed.query).get("uddg", [href])[0])
        parsed = urlparse(href)
        host = (parsed.hostname or "").lower()
    elif "bing.com" in host and parsed.path.startswith("/ck/a"):
        params = parse_qs(parsed.query)
        encoded = params.get("u", [""])[0]
        if encoded.startswith("a1"):
            import base64
            try:
                padded = encoded[2:] + "=" * (-len(encoded[2:]) % 4)
                decoded = base64.urlsafe_b64decode(padded).decode("utf-8", "ignore")
                if decoded.startswith(("http://", "https://")):
                    href = decoded
                    parsed = urlparse(href)
                    host = (parsed.hostname or "").lower()
            except Exception:
                pass
    if parsed.scheme not in ("http", "https") or not host:
        return ""
    if any(host == h or host.endswith("." + h) for h in (
        "bing.com", "duckduckgo.com", "microsoft.com", "live.com",
        "google.com", "googleusercontent.com"
    )):
        return ""
    return href


def _parse_search_html(html, provider):
    soup = BeautifulSoup(html, "html.parser")
    candidates = []
    selectors = [
        "li.b_algo h2 a", "h2 a", "h3 a",
        "a.result__a", "a.result-link", "a[data-testid='result-title-a']",
        "a[href]"
    ]
    seen_nodes = set()
    for selector in selectors:
        for link in soup.select(selector):
            if id(link) in seen_nodes:
                continue
            seen_nodes.add(id(link))
            title = link.get_text(" ", strip=True)
            href = _clean_result_url(link.get("href"))
            if not href or len(title) < 3 or len(title) > 240:
                continue
            parent = link
            snippet = ""
            for _ in range(4):
                parent = parent.parent
                if not parent:
                    break
                text = parent.get_text(" ", strip=True)
                if len(text) > len(title) + 35:
                    snippet = text.replace(title, "", 1).strip()
                    break
            candidates.append({"title": title, "url": href, "snippet": snippet[:700]})
            if len(candidates) >= 20:
                return candidates
    return candidates


def search_web(query, kind):
    """Fetch results from public search endpoints with tolerant RSS/HTML parsing."""
    bang = {"web": "", "images": "!i ", "videos": "!videos ", "news": "!news "}.get(kind, "")
    search_query = bang + query
    providers = [
        ("Bing RSS", "https://www.bing.com/search?format=rss&q=" + quote_plus(query)),
        ("DuckDuckGo", "https://html.duckduckgo.com/html/?q=" + quote_plus(search_query)),
        ("DuckDuckGo Lite", "https://lite.duckduckgo.com/lite/?q=" + quote_plus(search_query)),
        ("Bing HTML", "https://www.bing.com/search?q=" + quote_plus(query)),
    ]
    errors = []
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/rss+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    }
    session = requests.Session()
    for provider, url in providers:
        try:
            response = session.get(url, headers=headers, timeout=15)
            response.raise_for_status()
            items = []
            # Bing sometimes serves an HTML page even when the RSS endpoint is requested.
            try:
                import xml.etree.ElementTree as ET
                root = ET.fromstring(response.content)
                for entry in root.iter():
                    if entry.tag.split("}")[-1].lower() != "item":
                        continue
                    fields = {child.tag.split("}")[-1].lower(): child.text or "" for child in list(entry)}
                    title = BeautifulSoup(fields.get("title", ""), "html.parser").get_text(" ", strip=True)
                    href = _clean_result_url(fields.get("link", ""))
                    snippet = BeautifulSoup(fields.get("description", ""), "html.parser").get_text(" ", strip=True)
                    if title and href:
                        items.append({"title": title, "url": href, "snippet": snippet[:700]})
                    if len(items) >= 20:
                        break
            except ET.ParseError:
                pass
            if not items:
                items = _parse_search_html(response.text, provider)
            if items:
                app.logger.info(
                    "Search provider %s returned %s results (status=%s, type=%s)",
                    provider, len(items), response.status_code, response.headers.get("content-type", "unknown")
                )
                return items[:20]
            soup = BeautifulSoup(response.text, "html.parser")
            page_title = soup.title.get_text(" ", strip=True)[:100] if soup.title else "no title"
            app.logger.warning(
                "Search provider %s returned no results (status=%s, type=%s, bytes=%s, title=%r, anchors=%s)",
                provider, response.status_code, response.headers.get("content-type", "unknown"),
                len(response.content), page_title, len(soup.select("a[href]"))
            )
            errors.append(provider + ": keine parsebaren Treffer")
        except Exception as exc:
            app.logger.warning("Search provider %s failed: %s", provider, exc)
            errors.append(provider + ": " + str(exc)[:160])
    raise RuntimeError("Kein Suchanbieter lieferte Ergebnisse. " + " | ".join(errors))


@app.get("/")
def home():
    q = request.args.get("q", "").strip()[:250]
    kind = request.args.get("type", "web")
    if kind not in {"web", "images", "videos", "news"}:
        kind = "web"
    results = []
    search_error = ""
    if q:
        try:
            results = search_web(q, kind)
        except Exception:
            app.logger.exception("Search request failed")
            search_error = "Die Suchanbieter sind momentan nicht erreichbar. Bitte versuche es gleich noch einmal."
    return render_template_string(PAGE, q=q, kind=kind, results=results, search_error=search_error, lang="de")

@app.get("/manifest.webmanifest")
def manifest():
    return jsonify({"name":"IronWolf Search","short_name":"IronWolf","description":"Deine Suche. Dein Wolf.","start_url":"/","scope":"/","display":"standalone","background_color":"#080d18","theme_color":"#080d18","icons":[{"src":"/wolf.svg","sizes":"any","type":"image/svg+xml","purpose":"any maskable"}]})

@app.get("/wolf.svg")
def icon():
    svg = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><rect width="512" height="512" rx="100" fill="#0b1220"/><path d="M92 106 188 160 256 139 324 160 420 106 398 278Q382 390 256 430 130 390 114 278Z" fill="#dbeafe" stroke="#579bff" stroke-width="16"/><path d="m148 240 78 22-38 34-40-56Zm216 0-78 22 38 34 40-56Z" fill="#14233c"/><path d="m199 324 57 42 57-42-57 9Z" fill="#3866ff"/></svg>"""
    return Response(svg, mimetype="image/svg+xml")

@app.get("/sw.js")
def sw():
    js = """const C='ironwolf-search-v1';self.addEventListener('install',e=>e.waitUntil(caches.open(C).then(c=>c.addAll(['/','/manifest.webmanifest','/wolf.svg']))));self.addEventListener('activate',e=>e.waitUntil(caches.keys().then(a=>Promise.all(a.filter(x=>x!==C).map(x=>caches.delete(x))))));self.addEventListener('fetch',e=>{if(e.request.method!=='GET'||new URL(e.request.url).pathname.startsWith('/?q='))return;e.respondWith(fetch(e.request).then(r=>{if(r.ok&&new URL(e.request.url).origin===location.origin)caches.open(C).then(c=>c.put(e.request,r.clone()));return r}).catch(()=>caches.match(e.request).then(r=>r||caches.match('/'))))});"""
    return Response(js, mimetype="application/javascript", headers={"Service-Worker-Allowed": "/"})

@app.get("/health")
def health():
    return jsonify({"status":"ok","service":"ironwolf-search"})

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
